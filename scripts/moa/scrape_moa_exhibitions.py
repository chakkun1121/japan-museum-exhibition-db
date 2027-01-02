#!/usr/bin/env python3
"""MOA美術館の展覧会の出品目録（PDF）を data/moa/exhibitions/ に保存する。

使い方: python3 scripts/moa/scrape_moa_exhibitions.py

開催中・開催予定の展覧会一覧から展覧会ページを読み、「出品リストはこちら」の PDF を取り込む。
PDF がまだ公開されていない展覧会は何もしない。

- 明治以降の作品は除外する。時代が読めない作品は収録せず、標準出力に警告する。
- 番号の欠け・重複、作品名の無い行など読み取りに自信が持てない目録は、その PDF を一切書き出さず
  警告する（週次処理では失敗として気づける）。
- 手作業で収録済みの展覧会（同じ source_url、または同じ会期）は触らない。
  このスクリプトが作ったファイル（list_status で判定）だけ、会期が終わるまで更新する。
- 解説文・画像は保存しない。PDF は一時ディレクトリで読み、リポジトリには置かない。

依存: 標準ライブラリと pdftotext（poppler-utils）。OCR や LLM は使わない。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import html as H
import json
import re
import subprocess
import sys
import tempfile
import unicodedata
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import common_http  # noqa: E402
from copies import is_copy  # noqa: E402

LISTING_URLS = [
    "https://www.moaart.or.jp/exhibitions/current/",   # 開催中
    "https://www.moaart.or.jp/exhibitions/upcoming/",  # 開催予定
]
OUT_DIR = ROOT / "data" / "moa" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
VENUE = "MOA美術館"
AUTO_LIST_STATUS = "出品目録（PDF）自動取得"
MARKS = {"●": "national-treasure", "◎": "important-cultural-property",
         "〇": "important-art-object", "○": "important-art-object"}
MARK_WORDS = {"国宝": "national-treasure", "重要文化財": "important-cultural-property",
              "重要美術品": "important-art-object"}
HEADER_KEYS = {"作品名": "title", "作者": "artist", "時代": "era", "所蔵": "holder", "演目": "program"}
COL_TOLERANCE = 12.0   # 語の左端が列見出しの左端からこの範囲内なら同じ列とみなす（pt）
DITTO = {"〃", "同上", "々"}
CELL_GAP = 2.0         # 同じ行で語どうしがこの間隔より空いていれば空白で区切る（pt）
LINE_TOLERANCE = 3.5
ROOM = re.compile(r"【([^】]+)】")
PAT = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>')

MODERN = re.compile(r"(明治|大正|昭和|平成|令和|近代|現代)")
PRE_NAME = re.compile(r"(江戸|室町|鎌倉|桃山|安土|平安|奈良|飛鳥|縄文|弥生|古墳|南北朝|"
                      r"慶長|元和|寛永|正保|慶安|承応|明暦|万治|寛文|延宝|天和|貞享|元禄|宝永|正徳|"
                      r"享保|元文|寛保|延享|寛延|宝暦|明和|安永|天明|寛政|享和|文化|文政|天保|弘化|"
                      r"嘉永|安政|万延|文久|元治|慶応|慶應|応永|嘉暦|至正|宋|元時代|明時代|清時代|唐|"
                      r"隋|五代|遼|金時代|高麗|朝鮮)")
YEAR4 = re.compile(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(?!\d)")
CENTURY = re.compile(r"(\d{1,2})世紀")
DATE_RANGE = re.compile(r"(\d{4})\.(\d{1,2})\.(\d{1,2})\([^)]*\)\s*-\s*(\d{4})\.(\d{1,2})\.(\d{1,2})")


class Rejected(RuntimeError):
    """PDF の読み取りに自信が持てない。何も書き出さない。"""


def classify(era: str) -> str:
    """'pre'（明治以前と確認できた）/ 'post'（明治以降）/ 'unknown'（確認できない）。"""
    t = re.sub(r"\s+", "", era or "")
    if not t:
        return "unknown"
    years = [int(y) for y in YEAR4.findall(t)]
    if MODERN.search(t) or any(y >= 1868 for y in years):
        return "post"
    if PRE_NAME.search(t):
        return "pre"
    centuries = [int(c) for c in CENTURY.findall(t)]
    if centuries:
        # 「19世紀」だけでは明治の作品の可能性があるので、18世紀以前だけを明治以前とみなす
        return "pre" if max(centuries) <= 18 else "unknown"
    # 時代名も世紀も無く、「1840～42」のように年だけが書かれた欄は、折り返しの途中の可能性があるので確認しない
    if re.search(r"\d+年", t) and years:
        return "pre"
    return "unknown"


def clean(s: str | None) -> str | None:
    s = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", s or "")).strip()
    return s or None


def fetch_text(url: str) -> str:
    res = common_http.get(url)
    res.raise_for_status()
    return res.text


# ---------- 展覧会ページ ----------

def listing_event_urls() -> list[str]:
    urls: list[str] = []
    for listing in LISTING_URLS:
        page = fetch_text(listing)
        for u in re.findall(r'href="(https://www\.moaart\.or\.jp/event/[^"#?]+?/?)"', page):
            if not u.endswith("/"):
                u += "/"
            if u not in urls:
                urls.append(u)
    return urls


def event_info(url: str, page: str) -> tuple[str, str, str, list[str]]:
    """(展覧会名, 開始日, 終了日, 出品リストの PDF の URL 一覧) を返す。"""
    m = re.search(r"<h1[^>]*>(.*?)</h1>", page, re.S)
    if not m:
        raise RuntimeError(f"展覧会名（h1）が読めません: {url}")
    title = clean(unicodedata.normalize("NFKC", H.unescape(re.sub(r"<[^>]+>", " ", m.group(1)))))
    d = DATE_RANGE.search(page)
    if not d:
        raise RuntimeError(f"会期が読めません: {url}")
    y1, m1, d1, y2, m2, d2 = (int(x) for x in d.groups())
    start = dt.date(y1, m1, d1).isoformat()
    end = dt.date(y2, m2, d2).isoformat()
    pdfs = []
    for href, label in re.findall(r'<a [^>]*href="([^"]+\.pdf)"[^>]*>(.*?)</a>', page, re.S):
        if "出品" in re.sub(r"<[^>]+>", "", label):
            href = H.unescape(href)
            if href not in pdfs:
                pdfs.append(href)
    return title, start, end, pdfs


# ---------- PDF の読み取り ----------

Word = tuple[float, float, float, str]  # (x0, y0, x1, text)


def words_of(pdf: bytes) -> list[list[Word]]:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        out = subprocess.run(["pdftotext", "-bbox", str(path), "-"], check=True,
                             capture_output=True, text=True).stdout
    pages = []
    for pg in out.split("<page ")[1:]:
        ws = []
        for a, b, c, _, t in PAT.findall(pg):
            t = H.unescape(t).strip()
            if t:
                ws.append((float(a), float(b), float(c), t))
        pages.append(ws)
    return pages


def group_lines(words: list[Word]) -> list[list[Word]]:
    lines: list[list[Word]] = []
    for w in sorted(words, key=lambda w: (w[1], w[0])):
        if lines and abs(lines[-1][0][1] - w[1]) <= LINE_TOLERANCE:
            lines[-1].append(w)
        else:
            lines.append([w])
    return [sorted(ln, key=lambda w: w[0]) for ln in lines]


def header_cols(line: list[Word]) -> dict[str, float] | None:
    """列見出しの行なら、列名 → 左端の x 座標。『【5〜6室】作品名』のように連結した語は位置を按分する。"""
    found: dict[str, float] = {}
    for x0, _, x1, t in line:
        for kw, key in HEADER_KEYS.items():
            idx = t.find(kw)
            if idx >= 0 and key not in found:
                found[key] = x0 + (x1 - x0) * idx / len(t)
    # 見出しとして読むには、作品名と作者・時代のどちらかを含む2語以上が必要（作品名の中の偶然の一致を避ける）
    return found if len(found) >= 2 and ("title" in found) else None


def zone_of(x0: float, cols: dict[str, float]) -> str:
    cand = [k for k, x in cols.items() if x <= x0 + COL_TOLERANCE]
    if not cand:
        return "pre"
    return max(cand, key=lambda k: cols[k])


class Cell:
    """1 つの欄の文字列。同じ行の語どうしは間隔で空白を入れ、行をまたぐときは続けて連結する。"""

    def __init__(self) -> None:
        self.text = ""
        self.last: tuple[float, float] | None = None  # (y0, x1)

    def add(self, w: Word) -> None:
        sep = ""
        # 同じ行の直前の語とつながるときだけ、間隔で空白を判断する。行をまたぐ折り返しは続けて連結する。
        if self.last is not None and abs(self.last[0] - w[1]) <= LINE_TOLERANCE:
            if w[0] - self.last[1] > CELL_GAP:
                sep = " "
        self.text += sep + w[3]
        self.last = (w[1], w[2])


class Entry:
    def __init__(self, num: int | None, room: str | None, excluded: str | None) -> None:
        self.num = num
        self.room = room
        self.excluded = excluded  # 時代欄のない表など、最初から対象外の理由
        self.ambiguous = False    # 時代欄の折り返しを行のどちらに属するか判断できない
        self.mark: str | None = None
        self.cells = {k: Cell() for k in ("title", "artist", "era", "holder")}


def parse_list(pdf: bytes) -> dict:
    """目録を読む。返り値は {'items': [...], 'warnings': [...], 'stats': {...}}。読めなければ Rejected。"""
    entries: list[Entry] = []
    cols: dict[str, float] | None = None
    room: str | None = None
    block_excluded: str | None = "見出し前"
    entry: Entry | None = None
    pending = False  # 作品行より上にある、どの作品か決められない文字（折り返しの上半分など）
    warnings: list[str] = []
    for words in words_of(pdf):
        for line in group_lines(words):
            text = "".join(w[3] for w in line)
            m = ROOM.search(text)
            if m:
                room = m.group(1)
                cols, block_excluded, entry, pending = None, "見出し前", None, False
            hc = header_cols(line)
            if hc is not None:
                if "era" in hc and "program" not in hc:
                    cols, block_excluded = hc, None
                else:
                    cols, block_excluded = None, "時代欄のない表（対象外）"
                entry, pending = None, False
                continue
            first = line[0]
            if first[3].isdigit() and first[0] < (cols["title"] - COL_TOLERANCE if cols else 80):
                entry = Entry(int(first[3]), room, block_excluded)
                entry.ambiguous = pending
                pending = False
                entries.append(entry)
                rest = line[1:]
            else:
                # 注記行は読まない。作品行の前の行は、どの作品の続きか確定できないので印を付ける。
                if text.startswith(("・", "※", "注")):
                    continue
                if entry is None:
                    if cols is not None:
                        pending = True
                    continue
                rest = line
            if entry.excluded is not None or cols is None:
                continue
            continuation = rest is line
            for w in rest:
                z = zone_of(w[0], cols)
                # 作品名の前に付く指定（●国宝、◎重要文化財）は作品名に含めない
                if z == "title" and not entry.cells["title"].text and (
                        w[3][0] in MARKS or w[3] in MARK_WORDS):
                    if entry.mark is None:
                        entry.mark = MARKS.get(w[3][0]) if w[3][0] in MARKS else MARK_WORDS[w[3]]
                    continue
                if z == "pre":
                    if w[3][0] in MARKS and entry.mark is None:
                        entry.mark = MARKS[w[3][0]]
                    elif w[3] in MARK_WORDS and entry.mark is None:
                        entry.mark = MARK_WORDS[w[3]]
                elif z == "era":
                    # 時代欄に既に文字がある行へ別の行の文字が入るとき、どの作品の続きか確定できない
                    if continuation and entry.cells["era"].text:
                        entry.ambiguous = True
                    entry.cells["era"].add(w)
                elif z in entry.cells:
                    entry.cells[z].add(w)

    if not entries:
        raise Rejected("作品行が1つも読めませんでした")
    nums = [e.num for e in entries]
    if nums != list(range(1, len(nums) + 1)):
        raise Rejected(f"番号が1から連続していません（先頭 {nums[:5]}…、件数 {len(nums)}）")
    items = []
    prev_artist: str | None = None
    prev_era: str | None = None
    for e in entries:
        if e.excluded:
            continue
        title = clean(e.cells["title"].text)
        if not title:
            raise Rejected(f"No.{e.num} の作品名が読めませんでした")
        # 「〃」「同上」は直前の行と同じ値を指す。作者が変わる行の「〃」は指す先が確認できない。
        artist = clean(e.cells["artist"].text)
        artist = prev_artist if artist in DITTO else artist
        era = clean(e.cells["era"].text)
        if era in DITTO:
            if prev_artist is not None and artist == prev_artist:
                era = prev_era
            else:
                era = None
                e.ambiguous = True
        prev_artist, prev_era = artist, era
        if e.ambiguous:
            warnings.append(f"要確認（未収録・指す先不明）: No.{e.num} {title} | {artist or ''} | {era or '時代なし'}")
            continue
        holder_raw = clean(e.cells["holder"].text)
        if holder_raw in (None, "〃", "同上", "―", "-"):
            holder = VENUE
        else:
            holder = holder_raw
        kind = classify(era or "")
        if kind == "post" and not is_copy(title):
            continue
        if kind == "unknown" and not is_copy(title):
            warnings.append(f"要確認（未収録）: No.{e.num} {title} | {artist or ''} | {era or '時代なし'}")
            continue
        items.append({
            "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
            "volume_index": None,
            "entity_key": f"ext:{holder}:{title}:{artist or '作者不詳'}:0",
            "designation": designation_of(e.mark),
            "title": title, "volume_or_part": None, "artist": artist, "era": era,
            "holder": holder, "gallery": e.room, "start_date": None, "end_date": None,
            "date_overridden_by_note": False, "scene_note": None, "raw_note": None,
            "list_number": str(e.num),
        })
    excluded = sum(1 for e in entries if e.excluded)
    return {"items": items, "warnings": warnings,
            "stats": {"rows": len(entries), "excluded_block": excluded}}


def designation_of(mark: str | None) -> str:
    return mark or "none"


# ---------- 書き出し ----------

def record_for(url: str, title: str, start: str, end: str, pdf_urls: list[str],
               parsed: list[dict]) -> dict:
    items = []
    for p in parsed:
        for it in p["items"]:
            it["start_date"], it["end_date"] = start, end
            items.append(it)
    warn_total = sum(len(p["warnings"]) for p in parsed)
    rows = sum(p["stats"]["rows"] for p in parsed)
    return {
        "schema_version": "1.0.0", "institution_code": "moa", "venue": VENUE,
        "exhibition_title": title, "is_special": True,
        "default_start_date": start, "default_end_date": end, "source_url": url,
        "archived_from_wayback": False,
        "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"),
        "list_source_url": pdf_urls[0], "list_status": AUTO_LIST_STATUS,
        "status_note": f"目録{rows}件のうち{len(items)}件を収録（明治以降・時代不明は除外。警告{warn_total}件）",
        "items": items,
    }


def file_name(url: str, start: str) -> str:
    slug = urllib.parse.unquote(url.rstrip("/").rsplit("/", 1)[-1])
    slug = re.sub(r"[^A-Za-z0-9]+", "_", slug).strip("_").lower()
    if not slug:
        slug = hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]
    return f"{start[:7]}_{slug}.json"


def existing_records(out_dir: Path) -> list[tuple[Path, dict]]:
    res = []
    for p in sorted(out_dir.glob("*.json")):
        res.append((p, json.loads(p.read_text(encoding="utf-8"))))
    return res


def item_key(rec: dict) -> list:
    return [(i["title"], i["artist"], i["era"], i["holder"], i["gallery"], i["designation"],
             i["list_number"]) for i in rec["items"]]


def scrape_event(url: str, out_dir: Path) -> str:
    """1 つの展覧会を処理し、結果の一言を返す。"""
    title, start, end, pdf_urls = event_info(url, fetch_text(url))
    existing = existing_records(out_dir)
    for path, rec in existing:
        same = rec.get("source_url") == url or (
            rec.get("default_start_date") == start and rec.get("default_end_date") == end)
        if not same:
            continue
        if rec.get("list_status") != AUTO_LIST_STATUS:
            return f"{title}: 収録済み（{path.name}）のため対象外"
    if not pdf_urls:
        return f"{title}: 出品リストなし"
    parsed = []
    for pdf_url in pdf_urls:
        res = common_http.get(pdf_url, referer=url)
        res.raise_for_status()
        try:
            parsed.append(parse_list(res.content))
        except Rejected as e:
            return f"{title}: 目録を読めないため書き出しません（{pdf_url}）: {e}"
    for p in parsed:
        for w in p["warnings"]:
            print(f"[{title}] {w}")
    record = record_for(url, title, start, end, pdf_urls, parsed)
    if not record["items"]:
        return f"{title}: 明治以前の作品なし"
    target = next((path for path, rec in existing if rec.get("source_url") == url), None)
    if target is None:
        target = out_dir / file_name(url, start)
    elif target.exists():
        old = json.loads(target.read_text(encoding="utf-8"))
        if old.get("default_end_date", "") < dt.date.today().isoformat():
            return f"{title}: 会期終了済みのため更新しません"
        if item_key(old) == item_key(record) and old.get("status_note") == record["status_note"]:
            return f"{target.name}: 変更なし"
    out_dir.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return f"wrote {target} ({len(record['items'])} items)"


def main() -> int:
    failed = 0
    for url in listing_event_urls():
        try:
            print(scrape_event(url, OUT_DIR))
        except common_http.Forbidden:
            raise  # 403 などで拒否されたサイトへのアクセスは続けない（AGENT.md 2.3）
        except Exception as e:  # 1 展覧会の失敗で残りを止めない
            failed += 1
            print(f"{url}: 失敗: {e}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
