#!/usr/bin/env python3
"""備考欄の展示期間の回帰テスト。 python3 -m unittest scripts/tnm/test_dates.py で実行する。"""

from __future__ import annotations

import datetime as dt
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from tnm_core import note_periods


def periods(note: str, start: str, end: str) -> list[tuple[str, str]]:
    got = note_periods(note, dt.date.fromisoformat(start), dt.date.fromisoformat(end))
    return [(p["start_date"], p["end_date"]) for p in got]


class NotePeriodsTest(unittest.TestCase):
    def test_split(self) -> None:
        self.assertEqual(periods("～2013年11月10日、2013年11月26日～", "2013-07-09", "2014-06-29"),
                         [("2013-07-09", "2013-11-10"), ("2013-11-26", "2014-06-29")])

    def test_weekday(self) -> None:
        self.assertEqual(periods("2005年1月18日（火）～2005年6月19日（日）", "2005-01-02", "2005-12-25"),
                         [("2005-01-18", "2005-06-19")])

    def test_year_typo(self) -> None:
        self.assertEqual(periods("2008年12月23日（火）～2008年3月1日（土）", "2008-12-09", "2009-03-01"),
                         [("2008-12-23", "2009-03-01")])

    def test_not_shown(self) -> None:
        note = "2004/4/12～2004/6/28は貸与のため展示しておりません2004年3月2日（火）～2004年4月11日（日）"
        self.assertEqual(periods(note, "2004-03-02", "2004-12-26"), [("2004-03-02", "2004-04-11")])

    def test_withdrawn(self) -> None:
        self.assertEqual(periods("2024年1月2日～2024年3月3日まで取り下げ", "2024-01-02", "2024-03-03"), [])
        self.assertEqual(periods("4月23日～5月12日の間、一時取り下げ", "2013-04-09", "2013-06-02"),
                         [("2013-04-09", "2013-04-22"), ("2013-05-13", "2013-06-02")])
        self.assertEqual(periods("7月3日～9月11日まで取り下げ。本館特別2室にて7月11日～9月3日展示。", "2012-06-01", "2012-09-30"),
                         [("2012-07-11", "2012-09-03")])

    def test_outside_exhibition(self) -> None:
        self.assertEqual(periods("～2026年11月8日", "2027-01-01", "2027-01-31"), [("2027-01-01", "2027-01-31")])

    def test_adjacent_and_circled(self) -> None:
        self.assertEqual(periods("11/8～、12/2～頁替あり ①～④", "2011-11-01", "2011-12-25"),
                         [("2011-11-08", "2011-12-25")])


if __name__ == "__main__":
    unittest.main()
