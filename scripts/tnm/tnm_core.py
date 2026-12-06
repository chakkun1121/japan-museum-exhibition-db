"""tnm.jp スクレイピング共通処理（取得・パース・状態管理）。

CLIは scrape_tnm.py（手動）、fetch_by_url.py、fetch_from_list.py、discover_weekly.py。
"""

import datetime as dt
import hashlib
import html
import json
import re
import sys
import time
import unicodedata
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

BASE = "https://www.tnm.jp/modules/r_exhibition/index.php"
USER_AGENT = "Mozilla/5.0 (compatible; tnm-exhibition-scraper/0.1)"
REQUEST_INTERVAL_SEC = 5.0  # AGENT.md 2章の3〜5秒の上限。実際にHTTPリクエストした時だけ待つ（スキップ時は待たない）

_last_request = 0.0


def fetch(url: str) -> str:
    """URL を取得して文字列で返す。リクエスト間隔を空ける。"""
    global _last_request
    wait = REQUEST_INTERVAL_SEC - (time.time() - _last_request)
    if wait > 0:
        time.sleep(wait)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as res:
        raw = res.read()
    _last_request = time.time()
    return raw.decode("utf-8", errors="replace")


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


def normalize_catalog(token: str) -> str:
    """管理番号内のダッシュ類を '-' に統一し、空白を除く。"""
    t = unicodedata.normalize("NFKC", token).replace(" ", "")
    for d in _DASHES:
        if d != "ー":
            t = t.replace(d, "-")
    return t


# 末尾にある管理番号（例: A-12318, K-25667-1, F-220-1-1）
_CATALOG_TAIL = re.compile(r"([A-Z]{1,3}-\d+(?:-\d+)*)\s*$")


# 「ー」（長音）は語中で使われるので、番号の区切りとしては「－―‐−–」のみ許す
_MULTI_TAIL = re.compile(
    r"([A-Z]{1,3})[-－‐−–‒―]((?:\d+)(?:[-－‐−–‒―]\d+)*)((?:\s*[・･、,]\s*\d+(?:[-－‐−–‒―]\d+)*)*)\s*$"
)


def split_owner_catalog(cell: str) -> tuple[str | None, str | None, list[str]]:
    """「所蔵者・寄贈者・列品番号」セットを (holder, raw_catalog_id, catalog_ids) に分ける。

    例: 「ウィーン万国博覧会事務局引継 K-25667-1」
      -> holder="ウィーン万国博覧会事務局引継", raw="K-25667-1", ids=["K-25667-1"]
    複数番号（例: 「F-17313･17314」）は1番号ずつに分解する（接頭辞は共通とみなす）。
    番号が無い場合（個人蔵など）は ids が空リスト。
    """
    text = _squash(cell)
    if not text:
        return None, None, []
    # 全角英数字だけ半角にする（長音「ー」は変換しない）
    nfkc = unicodedata.normalize("NFKC", text)
    m = _MULTI_TAIL.search(nfkc)
    if not m:
        return _squash(nfkc), None, []
    prefix = m.group(1)
    holder = _squash(nfkc[: m.start(1)]) or None
    raw_token = normalize_catalog(nfkc[m.start(1):m.end()])
    ids = [f"{prefix}-{normalize_catalog(m.group(2))}"]
    for part in re.split(r"[・･、,]", m.group(3) or ""):
        part = part.strip()
        if part:
            ids.append(f"{prefix}-{normalize_catalog(part)}")
    return holder, raw_token, ids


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
        return found[0], found[0]
    return None, None


# 備考内の日付。年は省略可能（省略時は基準日に最も近い年を採用する）。
_D = r"(?:(\d{4})年)?\s*(\d{1,2})(?:月|/)\s*(\d{1,2})日?"
_RANGE_RE = re.compile(_D + r"\s*[～〜~]\s*" + _D)
_START_ONLY_RE = re.compile(_D + r"\s*[～〜~]")
_END_ONLY_RE = re.compile(r"[～〜~]\s*" + _D)


def _resolve(year: str | None, month: str, day: str, ref: dt.date) -> dt.date | None:
    m, d = int(month), int(day)
    try:
        if year:
            return dt.date(int(year), m, d)
        # 年省略: 基準日の前後1年のうち最も近い日付を採用（年またぎの補正も兼ねる）
        candidates = [dt.date(ref.year + k, m, d) for k in (-1, 0, 1)]
        return min(candidates, key=lambda c: abs((c - ref).days))
    except ValueError:
        return None


def apply_note_dates(
    raw_note: str | None,
    default_start: dt.date | None,
    default_end: dt.date | None,
) -> dict:
    """備考欄の日付で個別会期を上書きする。

    - 「A～B」: 開始・終了の両方を上書き
    - 「A～」: 開始のみ上書き（終了は既定値のまま）
    - 「～B」: 終了のみ上書き（開始は既定値のまま）
    上書きした場合は date_overridden_by_note=True。
    """
    start, end = default_start, default_end
    overridden = False
    note = normalize_text(raw_note or "")
    ref_start = default_start or dt.date.today()
    ref_end = default_end or ref_start

    m = _RANGE_RE.search(note)
    if m:
        s = _resolve(m.group(1), m.group(2), m.group(3), ref_start)
        e = _resolve(m.group(4), m.group(5), m.group(6), ref_end)
        if s and e:
            start, end, overridden = s, e, True
    else:
        m = _START_ONLY_RE.search(note)
        if m:
            s = _resolve(m.group(1), m.group(2), m.group(3), ref_start)
            if s:
                start, overridden = s, True
        m = _END_ONLY_RE.search(note)
        if m:
            e = _resolve(m.group(1), m.group(2), m.group(3), ref_end)
            if e:
                end, overridden = e, True

    return {
        "start_date": start.isoformat() if start else None,
        "end_date": end.isoformat() if end else None,
        "date_overridden_by_note": overridden,
    }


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
        headers = [c["text"] for c in header_cells]
        for row in rows[1:]:
            if len(row) != len(headers):
                continue
            base: dict = {}
            holder, raw_cat, cat_ids = None, None, []
            for head, cell in zip(headers, row):
                if head == OWNER_HEADER:
                    holder, raw_cat, cat_ids = split_owner_catalog(cell["text"])
                elif head == "指定":
                    base["designation"] = normalize_designation(cell["text"])
                elif head in HEADER_KEYS:
                    base[HEADER_KEYS[head]] = cell["text"] or None
                # 先頭列（おすすめ）と未知の列は出力しない
            if not any(base.values()) and not holder:
                continue
            base["holder"] = holder
            base["raw_catalog_id"] = raw_cat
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
    works = parse_items(page)
    for w in works:
        w.update(apply_note_dates(w.get("raw_note"), default_start, default_end))
        # 備考欄は再パース検証用に無加工で残す（raw_note）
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
