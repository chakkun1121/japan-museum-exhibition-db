#!/usr/bin/env python3
"""三重県立美術館の企画展の出品リスト（作品リスト PDF）から、明治以前の作品を data/mie/exhibitions/ に保存する。

使い方:
  python3 scripts/mie/scrape_mie.py              # 通常（data/mie/exhibitions/ に書き出す）
  python3 scripts/mie/scrape_mie.py --out-dir DIR --pid 000311671   # 検証用（一時ディレクトリへ・1件だけ）

- 年間スケジュール（54798037874.htm）と企画展一覧（54800037876.htm）から「詳細ページ」の URL を集める。
- 詳細ページの会期・会場・タイトルと「作品リスト」PDF のリンクを読む。
- PDF は pdftotext -bbox で単語の位置（座標）を読み、見出し行（作者名・作品名・制作年 …）の横位置を
  列の境界にする。番号の単語を行の目印にし、番号のない行（作品名・作者名の折り返しや ［画］［賛］ の行）は
  縦方向で最も近い行に入れる。文字列の順に頼らないので、表の列が崩れても座標で振り分けられる。
- 制作年が 1868 年より前と確認できる作品だけを収録する。明治以降・年代不詳・19世紀後半など前後半の
  区別ができないものは収録せず、件数と該当行を標準エラーに出す。
- 番号の欠け・重複、作品名の空欄、制作年欄に寸法や会期が混ざるなどの怪しい目録は書き出さず警告する。
- 手作業で収録済みの同じ会期のファイル（自動取得のファイル名以外）は書き換えない。
- 会期終了済みで取得済みのものは再取得しない。
- 403 / 429 / 5xx / TLS エラーが1回でも出たら、そこで止めて終了する（回避しない）。

依存: 標準ライブラリと pdftotext（poppler-utils）。
"""

from __future__ import annotations

import argparse
import datetime as dt
import html as H
import json
import re
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import common_http  # noqa: E402
from copies import is_copy  # noqa: E402

