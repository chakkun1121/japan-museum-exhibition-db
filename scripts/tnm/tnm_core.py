"""tnm.jp スクレイピング共通処理（取得・パース・状態管理）。

CLIは scrape_tnm.py（手動）、fetch_by_url.py、fetch_from_list.py、discover_weekly.py。
"""

import datetime as dt
import hashlib
import html
import json
import re
import sys
import unicodedata
from html.parser import HTMLParser
from pathlib import Path

# scripts/ 直下の共通ヘルパ（common_http）を import できるようにする
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import common_http  # noqa: E402

BASE = "https://www.tnm.jp/modules/r_exhibition/index.php"
BASE_FREE_PAGE = "https://www.tnm.jp/modules/r_free_page/index.php"


def fetch(url: str) -> str:
    """URL を取得して文字列で返す（robots.txt 確認・5秒間隔・Chrome 相当の UA は common_http が行う）。

    403 などは例外（common_http.Forbidden / HTTPStatusError 相当）として呼び出し側に伝える。
    """
    res = common_http.get(url, referer=BASE)
    res.raise_for_status()
    return res.text


def hall_url(hall_id: int) -> str:
    return f"{BASE}?controller=hall&hid={hall_id}"


def item_url(item_id: int) -> str:
    return f"{BASE}?controller=item&id={item_id}"


def current_item_ids(hall_html: str) -> list[int]:
    """本館ページから展示 item id を出現順・重複なしで取り出す。"""
    ids: list[int] = []
    for m in re.finditer(r"controller=item(?:&amp;|&)id=(\d+)", hall_html):
        i = int(m.group(1))
        if i not in ids:
            ids.append(i)
    return ids


