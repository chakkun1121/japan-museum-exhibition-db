"""所蔵先データ（data/holdings/works.json）の ID 生成と、展示データとの突き合わせ。

管理番号のない原本の ID は `work:{名称の読みのローマ字}`。巻が分かる場合は `-{巻番号}`、
巻の指定はあるが番号が特定できない場合は `-0`（AGENT.md 4.1 と同じ）。
"""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = ROOT / "data" / "holdings" / "works.json"

# --- ローマ字 ---
_BASE = dict(zip(
    "あいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよらりるれろわゐゑをんがぎぐげござじずぜぞだぢづでどばびぶべぼぱぴぷぺぽゔ",
    ("a i u e o ka ki ku ke ko sa shi su se so ta chi tsu te to na ni nu ne no ha hi fu he ho ma mi mu me mo "
     "ya yu yo ra ri ru re ro wa i e o n ga gi gu ge go za ji zu ze zo da ji zu de do ba bi bu be bo pa pi pu pe po vu").split()))
_SMALL = {"ゃ": "ya", "ゅ": "yu", "ょ": "yo"}
_SMALL_V = dict(zip("ぁぃぅぇぉゎ", "a i u e o a".split()))


def romaji(kana: str) -> str:
    s = unicodedata.normalize("NFKC", kana)
    s = "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in s)
    out, double = "", False
    for c in s:
        if c == "っ":
            double = True
            continue
        if c in _SMALL and out.endswith("i"):
            stem = out[:-1]
            r = _SMALL[c][1:] if stem.endswith(("sh", "ch", "j")) else _SMALL[c]
            out = stem + r
            continue
        if c in _SMALL_V and out:
            out = out[:-1] + _SMALL_V[c]
            continue
        r = _BASE.get(c) or (c.lower() if c.isascii() and c.isalnum() else "")
        if double and r:
            r, double = r[0] + r, False
        out += r
    return out


_KANA_MATERIAL = re.compile(
    r"^(?:(?:しほん|けんぽん|こんし|こんぺき)?(?:ちゃくしょく|ぼくがたんさい|ぼくが|はくびょう|たんさい|きんでい|こんじきんでい|こんしきんじ|こんし|しほん|けんぽん))+")


def slug(kana: str) -> str:
    k = re.sub(r"[〈（(【].*?[〉）)】]", "", unicodedata.normalize("NFKC", kana))
    k = re.sub(r"[\s・、,]", "", k)
    k = _KANA_MATERIAL.sub("", k) or k
    return romaji(k)[:80]


# --- 突き合わせ ---
_MATERIAL = re.compile(
    r"^(?:紙本|絹本|麻布|綾本|紺紙|紫紙|彩箋|板絵|白描絵料紙)?(?:金地)?(?:著色|着色|墨画淡彩|墨画|淡彩|白描|金字|銀字|金銀字|墨書)+|^(?:紙本|絹本)")
_TITLE_SYNONYM = {"鳥獣戯画": "鳥獣人物戯画", "一遍聖絵": "一遍上人絵伝", "一遍聖": "一遍上人絵伝"}
_HOLDER_SYNONYM = {"東寺": "教王護国寺", "徳川黎明会": "徳川美術館", "阪急文化財団": "逸翁美術館"}
_VOL_WORDS = {"甲": 1, "乙": 2, "丙": 3, "丁": 4, "上": 1, "中": 2, "下": 3,
              "飛倉": 1, "山崎長者": 1, "延喜加持": 2, "尼公": 3}


def title_keys(title: str) -> list[str]:
    """比較用のキー。[括弧の記号だけ除いたもの, 括弧の中身も除いたもの(4文字以上)]"""
    def core(t: str) -> str:
        t = re.sub(r"[\s「」『』・,、/／]", "", t)
        t = _MATERIAL.sub("", t)
        t = _TITLE_SYNONYM.get(t, t)
        t = re.sub(r"(?:絵巻物|絵巻|絵詞|屏風)$", "", t)
        return _TITLE_SYNONYM.get(t, t)
    s = unicodedata.normalize("NFKC", title or "")
    full = core(re.sub(r"[〈〉()【】<>]", "", s))
    rest, n = s, 1
    while n:  # 括弧は入れ子になる（〈／（法相宗秘事絵詞）〉）ので内側から除く
        rest, n = re.subn(r"[〈(【<][^〈〉()【】<>]*[〉)】>]", "", rest)
    short = core(rest)
    keys = [full] if full else []
    if short != full and len(short) >= 4:
        keys.append(short)
    return keys


