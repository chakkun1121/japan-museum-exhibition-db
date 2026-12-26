"""所蔵先データ（data/holdings/{所蔵者}.json）の読み込みと、展示データとの突き合わせ。

管理番号のない作品の ID は `{所蔵者の識別子}:{キー}`。キーは公開DBの作品ID（status=verified）か、
作品名の読みのローマ字（status=unverified）。巻ごとの ID は各項目の volumes / unnumbered にある。
"""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOLDINGS_DIR = ROOT / "data" / "holdings"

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

# 同じ作品（絵巻）の中の副題ごとの通し番号。{作品名: {副題: (開始の巻番号, 巻数)}}
# 例: 華厳宗祖師絵伝は 義湘絵 巻1〜4、元暁絵 巻1〜3 を通し番号 1〜7 とする（works.json の 7巻）。
_SERIES = {
    "華厳宗祖師絵伝": {"義湘絵": (1, 4), "元暁絵": (5, 3)},
}

# 模本・写本。原本（元の作品）の ID には結び付けない。模本同士、写本同士だけ結び付ける。
_COPY_RE = re.compile(r"模本|模写|写本|[（(〈【]模[）)〉】]|復元模写")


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
    h = re.sub(r"(?<=[寺館院庫会])蔵$", "", h)  # 「高山寺蔵」「○○館蔵」は所蔵者そのもの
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
             "ext:皇居三の丸尚蔵館:和漢朗詠集 巻上:尊朝法親王:0",  # 同上（天正18年の写本）
             "ext:静岡県立美術館:富士三保松原図:原在中筆:0",  # 室町の屏風とは別の作品
             "ext:静岡県立美術館:富士三保松原図:狩野永岳筆:0"}  # 同上


def _year(value: str | None) -> int | None:
    """明記された単一年だけ比較する。年の範囲・複数年は判断しない。"""
    text = unicodedata.normalize("NFKC", value or "")
    years = re.findall(r"(?<![0-9])(?:1[0-9]{3}|20[0-9]{2})(?![0-9])", text)
    return int(years[0]) if len(years) == 1 else None


def _era_interval(value: str | None) -> tuple[int, int] | None:
    """西暦か世紀が明確な場合のみ比較範囲にする。"""
    text = unicodedata.normalize("NFKC", value or "")
    if re.search(r"頃|ごろ|末.*初|以降|以前|または|もしくは|伝", text):
        return None
    year = _year(text)
    if year is not None:
        return year, year
    match = re.search(r"(?<![0-9])(\d{1,2})(?:\s*[~〜～-]\s*(\d{1,2}))?世紀", text)
    if not match:
        return None
    first, last = int(match[1]), int(match[2] or match[1])
    if not (1 <= first <= last <= 21):
        return None
    return (first - 1) * 100 + 1, last * 100


def _artist(value: str | None) -> str | None:
    text = unicodedata.normalize("NFKC", value or "").strip()
    if not text or any(s in text for s in ("不詳", "不明", "伝", "派", "作風", "合作", "等", "か")):
        return None
    text = re.sub(r"(?:筆|作|画|書)$", "", text)
    return re.sub(r"[\s・]", "", text) or None


def _conflicts(source: dict, target: dict) -> bool:
    a, b = _era_interval(source.get("era")), _era_interval(target.get("era"))
    if a is not None and b is not None and (a[1] < b[0] or b[1] < a[0]):
        return True
    a, b = _artist(source.get("artist")), _artist(target.get("artist"))
    return a is not None and b is not None and a != b


def ambiguity_keys(records: list[dict]) -> set[tuple[str, str, bool]]:
    """展示全体の同じ所蔵者・題名に食い違う制作年または作者があれば保留。"""
    grouped: dict[tuple[str, str, bool], list[dict]] = {}
    for record in records:
        holder, title = record.get("holder"), record.get("title")
        if not holder or not title:
            continue
        title, _ = split_volume(title, "0")
        keys = title_keys(title)
        if not keys:
            continue
        key = (holder_key(holder), keys[0], bool(_COPY_RE.search(title)))
        grouped.setdefault(key, []).append(record)
    ambiguous = set()
    for key, items in grouped.items():
        eras = {_era_interval(i.get("era")) for i in items} - {None}
        artists = {_artist(i.get("artist")) for i in items} - {None}
        conflicting_eras = bool(eras) and max(a for a, _ in eras) > min(b for _, b in eras)
        if conflicting_eras or len(artists) > 1:
            ambiguous.add(key)
    return ambiguous