def _squash(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


# ---------------------------------------------------------------------------
# 管理番号の正規化
# ---------------------------------------------------------------------------

_DASHES = "－―‐−–‒"  # 全角ハイフン・ダッシュ類（長音「ー」は含めない）


def normalize_text(s: str) -> str:
    """全角英数字を半角にし、ハイフン類を '-' に統一する。"""
    s = unicodedata.normalize("NFKC", s)
    for d in _DASHES:
        s = s.replace(d, "-")
    return s


# 「所蔵者・寄贈者・列品番号」セルは、番号の前後に寄贈者名や注記が混じり、番号側も
# 範囲（~）や並記（・ , /）を含むため、セル全体から「番号の式」を探して展開する。
# 漢字の接頭辞は列品番号ではない東博の台帳番号（写真・図書・館史資料など）。
_KANJI_PREFIX = r"館史資料|館資|館史|古写真|美写|漢籍|図書帝和|図書|Q-和"
_PREFIX = rf"(?:(?<![A-Za-z])(?:[A-Z]{{1,3}}|ku)-?(?=\d|[a-e]\d|特\d)|(?:{_KANJI_PREFIX})-?(?=\d|H\d))"
_SEG = r"(?:\d+[a-z]?|[A-Za-z]\d+|特\d+|X(?![A-Za-z])|付属)"
_NUM = rf"{_SEG}(?:-{_SEG})*"
_EXPR = re.compile(
    rf"{_PREFIX}{_NUM}"
    rf"(?:\s*[~〜～・･、,/]\s*(?:{_PREFIX}|-?(?=\d)){_NUM})*"
    r"(?:\s*[~〜～・･、,](?!\s*[他ぁ-ん附付]))?"
)
_PREFIX_SPLIT = re.compile(rf"^({_PREFIX})(.*)$")
# 番号の直後に付く「ほか」などの語（番号側に含め、所蔵者には残さない）
_QUALIFIER = re.compile(r"^(?:[\s・,、-]*(?:他|ほか|のうち|の内|附属品|付属品|法|\?))+")
MAX_RANGE = 1000  # これより長い範囲は誤記とみなし、両端だけを採る


def _prepare(cell: str) -> str:
    """番号を探す前の表記ゆれの吸収。"""
    t = unicodedata.normalize("NFKC", _squash(cell))
    for d in _DASHES:
        t = t.replace(d, "-")
    t = re.sub(r"(?<=[A-Z])ー(?=\d)", "-", t)  # TGー2970（長音は番号の区切りのときだけ）
    t = re.sub(r"\b([A-Z])-\1-(?=\d)", r"\1-", t)  # J-J-12838
    # 「N-106-附属」「N-32付属3」「N-46-2付」「J-21473-附2」→ {番号}-付属[-n]
    t = re.sub(r"(?<=\d)-?(?:付属品|附属品|付属|附属|付|附)-?(\d*)",
               lambda m: "-付属" + (f"-{m.group(1)}" if m.group(1) else ""), t)
    t = re.sub(r"(美写\d+)/(\d)(?!\d)", r"\1-\2", t)  # 美写1772/1 は枝番
    # 「A-10569 A-5048・5049」は A-10569-5048・5049 の誤記
    return re.sub(r"\bA-10569 A-(?=\d)", "A-10569-", t)


def _resolve_part(segs: list[str], prefixed: bool, prev: list[str], first: list[str]) -> list[str]:
    """並記・範囲の2番目以降（例: 「・314」「,691-5」「~1832」）を完全な番号にする。"""
    if prefixed:
        return segs
    relative = segs[0] == ""  # 「・-103」のような先頭ハイフン
    segs = [x for x in segs if x]
    main, last = prev[0], prev[-1]
    n, k = len(prev), len(segs)
    if k > 1:
        if not relative and len(segs[0]) >= len(main):
            return segs
        if k == 2 and segs[1] in (last, first[-1]):  # 「-234-102」のように起点を繰り返す表記
            return prev[:-1] + segs[:1]
        return prev[:max(1, n - k)] + segs
    part = segs[0]
    letter = re.match(r"[a-z]", last)
    if letter and part.isdigit():  # KU-a053~55
        return prev[:-1] + [letter.group() + part.zfill(len(last) - 1)]
    if not relative and n > 1 and part.isdigit() and len(main) >= 3 and len(part) >= len(main) and len(part) > len(last):
        return [part]  # 「TJ-625-37・4717」の 4717 は別の番号
    # 下の桁だけの省略（I-19859・60 → 19860、E-5933~36 → 5936）
    if part.isdigit() and last.isdigit() and len(last) - len(part) >= 2:
        full = last[:-len(part)] + part
        if int(full) > int(last):
            return prev[:-1] + [full]
        if n == 1:  # 昇順にならなければ枝番（P-1090,40,41 → P-1090-40・41）
            return prev + [part]
    return prev[:-1] + [part]


def _expand_range(a: list[str], b: list[str]) -> list[list[str]]:
    """a~b を1番号ずつにする。末尾だけが違う昇順の範囲以外は両端のみ。"""
    ma, mb = (re.fullmatch(r"([a-z]?)(\d+)", x[-1]) for x in (a, b))
    if a[:-1] == b[:-1] and ma and mb and ma.group(1) == mb.group(1):
        lo, hi = int(ma.group(2)), int(mb.group(2))
        if lo <= hi < lo + MAX_RANGE:
            width = len(ma.group(2)) if ma.group(1) else 0
            return [a[:-1] + [ma.group(1) + str(i).zfill(width)] for i in range(lo, hi + 1)]
    return [a, b]


def _join_id(prefix: str, segs: list[str]) -> str:
    prefix = prefix.rstrip("-")
    if prefix.lower() == "ku":  # ku-a2 → KU-a002（ColBase の表記）
        segs = [re.sub(r"^([a-e])(\d+)$", lambda m: m.group(1) + m.group(2).zfill(3), x) for x in segs]
        return "KU-" + "-".join(segs)
    if re.fullmatch(r"[A-Z]{1,3}", prefix):
        if segs[0].isdigit():
            segs = [str(int(segs[0])), *segs[1:]]  # TJ-0625 → TJ-625
        return f"{prefix}-" + "-".join(segs)
    return prefix + "-".join(segs)  # 漢字の台帳番号（古写真1000、図書000-267）


def expand_catalog(expr: str) -> list[str]:
    """番号の式を、1番号ずつの管理番号にする（AGENT.md 4.1「1巻=1レコード」）。"""
    tokens = re.split(r"\s*([~〜～・･、,/])\s*", expr)
    ids: list[str] = []
    prefix, prev, first = "", [], []
    for i in range(0, len(tokens), 2):
        token = tokens[i].strip()
        if not token:
            continue
        m = _PREFIX_SPLIT.match(token)
        if m:
            prefix, token = m.group(1), m.group(2)
        segs = _resolve_part(token.split("-"), bool(m), prev, first) if prev else token.split("-")
        first = first or segs
        if i and tokens[i - 1] in "~〜～":
            for x in _expand_range(prev, segs)[1:]:
                ids.append(_join_id(prefix, x))
        else:
            ids.append(_join_id(prefix, segs))
        prev = segs
    return list(dict.fromkeys(ids))


def split_owner_catalog(cell: str) -> tuple[str | None, str | None, list[str]]:
    """「所蔵者・寄贈者・列品番号」セットを (holder, raw_catalog_id, catalog_ids) に分ける。

    例: 「ウィーン万国博覧会事務局引継 K-25667-1」
      -> holder="ウィーン万国博覧会事務局引継", raw="K-25667-1", ids=["K-25667-1"]
    範囲（A-10569-1830~1832）や並記（F-17313･17314）は1番号ずつに展開する。
    番号の後ろの注記（原本=…、原品=…）は holder に含める。
    番号が無い場合（個人蔵など）は ids が空リストで、holder はセルの文字列そのまま。
    """
    text = _squash(cell)
    if not text:
        return None, None, []
    t = _prepare(text)
    m = _EXPR.search(t)
    if not m:
        return _squash(unicodedata.normalize("NFKC", text)), None, []
    before, rest = t[:m.start()], t[m.end():]
    q = _QUALIFIER.match(rest)
    qualifier = q.group() if q else ""
    rest = rest[len(qualifier):]
    # 番号直後の括弧: 旧番号（F-2 や 052-4-1）は捨て、人名や原品の注記は holder に残す
    paren = re.match(r"\s*\(([^()]*)\)", rest)
    if paren:
        inner = paren.group(1)
        rest = ("" if re.fullmatch(r"[A-Za-z0-9・\-]+", inner) else inner + " ") + rest[paren.end():]
    raw = (m.group() + qualifier).strip()
    holder = _squash(f"{before} {rest}").replace(" 、", "、").strip(" 、,・:[]") or None
    return holder, raw, expand_catalog(m.group().strip())


def ext_entity_key(holder: str | None, title: str | None, artist: str | None) -> str:
    """管理番号が無い作品の擬似キー（AGENT.md 4.2）。

    `ext:{所蔵者名}:{正規化作品名}:{作者名}:{巻番号}`。巻は未抽出のため "0"。
    """
    def norm(s: str | None, fallback: str) -> str:
        return _squash(unicodedata.normalize("NFKC", s)) if s else fallback
    return f"ext:{norm(holder, '所蔵者不明')}:{norm(title, '')}:{norm(artist, '作者不詳')}:0"


def ext_hash12(entity_key: str) -> str:
    return hashlib.sha256(entity_key.encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------------------
# 会期（日付）
# ---------------------------------------------------------------------------

_FULL_DATE_RE = re.compile(r"(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日")


def parse_default_period(info_text: str) -> tuple[dt.date | None, dt.date | None]:
    """展示ページの会期（「2026年10月20日（火） ～ 2026年12月6日（日）」）を取り出す。"""
    found = [dt.date(int(y), int(m), int(d)) for y, m, d in _FULL_DATE_RE.findall(info_text)]
    if len(found) >= 2:
        return found[0], found[1]
    if len(found) == 1:
        # 「2026年10月20日（火）～12月6日（日）」のように終了日だけ年を省略する表記
        m = re.search(r"～\s*(\d{1,2})月\s*(\d{1,2})日", info_text)
        if m:
            start = found[0]
            end = dt.date(start.year, int(m.group(1)), int(m.group(2)))
            if end < start:
                end = end.replace(year=start.year + 1)
            return start, end
        return found[0], found[0]
    return None, None


def parse_free_page_period(page: str) -> tuple[dt.date | None, dt.date | None]:
    """特別展の紹介ページ（r_free_page）の会期。

    ページ内には作品ごとの「[展示期間：2011年10月25日(火)～11月13日(日)]」も出てくるため、
    最初に見つかった日付範囲を会期にすると誤る（法然と親鸞展 id=1404 は作品の期間を会期にしていた）。
    会期欄の「会期」の直後の日付を優先する。会期欄が無ければ (None, None)。
    """
    text = _squash(re.sub(r"<[^>]+>", " ", re.sub(r"<(script|style)\b.*?</\1>", " ", page, flags=re.S)))
    m = re.search(r"会\s*期[\s:：]*(\d.{0,40})", text)
    if not m:
        return None, None
    return parse_default_period(m.group(1))


# 備考内の日付。年は省略可能（省略時は基準日に最も近い年を採用する）。曜日の括弧は読み飛ばす。
_D = r"(?:(?<!\d)(\d{4})[年/]\s*)?(?<!\d)(\d{1,2})(?:月|/)\s*(\d{1,2})日?(?:\s*\([月火水木金土日祝・]+\))?"
# 終了日は月を省くこともある（「8/4～23」「7/22～26」＝同じ月の日）。その場合は 7番目のグループに日が入る。
_INTERVAL_RE = re.compile(rf"(?:{_D})?\s*[～〜~]\s*(?:{_D}|(\d{{1,2}})(?![\d/月年]))?")
# 直後にこれが続く期間は、展示していない期間（貸与・取り下げ・パネル展示への差し替え）
_NOT_SHOWN_RE = re.compile(
    r"\s*(?:まで|の間|は)?[、\s]*(?:一時)?(?:貸与|取り下げ|展示(?:しておりません|していません|されません)|パネル)")


def _resolve(
    year: str | None,
    month: str,
    day: str,
    ref: dt.date,
    lo: dt.date | None = None,
    hi: dt.date | None = None,
) -> dt.date | None:
    m, d = int(month), int(day)
    try:
        if year:
            return dt.date(int(year), m, d)
        # 年省略: 基準日の前後1年の候補から選ぶ（年またぎの補正も兼ねる）。
        # 会期（lo〜hi）の中に入る候補があれば、それを優先する。
        # 例: 会期 2019-04-02〜2020-04-05 の「11/26～」は 2019-11-26（2018-11-26 は会期前）。
        candidates = [dt.date(ref.year + k, m, d) for k in (-1, 0, 1)]
        if lo and hi:
            inside = [c for c in candidates if lo <= c <= hi]
            if inside:
                candidates = inside
        return min(candidates, key=lambda c: abs((c - ref).days))
    except ValueError:
        return None


def note_periods(
    raw_note: str | None,
    default_start: dt.date | None,
    default_end: dt.date | None,
) -> list[dict]:
    """備考欄の日付から個別の展示期間を作る。展示期間が分かれていれば複数件を返す。

    - 「A～B」: 開始・終了の両方を上書き
    - 「A～」: 開始のみ上書き（終了は既定値のまま）
    - 「～B」: 終了のみ上書き（開始は既定値のまま）
    - 「～B、C～」のように複数あれば、それぞれを1件にする（重なる・連続するものはまとめる）
    開始が終了より後になる期間は使わない。使える期間が無ければ既定の会期。
    「展示しておりません」「取り下げ」などの期間は除く（全期間が除かれれば空のリスト）。
    ただし、除く期間の中に収まる展示期間が明記されていれば、それは残す（別の展示室で展示など）。
    上書きした場合は date_overridden_by_note=True。
    """
    note = normalize_text(raw_note or "")
    ref_start = default_start or dt.date.today()
    ref_end = default_end or ref_start
    found: list[tuple[dt.date, dt.date]] = []
    hidden: list[tuple[dt.date, dt.date]] = []
    for m in _INTERVAL_RE.finditer(note):
        if not (m.group(2) or m.group(5)):
            continue
        start = (
            _resolve(m.group(1), m.group(2), m.group(3), ref_start, default_start, default_end)
            if m.group(2) else default_start
        )
        if m.group(5):
            end = _resolve(m.group(4), m.group(5), m.group(6), ref_end, default_start, default_end)
        elif m.group(7) and m.group(2):
            end = _resolve(None, m.group(2), m.group(7), ref_end, default_start, default_end)
        else:
            end = default_end
        if not start or not end:
            continue
        if end < start and m.group(2) and m.group(5):
            # 年またぎ、または出典の年の誤記（「2008年12月～2008年3月」）。開始より後の最初の月日にする
            later = [_resolve(str(start.year + k), m.group(5), m.group(6), ref_end) for k in (0, 1)]
            end = next((d for d in later if d and d >= start), end)
            if m.group(4) and default_end and start <= default_end < end:
                end = default_end
        if start <= end:
            (hidden if _NOT_SHOWN_RE.match(note, m.end()) else found).append((start, end))

    merged: list[tuple[dt.date, dt.date]] = []
    for start, end in sorted(found):
        if merged and start <= merged[-1][1] + dt.timedelta(days=1):
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))

    overridden = bool(merged or hidden)
    periods = merged or [(default_start, default_end)]
    for off_start, off_end in hidden:
        rest = []
        for start, end in periods:
            if not start or not end or end < off_start or start > off_end or (
                    merged and off_start <= start and end <= off_end):
                rest.append((start, end))
                continue
            if start < off_start:
                rest.append((start, off_start - dt.timedelta(days=1)))
            if end > off_end:
                rest.append((off_end + dt.timedelta(days=1), end))
        periods = rest

    return [
        {
            "start_date": start.isoformat() if start else None,
            "end_date": end.isoformat() if end else None,
            "date_overridden_by_note": overridden,
        }
        for start, end in periods
    ]