def holder_key(holder: str) -> str:
    h = unicodedata.normalize("NFKC", holder or "")
    h = h.split("・", 1)[1] if re.match(r"^[^・]{2,4}・", h) else h
    h = re.sub(r"\s|(?:公益|一般)?(?:財団|社団)法人|宗教法人|独立行政法人|国立大学法人|学校法人", "", h)
    h = re.sub(r"[(].*?[)]", "", h)
    return _HOLDER_SYNONYM.get(h, h)


def split_volume(title: str, vol: str) -> tuple[str, str | None]:
    """題名末尾の巻表記を分離する。"""
    m = re.search(r"[\s　]*(巻第?[0-9一二三四上中下甲乙丙丁]+|[甲乙丙丁上中下]巻|第[0-9一二三四]+巻|(?:飛倉|山崎長者|延喜加持|尼公)の?巻)$", title)
    if m:
        return title[:m.start()], m.group(1)
    return title, None if vol in ("", "0") else vol


def volume_number(label: str | None, quantity: str | None = None) -> int | None:
    """巻表記 → 番号。指定なしは None、特定不能は 0。quantity は員数（2巻本の「下」は 2）。"""
    if not label:
        return None
    s = unicodedata.normalize("NFKC", label)
    s = re.sub(r"^(?:巻第?|第)|[巻帖]$", "", s).removesuffix("の")
    if s == "下" and unicodedata.normalize("NFKC", quantity or "") == "2巻":
        return 2
    m = re.fullmatch(r"([一二三四五六七八九]?)(十)?([一二三四五六七八九]?)", s)
    if s and m:
        d = {c: i for i, c in enumerate("一二三四五六七八九", 1)}
        if m[2]:
            return d.get(m[1], 1) * 10 + d.get(m[3], 0)
        if not (m[1] and m[3]):
            return d[m[1] or m[3]]
    if s.isdigit():
        return int(s)
    return _VOL_WORDS.get(s, 0)


# 題名と所蔵者が同じでも別の作品（確認して足す）
_NOT_SAME = {"ext:京都・仁和寺:孔雀明王像:源證筆:0",
             "ext:国(文化庁):和漢朗詠集(色紙):作者不詳:0",  # 指定は「雲紙」の別の本
             "ext:京都・東寺:両界曼荼羅図:作者不詳:0",  # 東寺には複数あり、どれか分からない
             "ext:皇居三の丸尚蔵館:和漢朗詠集 巻上:尊朝法親王:0"}  # 同上（天正18年の写本）


class Matcher:
    def __init__(self, items: dict[str, dict]):
        self.items = items
        self.index: dict[tuple[str, str], set[str]] = {}
        for key, v in items.items():
            if not key.startswith("ext:"):
                holders = {holder_key(h) for h in (v.get("holder"), v.get("storage"), v.get("owner")) if h}
                for h in holders:
                    for t in title_keys(v["title"]):
                        self.index.setdefault((h, t), set()).add(key)

    def resolve(self, entity_key: str) -> tuple[str, int | None] | None:
        """ext: キーに対応する登録IDと巻番号。一意に決まらなければ None。"""
        parts = entity_key.split(":")
        if parts[0] != "ext" or len(parts) < 5:
            return None
        holder, title, artist, vol = parts[1], ":".join(parts[2:-2]), parts[-2], parts[-1]
        # "#1" などは同名の別作品。自賛以外の「〜賛」は同じ画題の別の一幅。
        if entity_key in _NOT_SAME or "#" in vol or (artist.endswith("賛") and artist != "自賛") or artist.endswith(("著", "模写")):
            return None
        title, label = split_volume(title, vol)
        h = holder_key(holder)
        keys = title_keys(title)
        # （元禄本）（敷曼荼羅）などは別の本を指すので、括弧の中身を落とした比較はしない
        if re.search(r"[（(〈【][^（）()〈〉【】]*(?:(?<!承久)本|模|模写|曼荼羅)[）)〉】]", title):
            keys = keys[:1]
        for t in keys:
            found = self.index.get((h, t), set())
            if len(found) == 1:
                key = next(iter(found))
                return key, volume_number(label, self.items[key].get("quantity"))
        return None


def load_registry() -> dict[str, dict]:
    if not REGISTRY.exists():
        return {}
    return json.loads(REGISTRY.read_text(encoding="utf-8"))["items"]
