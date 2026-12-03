#!/usr/bin/env python3
"""東京国立博物館（tnm.jp）の展示作品リストを手動で取得する CLI。

  python3 scrape_tnm.py hall 12                     # 本館の展示ID一覧
  python3 scrape_tnm.py item 8445 --out X.json      # 1件
  python3 scrape_tnm.py hall-all 12 --outdir DIR    # ホールの現在公開中を全部
  python3 scrape_tnm.py scan 8000 8999 --outdir DIR # 範囲を総当たり（確認済みは飛ばす）

定期実行向けは fetch_by_url.py / fetch_from_list.py / discover_weekly.py。
共通処理は tnm_core.py。
"""

import argparse
import sys
from pathlib import Path

from tnm_core import *  # noqa: F401,F403
from tnm_core import DEFAULT_STATUS, already_ended, build_exhibition, current_item_ids, fetch, hall_url, is_missing_page, item_url, load_status, save_status, write_json


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    s_hall = sub.add_parser("hall", help="本館ページの展示ID一覧を表示")
    s_hall.add_argument("hall_id", type=int)

    s_item = sub.add_parser("item", help="展示ID1件の作品リストを JSON 化")
    s_item.add_argument("item_id", type=int)
    s_item.add_argument("--out", type=Path)

    s_scan = sub.add_parser("scan", help="展示IDの範囲を総当たりし、存在するものを保存（再開可能）")
    s_scan.add_argument("start", type=int)
    s_scan.add_argument("end", type=int)
    s_scan.add_argument("--outdir", type=Path, required=True)
    s_scan.add_argument("--status", type=Path, default=DEFAULT_STATUS,
                        help="確認済みIDの記録ファイル（found / missing / no_works）")

    s_all = sub.add_parser("hall-all", help="ホールの全展示を取得して保存")
    s_all.add_argument("hall_id", type=int)
    s_all.add_argument("--outdir", type=Path, required=True)

    args = p.parse_args(argv)

    if args.cmd == "hall":
        for i in current_item_ids(fetch(hall_url(args.hall_id))):
            print(i)
    elif args.cmd == "item":
        write_json(scrape_item(args.item_id), args.out)
    elif args.cmd == "scan":
        status = load_status(args.status)
        counts = {"found": 0, "missing": 0, "no_works": 0, "skipped": 0}
        for i in range(args.start, args.end + 1):
            if str(i) in status:
                counts["skipped"] += 1  # 確認済み（found / missing / no_works）
                continue
            try:
                page = fetch(item_url(i))
            except Exception as e:  # 失敗したIDは記録せず、次回再試行する
                print(f"FAILED {i}: {e}", file=sys.stderr)
                continue
            if is_missing_page(page):
                status[str(i)] = "missing"
            else:
                data = build_exhibition(i, page)
                if data["items"]:
                    write_json(data, args.outdir / f"{i}.json")
                    status[str(i)] = "found"
                else:
                    status[str(i)] = "no_works"
                    print(f"no works {i}", file=sys.stderr)
            counts[status[str(i)]] += 1
            save_status(args.status, status)
        print(f"scan done: {counts}", file=sys.stderr)
    elif args.cmd == "hall-all":
        ids = current_item_ids(fetch(hall_url(args.hall_id)))
        print(f"{len(ids)} exhibitions on hall {args.hall_id}", file=sys.stderr)
        for i in ids:
            if already_ended(args.outdir / f"{i}.json"):
                print(f"skip ended {i}", file=sys.stderr)  # 会期終了済みは再取得しない（AGENT.md 3章）
                continue
            try:
                write_json(scrape_item(i), args.outdir / f"{i}.json")
            except Exception as e:  # 1件の失敗で全体を止めない
                print(f"FAILED {i}: {e}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