# ---------------------------------------------------------------------------
# HTML パース
# ---------------------------------------------------------------------------


class _TableParser(HTMLParser):
    """`<table class="listA ...">` を行列に変換する簡易パーサ。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[dict]]] = []
        self._table: list[list[dict]] | None = None
        self._row: list[dict] | None = None
        self._cell: dict | None = None

    def handle_starttag(self, tag, attrs):
        cls = dict(attrs).get("class", "") or ""
        if tag == "table" and "listA" in cls.split():
            self._table = []
        elif tag == "tr" and self._table is not None:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = {"text": [], "is_header": tag == "th" or "title" in cls.split()}
        elif tag == "br" and self._cell is not None:
            self._cell["text"].append(" ")

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append({
                "text": _squash("".join(self._cell["text"])),
                "is_header": self._cell["is_header"],
            })
            self._cell = None
        elif tag == "tr" and self._row is not None and self._table is not None:
            if self._row:
                self._table.append(self._row)
            self._row = None
        elif tag == "table" and self._table is not None:
            self.tables.append(self._table)
            self._table = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell["text"].append(data)


HEADER_KEYS = {
    "指定": "designation",
    "名称": "title",
    "員数": "count",
    "作者・出土・伝来": "artist",
    "時代・年代世紀": "era",
    "備考": "raw_note",
}
# 指定区分（東博表記 → 正規化値）。未知の表記は取りこぼさないよう例外にする。
DESIGNATION_MAP = {
    "国宝": "national-treasure",
    "重文": "important-cultural-property",
    "重美": "important-art-object",
}


def normalize_designation(raw: str | None) -> str:
    if not raw:
        return "none"
    key = _squash(raw)
    if key not in DESIGNATION_MAP:
        raise ValueError(f"unknown designation: {raw!r}")
    return DESIGNATION_MAP[key]


OWNER_HEADER = "所蔵者・寄贈者・列品番号"

# ケースC（AGENT.md 4.1）: 親番号のみで複数巻がまとめて展示される表記。
# 「巻上・巻中」「上・中・下」（巻の字は省略可）と「全3巻」「全3巻のうち」を扱う。
_VOLUME_ORDER = {"上": 1, "中": 2, "下": 3}
_VOLUME_LIST = re.compile(r"(?:巻)?(上|中|下)(?:\s*[・･,、/]\s*(?:巻)?(上|中|下))+")
_VOLUME_ALL = re.compile(r"全\s*(\d+)\s*巻")
_PARENT_ONLY = re.compile(r"[A-Z]{1,3}-\d+")


def strip_volume_phrase(cell_text: str) -> str:
    """セルから巻の指定の語（「巻上・巻中」「全3巻」）を取り除く。"""
    t = unicodedata.normalize("NFKC", _squash(cell_text))
    t = _VOLUME_LIST.sub(" ", t)
    return _VOLUME_ALL.sub(" ", t)


def volume_plan(cell_text: str) -> list[tuple[int, str | None]] | None:
    """セル内の巻指定から (巻番号, 巻の表記) の一覧を返す。判定できなければ None。

    「巻上・巻中」→ [(1, "巻上"), (2, "巻中")]、「全3巻」→ [(1, None), (2, None), (3, None)]。
    1巻だけの指定や巻の表記がないものは None（ケースB/Dとして従来どおり扱う）。
    """
    t = unicodedata.normalize("NFKC", _squash(cell_text))
    m = _VOLUME_LIST.search(t)
    if m:
        marks = sorted({_VOLUME_ORDER[x] for x in re.findall(r"上|中|下", m.group())})
        if len(marks) >= 2:
            names = {1: "巻上", 2: "巻中", 3: "巻下"}
            return [(i, names[i]) for i in marks]
    m = _VOLUME_ALL.search(t)
    if m and int(m.group(1)) >= 2:
        return [(i, None) for i in range(1, int(m.group(1)) + 1)]
    return None


def _head_key(text: str) -> str:
    """見出しの比較用。空白を除く（「所蔵者・寄贈者・ 列品番号」のような表記ゆれに備える）。"""
    return re.sub(r"\s+", "", text)


_HEADER_MAP = {_head_key(k): v for k, v in HEADER_KEYS.items()}


def parse_items(item_html: str) -> list[dict]:
    """展示ページの作品テーブルを作品 dict のリストにする（会期の上書き前の状態）。"""
    parser = _TableParser()
    parser.feed(item_html)
    works: list[dict] = []
    for rows in parser.tables:
        if not rows:
            continue
        header_cells = rows[0]
        if not all(c["is_header"] for c in header_cells):
            continue
        headers = [_head_key(c["text"]) for c in header_cells]
        if _head_key(OWNER_HEADER) not in headers and _head_key("名称") in headers:
            print(f"warn: 所蔵者の列が見つかりません（見出し: {headers}）", file=sys.stderr)
        for row in rows[1:]:
            if len(row) != len(headers):
                print(f"warn: 列数が見出しと合わない行を飛ばしました（{len(row)} != {len(headers)}）: "
                      f"{row[1]['text'][:30] if len(row) > 1 else ''}", file=sys.stderr)
                continue
            base: dict = {}
            holder, raw_cat, cat_ids = None, None, []
            owner_text = ""
            for head, cell in zip(headers, row):
                if head == _head_key(OWNER_HEADER):
                    owner_text = cell["text"]
                    holder, raw_cat, cat_ids = split_owner_catalog(owner_text)
                elif head == _head_key("指定"):
                    try:
                        base["designation"] = normalize_designation(cell["text"])
                    except ValueError:
                        # 未知の表記で run 全体を止めない。値は null にし、表記を警告に残して確認できるようにする
                        print(f"warn: 未知の指定表記のため designation を null にしました: {cell['text']!r}",
                              file=sys.stderr)
                        base["designation"] = None
                elif head in _HEADER_MAP:
                    base[_HEADER_MAP[head]] = cell["text"] or None
                # 先頭列（おすすめ）と未知の列は出力しない
            if not any(base.values()) and not holder:
                continue
            base["holder"] = holder
            base["raw_catalog_id"] = raw_cat
            # ケースC: 親番号のみ＋複数巻の指定は巻数分のレコードに展開する（枝番 -1, -2, ...）
            plan = volume_plan(owner_text) if owner_text else None
            if plan and cat_ids and len(cat_ids) == 1 and _PARENT_ONLY.fullmatch(cat_ids[0]):
                # 巻の指定の語は所蔵者（holder）に残さない
                holder, raw_cat, cat_ids = split_owner_catalog(strip_volume_phrase(owner_text))
                base["holder"], base["raw_catalog_id"] = holder, raw_cat
                for idx, label in plan:
                    cid = f"{cat_ids[0]}-{idx}"
                    works.append({**base, "catalog_id": cid, "entity_key": f"tnm:{cid}",
                                  "volume_index": idx, "volume_or_part": label})
                continue
            # 複数番号は1番号ずつ別レコードに展開する（同名作品が複数になるのは仕様）
            if cat_ids:
                for cid in cat_ids:
                    works.append({**base, "catalog_id": cid, "entity_key": f"tnm:{cid}"})
            else:
                key = ext_entity_key(holder, base.get("title"), base.get("artist"))
                works.append({
                    **base,
                    "catalog_id": None,
                    "entity_key": key,
                    "entity_key_hash": ext_hash12(key),
                })
    return works


def parse_location(item_html: str) -> dict:
    """展示ページから会場（ホール名）と展示室を取り出す。"""
    location: dict = {"hall": None, "hall_id": None, "room": None}
    m = re.search(
        r'<li class="current">\s*<a href="[^"]*controller=hall(?:&amp;|&)hid=(\d+)"[^>]*>.*?<span>(.*?)</span>',
        item_html, re.S)
    if m:
        location["hall_id"] = int(m.group(1))
        location["hall"] = _squash(re.sub(r"<[^>]+>", "", m.group(2)))
    m = re.search(r'<p class="info">(.*?)</p>', item_html, re.S)
    if m:
        first = re.split(r"<br\s*/?>", m.group(1))[0]
        location["room"] = _squash(re.sub(r"<[^>]+>", "", first)) or None
    return location


def parse_period_text(item_html: str) -> str:
    m = re.search(r'<p class="info">(.*?)</p>', item_html, re.S)
    return _squash(re.sub(r"<[^>]+>", " ", m.group(1))) if m else ""


def is_missing_page(page: str) -> bool:
    """存在しない展示IDは HTTP 200 のエラーページ（タイトルに「作品リスト」が無い）で返る。"""
    m = re.search(r"<title>(.*?)</title>", page, re.S)
    return not (m and "作品リスト" in m.group(1))


def scrape_item(item_id: int) -> dict:
    return build_exhibition(item_id, fetch(item_url(item_id)))


def build_exhibition(item_id: int, page: str) -> dict:
    default_start, default_end = parse_default_period(parse_period_text(page))
    # 備考欄は再パース検証用に無加工で残す（raw_note）。展示期間が分かれる作品は期間ごとに1件。
    works = [
        {**w, **period}
        for w in parse_items(page)
        for period in note_periods(w.get("raw_note"), default_start, default_end)
    ]
    return {
        "source": item_url(item_id),
        "exhibition_id": item_id,
        "location": parse_location(page),
        "default_start_date": default_start.isoformat() if default_start else None,
        "default_end_date": default_end.isoformat() if default_end else None,
        "items": works,
    }


DEFAULT_STATUS = Path(__file__).resolve().parents[2] / "data" / "tnm" / "scan_status.json"


def already_ended(json_path: Path) -> bool:
    """既存JSONの default_end_date が過去なら True（再取得しない）。"""
    if not json_path.exists():
        return False
    data = json.loads(json_path.read_text(encoding="utf-8"))
    end = data.get("default_end_date")
    return bool(end) and dt.date.fromisoformat(end) < dt.date.today()


def load_status(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def save_status(path: Path, status: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = {k: status[k] for k in sorted(status, key=int)}
    path.write_text(json.dumps(ordered, indent=1) + "\n", encoding="utf-8")


def write_json(data: dict, out: Path | None) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if out is None:
        sys.stdout.write(text)
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(f"wrote {out} ({len(data['items'])} items)", file=sys.stderr)




DEFAULT_OUTDIR = Path(__file__).resolve().parents[2] / "data" / "tnm" / "exhibitions"


def fetch_ids(ids, outdir: Path, status_path: Path = DEFAULT_STATUS, force: bool = False) -> dict:
    """ID群を取得して保存する（定期実行の共通処理）。

    ルール（AGENT.md 3章）:
    - 会期終了済み（既存JSONの default_end_date < 今日）: 再取得しない。
    - 記録上 missing / no_works（404・作品なし）: 再取得しない（force を除く）。
    - 未取得のID: 取得して保存する（新規）。
    - 取得済みで会期中のID: 再取得し、内容が変わっていれば上書き（updated）、
      同じなら何もしない（unchanged）。備考欄の追記や展示替えを拾うため。

    scan_status.json が存在すれば記録を参照して結果を更新する。存在しなければ
    記録は作らず、{id}.json の有無だけで判断する。
    """
    use_status = status_path.exists()
    status = load_status(status_path) if use_status else None
    counts = {"new": 0, "updated": 0, "unchanged": 0, "missing": 0, "no_works": 0,
              "skipped": 0, "failed": 0}
    outdir.mkdir(parents=True, exist_ok=True)
    for i in ids:
        out = outdir / f"{i}.json"
        if already_ended(out):
            counts["skipped"] += 1
            continue
        recorded = status.get(str(i)) if use_status else None
        if not force and recorded in ("missing", "no_works"):
            counts["skipped"] += 1
            continue
        try:
            page = fetch(item_url(i))
        except Exception as e:  # 失敗は記録せず、次回再試行
            print(f"FAILED {i}: {e}", file=sys.stderr)
            counts["failed"] += 1
            continue
        if is_missing_page(page):
            result = "missing"
        else:
            data = build_exhibition(i, page)
            if not data["items"]:
                result = "no_works"
                print(f"no works {i}", file=sys.stderr)
            elif out.exists():
                old = json.loads(out.read_text(encoding="utf-8"))
                if old == data:
                    result = "unchanged"
                else:
                    write_json(data, out)
                    result = "updated"
            else:
                write_json(data, out)
                result = "new"
        counts[result] += 1
        if use_status and result in ("missing", "no_works", "new", "updated", "unchanged"):
            status[str(i)] = "found" if result in ("new", "updated", "unchanged") else result
            save_status(status_path, status)
    return counts