class Matcher:
    def __init__(self, items: dict[str, dict], ambiguous: set[tuple[str, str, bool]] | None = None):
        self.items = items
        self.ambiguous = ambiguous or set()
        self.index: dict[tuple[str, str], set[str]] = {}
        for key, v in items.items():
            if not key.startswith("ext:"):
                holders = {holder_key(h) for h in (v.get("holder"), v.get("storage"), v.get("owner")) if h}
                for h in holders:
                    for t in title_keys(v["title"]):
                        self.index.setdefault((h, t), set()).add(key)

    def _lookup(self, h: str, keys: list[str], copy: bool, facts: dict | None = None) -> str | None:
        """所蔵者と題名が一意に一致する登録 ID。模本・写本は模本・写本どうしだけ一致させる。"""
        for t in keys:
            # 登録側は「〈自筆本…／写本…〉」のような併記の括弧の中を見ない（原本の作品名の本体で判定する）
            found = {k for k in self.index.get((h, t), set())
                     if bool(_COPY_RE.search(re.split(r"[〈（(【]", self.items[k]["title"], maxsplit=1)[0])) == copy}
            if found:
                # 事実が欠ける候補も残す。消去できるのは明白に矛盾する候補のみ。
                compatible = {k for k in found if not _conflicts(facts or {}, self.items[k])}
                return next(iter(compatible)) if len(compatible) == 1 else None
        return None

    def resolve(self, entity_key: str, facts: dict | None = None) -> tuple[str, int | None] | None:
        """ext: キーに対応する登録IDと巻番号。一意に決まらなければ None。"""
        parts = entity_key.split(":")
        if parts[0] != "ext" or len(parts) < 5:
            return None
        holder, title, artist, vol = parts[1], ":".join(parts[2:-2]), parts[-2], parts[-1]
        # 旧データでは展示館などが ext キーの所蔵者になっていることがある。
        # 明示された所蔵者と一致しないキーは別作品を指しうるため保留する。
        if facts and facts.get("holder") and holder_key(facts["holder"]) != holder_key(holder):
            return None
        # "#1" などは同名の別作品。自賛以外の「〜賛」は同じ画題の別の一幅。
        if entity_key in _NOT_SAME or "#" in vol or (artist.endswith("賛") and artist != "自賛") or artist.endswith(("著", "模写")):
            return None
        facts = dict(facts or {})
        if not facts.get("artist"):
            facts["artist"] = artist
        copy = bool(_COPY_RE.search(title))
        title, label = split_volume(title, vol)
        # 「法華経 巻第六(色紙)」のように巻が途中に残るものは、巻を落として全体の ID に結び付けない
        if label is None and re.search(r"巻第?[0-9一二三四五六七八九十]+|[上中下]巻", title):
            return None
        h = holder_key(holder)
        full_keys = title_keys(title)
        if full_keys and (h, full_keys[0], copy) in self.ambiguous:
            return None

        # 通し番号を持つ作品（_SERIES）: 副題と巻の番号から -N を決める
        for name, subs in _SERIES.items():
            if not title.startswith(name):
                continue
            sub = unicodedata.normalize("NFKC", title[len(name):]).strip()
            if not sub or sub not in subs:
                return None  # 副題が無い「巻第二」などは義湘絵・元暁絵のどちらか分からない
            start, count = subs[sub]
            n = volume_number(label)
            if not n or n > count:
                return None
            key = self._lookup(h, title_keys(name), copy, facts)
            return (key, start + n - 1) if key else None

        keys = title_keys(title)
        # （元禄本）（敷曼荼羅）などは別の本を指すので、括弧の中身を落とした比較はしない。
        # ただし「（自筆本）」は作品そのもの（写本とは別の本）なので、括弧を落とした比較をする。
        if re.search(r"[（(〈【][^（）()〈〉【】]*(?:(?<!承久)(?<!自筆)本|模|模写|曼荼羅)[）)〉】]", title):
            keys = keys[:1]
        key = self._lookup(h, keys, copy, facts)
        if key is None:
            return None
        return key, volume_number(label, self.items[key].get("quantity"))


def load_registry() -> dict[str, dict]:
    """data/holdings/{所蔵者}.json の作品を、キー（所蔵者:キー）→ 項目 の辞書にする（`_` で始まるファイルは除く）。"""
    items: dict[str, dict] = {}
    for f in sorted(HOLDINGS_DIR.glob("*.json")):
        if f.name.startswith("_"):
            continue
        for key, v in json.loads(f.read_text(encoding="utf-8"))["items"].items():
            items[key] = v
    return items


def new_ids(key: str, item: dict, vol: int | None) -> list[str]:
    """Matcher が決めた登録キーと巻番号から、展示データに書く ID を決める。
    所蔵者:キー形式の項目は id / volumes / unnumbered を使い、ColBase などの管理番号の項目は `-{巻}` を付ける。"""
    if not any(k in item for k in ("id", "volumes", "unnumbered")):
        return [key if vol is None else f"{key}-{vol}"]
    num = None if vol is None else str(vol)
    if num is not None and num in item.get("volumes", {}):
        return [item["volumes"][num]]
    if "id" in item:
        return [item["id"]]  # ID が1つだけ。巻は volume_or_part に残る
    if "unnumbered" in item and num in (None, "0"):
        return list(item["unnumbered"])
    if "volumes" in item and num is None:
        first = next(iter(item["volumes"].values()))
        return [re.sub(r"-\d+$", "", first)] if item.get("status") == "unverified" else []
    return []


def base_ids(items: dict[str, dict]) -> dict[str, str]:
    """新 ID → 親 ID（by_base_id のキー）。巻・枝をまとめて引けるようにする。
    公開DBの作品ID「NNNNNN-VVV-SSS」は先頭6桁、確認できていない巻ごとの仮 ID「slug-N」は枝番を除く。"""
    out: dict[str, str] = {}
    for item in items.values():
        pairs = [(item["id"], False)] if "id" in item else []
        pairs += [(v, True) for v in item.get("volumes", {}).values()]
        pairs += [(v, True) for v in item.get("unnumbered", [])]
        for new_id, is_vol in pairs:
            key = new_id.partition(":")[2]
            base = key
            if re.fullmatch(r"\d{6}(?:-\d{3}){2,3}", key):
                base = key[:6]
            elif is_vol and item.get("status") == "unverified":
                base = re.sub(r"-\d+$", "", key)
            out[new_id] = base
    return out