BASE = "https://www.bunka.pref.mie.lg.jp"
LISTING_URLS = [
    f"{BASE}/art-museum/54798037874.htm",  # 年間スケジュール（2026年度の企画展・新収蔵品展の詳細ページへのリンク）
    f"{BASE}/art-museum/54800037876.htm",  # 企画展
]
OUT_DIR = ROOT / "data" / "mie" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
VENUE = "三重県立美術館"
HOLDER_UNKNOWN = "所蔵者不明"
AUTO_RE = re.compile(r"^\d{8}_\d{8}_\d+\.json$")  # このスクリプトが作るファイル名（会期_詳細ページID）
DETAIL_PATH_RE = re.compile(r"^/art-museum/(\d+)\.htm$")
DATE_RE = re.compile(
    r"(\d{4})年(\d{1,2})月(\d{1,2})日?[^\d]{0,12}?(?:[－―ー–〜~～\-]|から)\s*(?:(\d{4})年)?(?:(\d{1,2})月)?(\d{1,2})日?"
)
YEAR4_RE = re.compile(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(?!\d)")
CENTURY_RE = re.compile(r"(\d{1,2})世紀(前半|後半|末|初|中|頃)?")
MODERN_RE = re.compile(r"明治|大正|昭和|平成|令和|近代|現代|戦後")
# 1868 年より前の元号（慶応は 1868 年にまたがるため含めない）
# 元号は、年・期・数字などが続くときだけ元号とみなす（「文化財団」の「文化」などを除くため）
ERA_NEXT = r"(?=[0-9元年期頃前後末初中間時代～〜~－―ー\-（(・\s]|$)"
PRE_ERA_RE = re.compile(
    "(?:慶長|元和|寛永|正保|慶安|承応|明暦|万治|寛文|延宝|天和|貞享|元禄|宝永|正徳|享保|元文|寛保|延享|寛延|"
    "宝暦|明和|安永|天明|寛政|享和|文化|文政|天保|弘化|嘉永|安政|万延|文久|元治|"
    "天正|文禄|永禄|元亀|江戸|室町|鎌倉|桃山|安土|平安|奈良|飛鳥)" + ERA_NEXT
)
EDO_RE = re.compile(
    "(?:慶長|元和|寛永|寛文|延宝|元禄|宝永|享保|宝暦|明和|安永|天明|寛政|享和|文化|文政|天保|弘化|嘉永|安政|万延|文久|元治|江戸)"
    + ERA_NEXT
)
LATIN_RE = re.compile(r"[A-Za-z]{2,}")
ENGLISH_HEADER_RE = re.compile(r"^(Artist|Title|Year|Production|Material|Collection|Dimension|Size)", re.I)
SECTION_RE = re.compile(r"^(プロローグ|第[0-9一二三四五六七八九十]+章|関連展示|会期|出品リスト|※|＊|\*|©)")
NOTE_LINE_RE = re.compile(r"^(※|＊|\*|©)")
FIELD_OF = {
    "no.": "no", "no": "no", "No.": "no", "№": "no", "NO.": "no",
    "作者名": "artist", "作家名": "artist", "絵師": "artist", "作者": "artist",
    "作品名": "title", "題名": "title",
    "制作年": "date", "制作年ほか": "date",
    "材質": "tech", "技法": "tech", "材質技法": "tech", "素材・技法": "tech", "材質・技法": "tech",
    "所蔵者": "holder", "寸法": "size", "員数": "count",
}
WORD_RE = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>')
PAGE_OFFSET = 100000.0  # 複数ページの座標を区別するための間隔
ROW_REACH = 22.0  # 番号の行の中心からこの距離（pt）より離れた単語は、どの作品にも入れない


class Stop(Exception):
    """403 / 429 / 5xx / TLS エラー。サイトへのアクセスをやめて終了する。"""


def get(url: str, *, referer: str | None = None) -> common_http.Response:
    try:
        res = common_http.get(url, referer=referer)
    except urllib.error.URLError as e:
        if isinstance(e.reason, ssl.SSLError):
            raise Stop(f"TLS エラー: {url}: {e.reason}") from e
        raise
    except ssl.SSLError as e:
        raise Stop(f"TLS エラー: {url}: {e}") from e
    if res.status_code in (403, 429) or res.status_code >= 500:
        raise Stop(f"HTTP {res.status_code}: {url}")
    if res.status_code >= 400:
        raise RuntimeError(f"HTTP {res.status_code}: {url}")
    return res


def clean(s: str | None) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def strip_tags(s: str) -> str:
    return clean(H.unescape(re.sub(r"<[^>]+>", " ", s)))


def text_lines(page: str) -> list[str]:
    body = re.sub(r"(?s)<(script|style).*?</\1>", "", page)
    txt = H.unescape(re.sub(r"<[^>]+>", "\n", body))
    return [clean(line) for line in txt.split("\n") if clean(line)]


# ---------- 一覧・詳細ページ ----------

def discover() -> dict[str, str]:
    """詳細ページの URL -> ページID を返す（一覧に「詳細」と書かれたリンクだけを使う）。"""
    found: dict[str, str] = {}
    for listing in LISTING_URLS:
        page = get(listing).text
        for m in re.finditer(r'<a [^>]*href="([^"]+)"[^>]*>(.*?)</a>', page, flags=re.S):
            if "詳細" not in strip_tags(m.group(2)):
                continue
            url = urllib.parse.urljoin(listing, H.unescape(m.group(1)))
            pm = DETAIL_PATH_RE.match(urllib.parse.urlsplit(url).path)
            if pm:
                found.setdefault(url, pm.group(1))
    return found


def detail_info(page: str) -> dict:
    m = re.search(r"<title>(.*?)</title>", page, flags=re.S)
    title = clean(H.unescape(m.group(1))) if m else ""
    title = re.sub(r"^三重県立美術館\s*", "", title)
    title = re.sub(r"\s*\d{4}年度展示\s*$", "", title)
    lines = text_lines(page)
    flat = " ".join(lines)
    i = flat.find("会期")
    dm = DATE_RE.search(flat, i if i >= 0 else 0)
    start = end = None
    if dm:
        y1, m1, d1 = int(dm.group(1)), int(dm.group(2)), int(dm.group(3))
        m2 = int(dm.group(5)) if dm.group(5) else m1
        d2 = int(dm.group(6))
        y2 = int(dm.group(4)) if dm.group(4) else y1 + ((m2, d2) < (m1, d1))
        start, end = dt.date(y1, m1, d1).isoformat(), dt.date(y2, m2, d2).isoformat()
    room = None  # 「会場」の見出しの次の行に、展示室（例: 1階企画展示室）が書かれている
    for i, line in enumerate(lines):
        if line in ("会場", "会場：", "会場:") and i + 1 < len(lines):
            room = re.sub(r"^[：:]\s*", "", lines[i + 1]) or None
            break
    pdfs: list[str] = []
    for href, text in re.findall(r'<a [^>]*href="([^"]+\.pdf)"[^>]*>(.*?)</a>', page, flags=re.S | re.I):
        if re.search(r"作品リスト|出品リスト", strip_tags(text)):
            pdfs.append(urllib.parse.urljoin(BASE + "/art-museum/", H.unescape(href)))
    return {
        "title": title,
        "start": start,
        "end": end,
        "room": room,
        "is_special": not re.search(r"新収蔵品展|常設", title),
        "pdfs": list(dict.fromkeys(pdfs)),
    }


# ---------- 出品リスト PDF（pdftotext -bbox の座標） ----------

Word = tuple[float, float, float, float, str]  # xMin, yMin, xMax, yMax, text


def pdf_pages(pdf: bytes) -> list[list[Word]]:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        out = subprocess.run(["pdftotext", "-bbox", str(path), "-"], check=True,
                             capture_output=True, text=True).stdout
    pages = []
    for pg in out.split("<page ")[1:]:
        words = [(float(a), float(b), float(c), float(d), H.unescape(t).strip())
                 for a, b, c, d, t in WORD_RE.findall(pg)]
        pages.append([w for w in words if w[4]])
    return pages


def group_lines(words: list[Word]) -> list[list[Word]]:
    """同じ行（縦方向の中心がほぼ同じ）の単語を、左から順に並べた行のリストにする。"""
    lines: list[list[Word]] = []
    cur: list[Word] = []
    cy: float | None = None
    for w in sorted(words, key=lambda w: ((w[1] + w[3]) / 2, w[0])):
        yc = (w[1] + w[3]) / 2
        if cy is None or abs(yc - cy) > 3.5:
            if cur:
                lines.append(sorted(cur, key=lambda w: w[0]))
            cur, cy = [w], yc
        else:
            cur.append(w)
    if cur:
        lines.append(sorted(cur, key=lambda w: w[0]))
    return lines


def header_fields(line: list[Word]) -> list[tuple[str, float]] | None:
    """見出し行なら (項目名, 左端の x) の列を返す。作品名と作者系（作者名・作家名・絵師）が揃う行だけ見出しとみなす。"""
    fields = [(FIELD_OF[w[4]], w[0]) for w in line if w[4] in FIELD_OF]
    names = {f for f, _ in fields}
    if "title" in names and "artist" in names:
        return fields
    return None


def column_of(w: Word, cols: list[tuple[str, float]], artist_x: float) -> str:
    """単語の列。番号は見出し（artist の左）にある 1〜3 桁の数字。それ以外は左端が最も近い見出しの列に入れる。"""
    if re.fullmatch(r"\d{1,3}", w[4]) and w[2] <= artist_x + 4:
        return "no"
    cand = [f for f, x in cols if x <= w[0] + 8]
    return cand[-1] if cand else "pre"


def join_pieces(parts: list[tuple]) -> str:
    """同じ項目の断片を、縦（行）の順に、横に大きく離れていれば空白を入れてつなぐ。"""
    out = ""
    prev_x1 = None
    for _, x0, x1, t in sorted(parts):
        if out:
            gap = x0 - prev_x1 if prev_x1 is not None else 0
            if gap > 3 or (out[-1:].isascii() and t[:1].isascii()):
                out += " "
        out += t
        prev_x1 = x1
    return out.strip()


def split_groups(parts: list[tuple]) -> list[str]:
    """項目の断片を、作品ごとのまとまりに分ける。折り返しは、前の断片の括弧が閉じていないときだけつなぐ。"""
    groups: list[list[tuple]] = []
    for part in sorted(parts):
        if groups:
            prev_text = groups[-1][-1][3]
            if prev_text.count("（") > prev_text.count("）") or prev_text.count("(") > prev_text.count(")"):
                groups[-1].append(part)
                continue
        groups.append([part])
    return [join_pieces(g) for g in groups]


def parse_list_pdf(pdf: bytes) -> dict:
    """出品リスト PDF を読む。戻り値: rows（作品ごとの辞書）、header_text（所蔵者などの見出し文）、problems、orphans。"""
    cols: list[tuple[str, float]] | None = None
    header_text: list[str] = []
    gallery: str | None = None
    rows: list[dict] = []  # 番号の行（anchor）
    pieces: list[tuple] = []  # (yc, 項目, 文字列, 会場, xMin, xMax)
    anchors: list[tuple[float, int, str | None]] = []  # (yc, 番号, 会場)
    problems: list[str] = []
    for page_no, words in enumerate(pdf_pages(pdf)):
        for line in group_lines(words):
            text = "".join(w[4] for w in line)
            fields = header_fields(line)
            if fields:
                cols = sorted(set(fields), key=lambda kv: kv[1])
                artist_x = next(x for f, x in cols if f == "artist")
                continue
            if re.match(r"^会場[：:]", text):  # 会場（展示室）の行は、見出しの前にも後にもある
                gallery = re.sub(r"^会場[：:]\s*", "", join_pieces([(0, w[0], w[2], w[4]) for w in line])) or None
                continue
            if cols is None:
                header_text.append(text)
                continue
            if re.match(r"^関連展示", text):
                continue
            if SECTION_RE.match(text) or NOTE_LINE_RE.match(text) or re.match(r"^会期[：:]", text):
                continue
            artist_x = next(x for f, x in cols if f == "artist")
            for w in line:
                col = column_of(w, cols, artist_x)
                yc = (w[1] + w[3]) / 2
                yc += page_no * PAGE_OFFSET  # ページごとに座標が 0 から始まるので、ページ番号で連続させる
                if ENGLISH_HEADER_RE.match(w[4]) and not any("二か国語" in x for x in problems):
                    # 英語の見出しがある表（二か国語）は、列が混ざるので読まない
                    problems.append(f"英語の見出しがある表（二か国語の表）: {w[4]}")
                if col == "no":
                    anchors.append((yc, int(w[4]), gallery))
                elif col != "pre":
                    pieces.append((yc, col, w[4], gallery, w[0], w[2]))
    # 番号の並びが 1 から連続しているか（関連展示などでは 1 から数え直す）
    expected = 1
    for _, no, _ in anchors:
        if no == expected:
            expected += 1
        elif no == 1:
            expected = 2
        else:
            problems.append(f"番号の欠け・重複: No.{no}（期待 {expected}）")
            expected = no + 1
    orphans: list[str] = []
    cells: dict[int, dict[str, list[tuple[float, str]]]] = {i: {} for i in range(len(anchors))}
    for yc, col, text, _room, x0, x1 in pieces:
        if "賛" in text:  # 賛（書き込み）の文字列は作品情報ではない
            continue
        best = min(range(len(anchors)), key=lambda i: abs(anchors[i][0] - yc), default=None) if anchors else None
        if best is None or abs(anchors[best][0] - yc) > ROW_REACH:
            orphans.append(f"{col}:{text}")
            continue
        cells[best].setdefault(col, []).append((yc, x0, x1, text))
    for i, (yc, no, room) in enumerate(anchors):
        c = cells[i]

        def join(col: str) -> str:
            return join_pieces(c.get(col, []))

        # 制作年は、作品の行の最初の断片（同じ行か、すぐ下の折り返し）だけを使う。
        # 2 行目の別の年（賛の年など）は混ぜない。
        date_parts = sorted(c.get("date", []))
        kept: list[tuple] = []
        for part in date_parts:
            if kept and part[0] - kept[-1][0] > 9.5:
                break
            kept.append(part)

        rows.append({
            "no": no,
            "artist_pieces": split_groups(c.get("artist", [])),
            "title": join("title"),
            "date": join_pieces(kept),
            "holder_cell": join("holder"),
            "gallery": room,
        })
    head = " ".join(header_text)
    hm = re.search(r"([^\s　]+?)所蔵(?!者)", head)
    return {
        "rows": rows,
        "holder": hm.group(1) if hm else None,
        "problems": problems,
        "orphans": orphans,
        "has_header": cols is not None,
    }


def strip_marks(s: str) -> str:
    return clean(re.sub(r"[［\[]\s*(画|賛)\s*[］\]]", "", s))


def classify(date_text: str) -> str:
    """制作年の表記から 'pre'（1868 年より前と確認できる）/ 'post'（明治以降）/ 'unknown' を返す。"""
    t = re.sub(r"\s+", "", date_text or "")
    if not t:
        return "unknown"
    if MODERN_RE.search(t):
        return "post"
    years = [int(y) for y in YEAR4_RE.findall(t)]
    if years:
        return "post" if max(years) >= 1868 else "pre"
    cents = CENTURY_RE.findall(t)
    if cents:
        nums = [(int(c), mod) for c, mod in cents]
        if any(n >= 20 for n, _ in nums):
            return "post"
        if all(n <= 18 for n, _ in nums):
            return "pre"
        if all(n == 19 and mod == "前半" for n, mod in nums):
            return "pre"
        return "unknown"  # 19世紀後半・前後半の区別がないものは 1868 年の前後にまたがるため判断しない
    if "慶応" in t:
        return "unknown"
    if PRE_ERA_RE.search(t):
        return "pre"
    return "unknown"


def era_text(date_text: str) -> str:
    years = [int(y) for y in YEAR4_RE.findall(date_text)]
    if date_text.startswith("江戸"):
        return date_text
    if EDO_RE.search(date_text) or (years and 1603 <= min(years) <= 1867):
        return f"江戸時代・{date_text}"
    return date_text


def build_items(rows: list[dict], holder_default: str | None, start: str, end: str,
                room_default: str | None) -> tuple[list[dict], list[str], list[str]]:
    """作品の行を収録用の項目にする。戻り値: (項目, 除外の説明, 怪しい行の説明)。"""
    items: list[dict] = []
    excluded: list[str] = []
    suspicious: list[str] = []
    for r in rows:
        no = r["no"]
        title = r["title"]
        date_raw = re.sub(r"^原本[：:]", "", strip_marks(r["date"]))
        label = f"No.{no} {title} / {date_raw}"
        if not title:
            suspicious.append(f"作品名が空: No.{no}")
            continue
        if re.search(r"cm|㎝|×|会期|会場|展示期間", date_raw):
            suspicious.append(f"制作年欄に寸法・会期の表記: No.{no} {date_raw}")
            continue
        if LATIN_RE.search(date_raw):
            suspicious.append(f"制作年欄に英字（列が混ざっている）: No.{no} {date_raw}")
            continue
        kind = classify(date_raw)
        if kind != "pre" and not is_copy(title):
            reason = "明治以降" if kind == "post" else "年代不明・判断不能"
            excluded.append(f"{reason}（未収録）: {label}")
            continue
        artist_list = [a for a in r["artist_pieces"] if "画" in a] or r["artist_pieces"]
        artist = strip_marks(artist_list[0]) if artist_list else ""
        artist = artist or None
        holder = strip_marks(r["holder_cell"]) or holder_default or HOLDER_UNKNOWN
        gallery = r["gallery"] or room_default
        if gallery == VENUE:
            gallery = None
        items.append({
            "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None, "volume_index": None,
            "entity_key": f"ext:{holder}:{title}:{artist or '作者不詳'}:0",
            "designation": None, "title": title, "volume_or_part": None, "artist": artist,
            "era": era_text(date_raw), "holder": holder, "gallery": gallery,
            "start_date": start, "end_date": end, "date_overridden_by_note": False, "scene_note": None,
            "raw_note": f"出品リスト No.{no}。制作年: {date_raw}。" + (
                f"所蔵者: {holder}。" if holder != HOLDER_UNKNOWN else ""),
        })
    return items, excluded, suspicious


def disambiguate_keys(items: list[dict]) -> None:
    """同じ会期の中で entity_key が重なる作品（同じ所蔵者・作品名・作者）は、統合されないよう作品名に (1)(2) を添えて区別する。"""
    counts: dict[str, int] = {}
    for it in items:
        counts[it["entity_key"]] = counts.get(it["entity_key"], 0) + 1
    order: dict[str, int] = {}
    for it in items:
        key = it["entity_key"]
        if counts[key] > 1:
            order[key] = order.get(key, 0) + 1
            holder, title, rest = key[4:].split(":", 2)
            it["entity_key"] = f"ext:{holder}:{title}({order[key]}):{rest}"


def manual_exists(start: str, end: str, source_url: str, pdfs: list[str]) -> Path | None:
    """手作業で収録済みの同じ会期のファイル（自動取得のファイル名以外）を探す。"""
    for p in OUT_DIR.glob("*.json"):
        if AUTO_RE.match(p.name):
            continue
        try:
            old = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if old.get("default_start_date") == start and old.get("default_end_date") == end:
            if old.get("source_url") == source_url or old.get("list_source_url") in pdfs:
                return p
    return None


def scrape_detail(url: str, pid: str, today: dt.date, out_dir: Path) -> int:
    existing = sorted(out_dir.glob(f"*_{pid}.json"))
    if existing:
        old = json.loads(existing[0].read_text(encoding="utf-8"))
        if dt.date.fromisoformat(old["default_end_date"]) < today:
            print(f"{pid}: 会期終了済み・取得済み（スキップ）")
            return 0
    page = get(url, referer=f"{BASE}/art-museum/54800037876.htm").text
    info = detail_info(page)
    title = info["title"]
    if not info["pdfs"]:
        print(f"{pid} {title}: 作品リストなし")
        return 0
    if not info["start"]:
        raise RuntimeError(f"会期が読めません: {pid} {title}")
    if manual_exists(info["start"], info["end"], url, info["pdfs"]):
        print(f"{pid} {title}: 手作業で収録済み（スキップ）")
        return 0

    items: list[dict] = []
    suspicious_all: list[str] = []
    for pdf in info["pdfs"]:
        res = get(pdf, referer=url)
        parsed = parse_list_pdf(res.content)
        if not parsed["rows"]:
            print(f"{pid}: 出品リストとして読めない PDF: {pdf}", file=sys.stderr)
            suspicious_all.append(f"表が読めない: {pdf}")
            continue
        if parsed["problems"]:
            suspicious_all.extend(parsed["problems"])
        for o in parsed["orphans"]:
            print(f"要確認（どの作品にも入らなかった文字）: {pid}: {o}", file=sys.stderr)
        built, excluded, sus = build_items(parsed["rows"], parsed["holder"], info["start"], info["end"],
                                           info["room"] if info["room"] != VENUE else None)
        suspicious_all.extend(sus)
        for e in excluded:
            print(f"{e}  [{pid}]", file=sys.stderr)
        print(f"{pid} {title}: 出品 {len(parsed['rows'])} 件 → 明治以前 {len(built)} 件（{pdf.rsplit('/', 1)[1]}）")
        items.extend(built)
    if suspicious_all:
        for s in suspicious_all:
            print(f"要確認（書き出さない）: {pid}: {s}", file=sys.stderr)
        return 0
    if not items:
        return 0
    disambiguate_keys(items)
    record = {
        "schema_version": "1.0.0", "institution_code": "mie", "venue": VENUE,
        "exhibition_title": title, "is_special": info["is_special"],
        "default_start_date": info["start"], "default_end_date": info["end"], "source_url": url,
        "archived_from_wayback": False,
        "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"), "items": items,
    }
    out = out_dir / f"{info['start'].replace('-', '')}_{info['end'].replace('-', '')}_{pid}.json"
    if out.exists():
        old = json.loads(out.read_text(encoding="utf-8"))
        key = lambda r: [(i["entity_key"], i["title"], i["artist"], i["era"], i["raw_note"]) for i in r["items"]]
        if key(old) == key(record):
            print(f"{out.name}: 変更なし")
            return len(items)
    out_dir.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out} ({len(items)} items)")
    return len(items)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", type=Path, default=OUT_DIR, help="書き出し先（既定: data/mie/exhibitions）")
    ap.add_argument("--pid", action="append", help="この詳細ページ ID だけを処理する（検証用。複数指定可）")
    args = ap.parse_args(argv)
    today = dt.datetime.now(JST).date()
    details = discover()
    if not details:
        raise RuntimeError("詳細ページを1件も見つけられません")
    total = 0
    for url, pid in sorted(details.items(), key=lambda kv: kv[1]):
        if args.pid and pid not in args.pid:
            continue
        try:
            total += scrape_detail(url, pid, today, args.out_dir)
        except Stop:
            raise
        except Exception as e:  # 1 件の展覧会が読めなくても、ほかの展覧会は続ける
            print(f"要確認（この展覧会は未処理）: {url}: {e}", file=sys.stderr)
    print(f"合計 {total} 件（今回の実行で読めた明治以前の作品）")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Stop as e:
        print(f"停止: {e}", file=sys.stderr)
        raise SystemExit(1)
