#!/usr/bin/env python3
"""備考欄の展示期間の回帰テスト。 python3 -m unittest scripts/tnm/test_dates.py で実行する。"""

from __future__ import annotations

import datetime as dt
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from tnm_core import note_periods, parse_free_page_period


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

    def test_open_start_inside_window(self) -> None:
        # 法隆寺宝物館 id=5728: 「11/26～」は会期（2019-04-02〜2020-04-05）内の 2019-11-26。2018年にしない
        self.assertEqual(periods("～10/6、11/26～", "2019-04-02", "2020-04-05"),
                         [("2019-04-02", "2019-10-06"), ("2019-11-26", "2020-04-05")])

    def test_day_only_end_in_same_month(self) -> None:
        # 三井文庫 伊勢参詣曼荼羅 id=603 の「8/4～23」は 8/23 まで（会期末 9/6 ではない）
        self.assertEqual(periods("8/4～23", "2009-07-14", "2009-09-06"), [("2009-08-04", "2009-08-23")])
        self.assertEqual(periods("7/22～26", "2009-07-14", "2009-09-06"), [("2009-07-22", "2009-07-26")])
        # 「8/11～23(8/18巻替)」の後ろの括弧は日付として読まない
        self.assertEqual(periods("8/11～23(8/18巻替)", "2009-07-14", "2009-09-06"), [("2009-08-11", "2009-08-23")])

    def test_late_period_within_long_run(self) -> None:
        # 法然と親鸞展 id=1404: 会期は 2011-10-25〜2011-12-04。「11/15～」は 12/04 まで
        self.assertEqual(periods("11/15～", "2011-10-25", "2011-12-04"), [("2011-11-15", "2011-12-04")])
        self.assertEqual(periods("～11/13", "2011-10-25", "2011-12-04"), [("2011-10-25", "2011-11-13")])
        self.assertEqual(periods("11/22～", "2011-10-25", "2011-12-04"), [("2011-11-22", "2011-12-04")])


class FreePagePeriodTest(unittest.TestCase):
    def test_kaikan_wins_over_work_period(self) -> None:
        # 作品ごとの [展示期間：…] が先に出てきても、会期欄を使う（id=1404 の不具合）
        page = ('<p>[展示期間：2011年10月25日(火)～11月13日(日)]</p>'
                '<table><tr><th>会&nbsp;&nbsp;期</th><td>2011年10月25日（火）～12月4日（日）</td></tr></table>')
        self.assertEqual(parse_free_page_period(page),
                         (dt.date(2011, 10, 25), dt.date(2011, 12, 4)))

    def test_year_omitted_end_and_no_label(self) -> None:
        page = '<td>会 期</td><td>2009年7月14日(火)～9月6日(日)</td>'
        self.assertEqual(parse_free_page_period(page), (dt.date(2009, 7, 14), dt.date(2009, 9, 6)))
        self.assertEqual(parse_free_page_period("<p>[展示期間：2009年8月4日(火)～8月23日(日)]</p>"), (None, None))


if __name__ == "__main__":
    unittest.main()
