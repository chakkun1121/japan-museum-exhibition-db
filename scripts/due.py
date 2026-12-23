#!/usr/bin/env python3
"""週次ワークフローで、その館を今週取りに行くかを判定する(設定は scripts/schedule.json)。

使い方: python3 scripts/due.py <館コード> >> "$GITHUB_OUTPUT"   # due=true / due=false を出力
        python3 scripts/due.py --plan [週数]                     # 今後の週ごとの対象館を表示
手動実行(GITHUB_EVENT_NAME=workflow_dispatch)では常に取る。状態ファイルは持たず、日付だけで決まる。
"""
import datetime as dt
import glob
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EPOCH = dt.date(2026, 1, 5)  # 月曜。週番号の起点
SEASON_BEFORE, SEASON_AFTER, SEASON_OFF, SEASON_YEARS = 28, 14, 8, 3


def load_schedule():
    with open(os.path.join(ROOT, "scripts", "schedule.json"), encoding="utf-8") as f:
        return {k: v for k, v in json.load(f).items() if not k.startswith("_")}


def week_of(day):
    return (day - EPOCH).days // 7


def in_season(code, today):
    for path in glob.glob(os.path.join(ROOT, "data", code, "*exhibitions", "*.json")):
        with open(path, encoding="utf-8") as f:
            start = json.load(f).get("default_start_date")
        if not start:
            continue
        past = dt.date.fromisoformat(start)
        if not 0 <= today.year - past.year <= SEASON_YEARS:  # 古い会期は今の開催時期の目安にしない
            continue
        for year in (today.year - 1, today.year, today.year + 1):
            day = past.day if (past.month, past.day) != (2, 29) else 28
            anniversary = dt.date(year, past.month, day)
            if -SEASON_BEFORE <= (today - anniversary).days <= SEASON_AFTER:
                return True
    return False


def is_due(code, today, schedule):
    if schedule.get(code, "weekly") != "season":
        return True
    if in_season(code, today):
        return True
    # 時期外も8週ごとには見る(時期のずれや臨時の公開を拾う)。館ごとに週をずらす。
    seasonal = sorted(k for k, v in schedule.items() if v == "season")
    return week_of(today) % SEASON_OFF == seasonal.index(code) % SEASON_OFF


def main(argv):
    schedule = load_schedule()
    today = dt.date.today()
    if argv and argv[0] == "--plan":
        for i in range(int(argv[1]) if len(argv) > 1 else 4):
            day = today + dt.timedelta(weeks=i)
            codes = [c for c in schedule if is_due(c, day, schedule)]
            print(f"{day}: {len(codes)}館 {' '.join(codes)}")
        return
    if len(argv) != 1:
        sys.exit(__doc__)
    due = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" or is_due(argv[0], today, schedule)
    print(f"due={'true' if due else 'false'}")


if __name__ == "__main__":
    main(sys.argv[1:])
