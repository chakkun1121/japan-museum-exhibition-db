#!/usr/bin/env python3
"""週1程度の実行向け: トップ（今日のカレンダー）から行けるページを辿り、展示IDを見つけて未取得分を取得する。

  python3 discover_weekly.py --dry-run      # 見つかったIDを表示するだけ（取得はしない）
  python3 discover_weekly.py                # 未取得のIDを取得

流れ:
1. カレンダーページ（r_calender/index.php?date=today）から展示系ハブ
   （r_exhibition/index.php?controller=hall|change|ctg|past_list）のリンクを集める。
2. 各ハブを取得し、そこから展示ID（controller=item&id=N）を集める。
3. 集めたIDのうち未取得のものを fetch_ids で取得する。
全リクエストの間隔は tnm_core の 3 秒。
"""

import argparse
import re
import sys
from pathlib import Path

from tnm_core import DEFAULT_OUTDIR, DEFAULT_STATUS, fetch, fetch_ids

CALENDAR = "https://www.tnm.jp/modules/r_calender/index.php?date=today"
HUB_RE = re.compile(r'href="(https://www\.tnm\.jp/modules/r_exhibition/index\.php\?controller=(?:hall|change|ctg|past_list)[^"]*)"')
ITEM_RE = re.compile(r"controller=item(?:&amp;|&)id=(\d+)")


def hub_urls_from_calendar(calendar_html: str) -> list[str]:
    seen: dict[str, None] = {}
    for m in HUB_RE.finditer(calendar_html):
        # 日付パラメータ違いの同一ハブはまとめる
        url = re.sub(r"&amp;", "&", m.group(1))
        url = re.sub(r"&date=[^&]*", "", url)
        seen.setdefault(url.replace("&lang=en", "").replace("&lang=ja", ""), None)
    return list(seen)


def discover_ids() -> list[int]:
    cal = fetch(CALENDAR)
    ids: dict[int, None] = {}
    for hub in hub_urls_from_calendar(cal):
        for m in ITEM_RE.finditer(fetch(hub)):
            ids.setdefault(int(m.group(1)), None)
    return sorted(ids)


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--outdir", type=Path, default=DEFAULT_OUTDIR)
    p.add_argument("--status", type=Path, default=DEFAULT_STATUS)
    args = p.parse_args(argv)
    ids = discover_ids()
    print(f"discovered {len(ids)} exhibition ids: {ids}", file=sys.stderr)
    if args.dry_run:
        return 0
    counts = fetch_ids(ids, args.outdir, args.status)
    print(f"done: {counts}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
