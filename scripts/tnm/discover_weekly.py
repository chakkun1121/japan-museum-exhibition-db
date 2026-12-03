#!/usr/bin/env python3
"""週1程度の実行向け: 今日と1週間後のカレンダーからリンクされた展示ハブを辿り、展示IDを見つけて未取得分を取得する。

  python3 discover_weekly.py --dry-run      # 見つかったIDを表示するだけ（取得はしない）
  python3 discover_weekly.py                # 未取得のIDを取得

流れ:
1. カレンダー（r_calender/index.php?date=today と ?date=YYYY-MM-DD（今日+7日））を取得し、
   そこからリンクされた展示系ハブ（r_exhibition/index.php?controller=hall|change|ctg）を集める。
   - 日付パラメータ（&date=...）は削除せず保持する。ホールの表示内容は日付ごとに違うため。
   - controller=past_list（過去展示の一覧）は対象外。
2. 各ハブを取得し、そこから展示ID（controller=item&id=N）を集める。
   アイテムを直接持たないハブ（ctg など）だけ、もう1層（そのハブからリンクされたホール）を辿る。
3. 集めたIDのうち未取得のものを fetch_ids で取得する。
全リクエストの間隔は tnm_core の 3 秒。
"""

import argparse
import datetime as dt
import html as htmllib
import re
import sys
from pathlib import Path

from tnm_core import DEFAULT_OUTDIR, DEFAULT_STATUS, fetch, fetch_ids

CALENDAR_BASE = "https://www.tnm.jp/modules/r_calender/index.php"
HUB_RE = re.compile(r'href="(https://www\.tnm\.jp/modules/r_exhibition/index\.php\?controller=(?:hall|change|ctg)[^"]*)"')
ITEM_RE = re.compile(r"controller=item(?:&amp;|&)id=(\d+)")
NEXT_LAYER_CTRL = re.compile(r"controller=hall")  # 1層先で辿るのはホール（日付つき）のみ


CALENDAR_OFFSETS_DAYS = (7, 14)  # 1週間後・2週間後（今日は date=today で別途取得）


def calendar_urls(today: dt.date | None = None) -> list[str]:
    """今日のカレンダーと、1週間後・2週間後のカレンダー。"""
    today = today or dt.date.today()
    urls = [f"{CALENDAR_BASE}?date=today"]
    urls += [f"{CALENDAR_BASE}?date={(today + dt.timedelta(days=d)).isoformat()}" for d in CALENDAR_OFFSETS_DAYS]
    return urls


def _clean(url: str) -> str:
    return htmllib.unescape(url)


def hub_urls_from_calendar(calendar_html: str) -> list[str]:
    """カレンダーからリンクされた展示ハブURL（日付パラメータは保持、重複は除去）。"""
    seen: dict[str, None] = {}
    for m in HUB_RE.finditer(calendar_html):
        url = _clean(m.group(1))
        # 日付なしのホールは「全期間」表示になり、カレンダーの日付と無関係な展示まで入るので除外
        if "controller=hall" in url and "date=" not in url:
            continue
        seen.setdefault(url, None)
    return list(seen)


def child_hub_urls(hub_html: str, parent_url: str) -> list[str]:
    """ハブページからリンクされた、さらに1層先のホールURL（親と同じ日付を引き継ぐ）。"""
    date_part = re.search(r"[?&]date=[^&]*", parent_url)
    seen: dict[str, None] = {}
    for m in HUB_RE.finditer(hub_html):
        url = _clean(m.group(1))
        if not NEXT_LAYER_CTRL.search(url) or url == parent_url:
            continue
        if "date=" not in url:
            if not date_part:
                continue  # 日付なしホール（全期間表示）は対象外
            url += date_part.group(0)
        seen.setdefault(url, None)
    return list(seen)


def discover_ids(today: dt.date | None = None) -> list[int]:
    hubs: dict[str, None] = {}
    for cal_url in calendar_urls(today):
        for hub in hub_urls_from_calendar(fetch(cal_url)):
            hubs.setdefault(hub, None)

    ids: dict[int, None] = {}
    visited: set[str] = set()
    for hub in list(hubs):
        visited.add(hub)
        page = fetch(hub)
        found = [int(m.group(1)) for m in ITEM_RE.finditer(page)]
        for i in found:
            ids.setdefault(i, None)
        if not found:  # ctg など、アイテムを持たないハブだけ1層先を辿る
            for child in child_hub_urls(page, hub):
                if child in visited:
                    continue
                visited.add(child)
                for m in ITEM_RE.finditer(fetch(child)):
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
