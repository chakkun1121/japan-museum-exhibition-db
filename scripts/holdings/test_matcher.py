#!/usr/bin/env python3
"""Matcher（ext: → work:）の回帰テスト。 python3 -m unittest scripts/holdings/test_matcher.py で実行する。"""

from __future__ import annotations

import unittest

from common import Matcher, ambiguity_keys, holder_key, load_registry


class MatcherTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.m = Matcher(load_registry())

    def test_century_conflicts_and_ranges(self) -> None:
        m = Matcher({"h:x": {"holder": "寺", "title": "像", "era": "13世紀"}})
        key = "ext:寺:像:作者不詳:0"
        self.assertIsNone(m.resolve(key, {"era": "14世紀"}))
        self.assertIsNone(m.resolve(key, {"era": "1350年"}))
        self.assertEqual(m.resolve(key, {"era": "13〜14世紀"}), ("h:x", None))
        a = ambiguity_keys([{"holder": "寺", "title": "像", "era": "13世紀"},
                            {"holder": "寺", "title": "像", "era": "14世紀"}])
        self.assertIsNone(Matcher(m.items, a).resolve(key))

    def test_registered_facts_reject_conflict(self) -> None:
        m = Matcher({"holder:work": {"holder": "寺", "title": "肖像", "artist": "甲筆", "era": "1333年"}})
        key = "ext:寺:肖像:作者不詳:0"
        self.assertIsNone(m.resolve(key, {"era": "1325年"}))
        self.assertIsNone(m.resolve(key, {"artist": "乙筆"}))
        self.assertEqual(m.resolve(key, {"era": "1333年"}), ("holder:work", None))
        self.assertEqual(m.resolve(key, {"era": "14世紀"}), ("holder:work", None))

    def test_explicit_holder_must_match_key_holder(self) -> None:
        m = Matcher({"holder:work": {"holder": "高山寺", "title": "肖像"}})
        key = "ext:京都・高山寺蔵:肖像:作者不詳:0"
        self.assertIsNone(m.resolve(key, {"holder": "法隆寺"}))
        self.assertEqual(m.resolve(key, {"holder": "宗教法人高山寺"}), ("holder:work", None))
        self.assertEqual(m.resolve(key, {"holder": None}), ("holder:work", None))
        self.assertEqual(m.resolve(key), ("holder:work", None))

    def test_conflicting_exhibitions_block_even_one_registry_entry(self) -> None:
        records = [{"holder": "寺", "title": "肖像", "era": "1333年"},
                   {"holder": "寺", "title": "肖像", "era": "1325年"}]
        m = Matcher({"holder:work": {"holder": "寺", "title": "肖像"}}, ambiguity_keys(records))
        self.assertIsNone(m.resolve("ext:寺:肖像:作者不詳:0", records[0]))
        self.assertIsNone(m.resolve("ext:寺:肖像:作者不詳:0", {"holder": "寺", "title": "肖像"}))

    def test_unresolved_registry_collision_never_falls_back_to_short_title(self) -> None:
        m = Matcher({"a": {"holder": "寺", "title": "作品名(別本)"},
                     "b": {"holder": "寺", "title": "作品名(別本)"},
                     "c": {"holder": "寺", "title": "作品名"}})
        self.assertIsNone(m.resolve("ext:寺:作品名(別本):作者不詳:0"))

    def test_series_volumes(self) -> None:
        # 華厳宗祖師絵伝: 義湘絵 巻1〜4 → -1〜-4、元暁絵 巻1〜3 → -5〜-7
        cases = {
            "ext:京都・高山寺蔵:華厳宗祖師絵伝 義湘絵 巻三:作者不詳:0": ("kozanji:kegonshuusoshieden", 3),
            "ext:京都・高山寺蔵:華厳宗祖師絵伝 元暁絵 巻二:作者不詳:0": ("kozanji:kegonshuusoshieden", 6),
            "ext:京都・高山寺蔵:華厳宗祖師絵伝 元暁絵 巻下:作者不詳:0": ("kozanji:kegonshuusoshieden", 7),
        }
        for key, want in cases.items():
            with self.subTest(key=key):
                self.assertEqual(self.m.resolve(key), want)

    def test_series_ambiguous_returns_none(self) -> None:
        # 副題が無い・巻が無い・仁和寺所蔵（登録は高山寺）は一意に決められないので結び付けない
        for key in ["ext:京都・高山寺蔵:華厳宗祖師絵伝 巻第二:作者不詳:0",
                    "ext:京都・高山寺蔵:華厳宗祖師絵伝 元暁絵:作者不詳:0",
                    "ext:京都・仁和寺:華厳宗祖師絵伝 義湘絵:作者不詳:0"]:
            with self.subTest(key=key):
                self.assertIsNone(self.m.resolve(key))

    def test_holder_normalization(self) -> None:
        self.assertEqual(holder_key("奈良・朝護孫子寺"), holder_key("朝護孫子寺"))
        self.assertEqual(holder_key("京都・公益財団法人陽明文庫"), holder_key("財団法人陽明文庫"))
        self.assertEqual(holder_key("京都・高山寺蔵"), holder_key("宗教法人高山寺"))

    def test_jisuihon_is_original_work(self) -> None:
        self.assertEqual(self.m.resolve("ext:京都・陽明文庫:御堂関白記（自筆本）:作者不詳:0"),
                         ("yomei:midoukanpakuki", None))

    def test_copies_do_not_link_to_original(self) -> None:
        # 模本・写本・（模）は原本の ID に結び付けない
        for key in ["ext:京都・陽明文庫:御堂関白記（古写本）:作者不詳:0",
                    "ext:京都・陽明文庫:御堂関白記（模本）:作者不詳:0",
                    "ext:京都・陽明文庫:御堂関白記（模）:作者不詳:0"]:
            with self.subTest(key=key):
                self.assertIsNone(self.m.resolve(key))

    def test_volume_lost_in_title_is_not_linked(self) -> None:
        # 「巻第六(色紙)」のように巻が題名の途中に残るものは、全体の ID に落とさない
        self.assertIsNone(self.m.resolve("ext:和歌山・金剛峯寺蔵:法華経 巻第六(色紙):作者不詳:0"))


if __name__ == "__main__":
    unittest.main()
