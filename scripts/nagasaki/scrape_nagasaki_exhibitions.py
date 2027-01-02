#!/usr/bin/env python3
"""長崎県美術館の展覧会ページから、明治以前の作品の出品リスト（PDF）を data/nagasaki/exhibitions/ に保存する。

使い方: python3 scripts/nagasaki/scrape_nagasaki_exhibitions.py

- 展覧会一覧（開催中・今後・過去）から展覧会ページ（archives/exhibition_post/{id}）を集める。
- 展覧会ページの会期・会場と「作品リスト」PDF のリンクを読む。
- PDF は pdftotext -bbox で単語の位置を読み、「No. 作家名 作品名 制作年 素材・技法」の表から行を作る。
- 制作年が 1868 年より前と確認できる作品だけを収録する。明治以降・年代不詳・19世紀（前後半の区別が
  できない）は収録せず、件数と該当行を標準エラーに出す。
- 手作業で収録済みの展覧会（同じ会期で、自動取得のファイル以外にあるもの）は書き換えない。
- 過去（会期終了済み）で取得済みのものは再取得しない。
- 403 / 429 / 5xx / TLS エラーが1回でも出たら、そこで止めて終了する（回避しない）。

依存: 標準ライブラリと pdftotext（poppler-utils）。
"""

from __future__ import annotations

import datetime as dt
import html as H
import json
import re
import ssl
import subprocess
import sys
import string
import tempfile
import urllib.error
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import common_http  # noqa: E402
from copies import is_copy  # noqa: E402

BASE = "https://www.nagasaki-museum.jp"
LISTING_URLS = [
    f"{BASE}/exhibition/current-exhibition",
    f"{BASE}/exhibition/future-exhibition",
    f"{BASE}/exhibition/past-exhibition",
]
OUT_DIR = ROOT / "data" / "nagasaki" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
HOLDER = "長崎県美術館"
VENUE = "長崎県美術館"
AUTO_RE = re.compile(r"^\d{8}_\d{8}_post\d+\.json$")  # このスクリプトが作るファイル名


class Stop(Exception):
    """403 / 429 / 5xx / TLS エラー。サイトへのアクセスをやめて終了する。"""


def get(url: str, *, referer: str | None = None) -> common_http.Response:
    # 日本語のファイル名を含む URL は、ASCII の範囲に%エンコードしてから送る
    url = urllib.parse.quote(url, safe=string.punctuation)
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


def clean(s: str | None) -> str | None:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s or None


def strip_tags(s: str) -> str:
    return clean(H.unescape(re.sub(r"<[^>]+>", " ", s)))


# ---------- 展覧会一覧・展覧会ページ ----------

def listing_links() -> list[tuple[str, str]]:
    """(展覧会ページ URL, 一覧での区分) を返す。"""
    found: dict[str, str] = {}
    for url in LISTING_URLS:
        page = get(url).text
        for pid in dict.fromkeys(re.findall(r"exhibition_post/(\d+)", page)):
            found.setdefault(f"{BASE}/archives/exhibition_post/{pid}", url)
    return sorted(found.items(), key=lambda kv: int(kv[0].rsplit("/", 1)[1]))


def page_info(page: str) -> tuple[str, str, str, str, str | None, list[str]]:
    """展覧会ページから (タイトル, 開始日, 終了日, 会場の室, 会期の原文, 作品リスト PDF の URL 群) を読む。"""
    title_tag = re.search(r"<title>(.*?)</title>", page, flags=re.S)
    title = clean(re.sub(r"\s*[–\-|]\s*長崎県美術館\s*$", "", H.unescape(title_tag.group(1)))) if title_tag else None
    body = re.sub(r"(?s)<(script|style).*?</\1>", "", page)
    lines = [l.strip() for l in H.unescape(re.sub(r"<[^>]+>", "\n", body)).split("\n") if l.strip()]
    if "会期" not in lines or "会場" not in lines:
        raise RuntimeError(f"会期・会場の見出しがありません: {title}")
    dline = lines[lines.index("会期") + 1]
    # 「2026年12月9日（水）～17日（木）」のように終了の月・年を省くことがある
    m = re.match(r"(\d{4})年(\d{1,2})月(\d{1,2})日.*?[～〜~ー－–\-→]\s*(?:(\d{4})年)?(?:(\d{1,2})月)?(\d{1,2})日", dline)
    if not m:
        raise RuntimeError(f"会期が読めません: {dline}")
    y1, mo1, d1 = (int(m.group(n)) for n in (1, 2, 3))
    mo2 = int(m.group(5)) if m.group(5) else mo1
    d2 = int(m.group(6))
    y2 = int(m.group(4)) if m.group(4) else y1 + ((mo2, d2) < (mo1, d1))
    room = lines[lines.index("会場") + 1]
    # 「作品リスト」「出品リスト」「目録」と書かれたリンクの PDF だけを出品リストとみなす
    anchors = re.findall(r'<a [^>]*href="([^"]+\.pdf)"[^>]*>(.*?)</a>', page, flags=re.S | re.I)
    pdfs = [u for u, text in anchors if re.search(r"作品リスト|出品リスト|目録", strip_tags(text) or "")]
    return title or "", dt.date(y1, mo1, d1).isoformat(), dt.date(y2, mo2, d2).isoformat(), room, dline, list(dict.fromkeys(pdfs))


# ---------- 出品リスト PDF ----------

PAT = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>')
LABELS = {"No.": "no", "№": "no", "作家名": "artist", "作品名": "title",
          "制作年": "date", "制作年ほか": "date", "素材・技法": "tech"}
TEXT_COLS = ("artist", "title", "tech", "date")
FLAG_WORDS = {"新"}  # 新収蔵などの目印。表の内容ではない
NOTE_WORDS = ("須磨コレクション", "寄託", "個人蔵", "寄贈", "【")

MODERN = re.compile(r"(明治|大正|昭和|平成|令和|近代|現代)")
PRE_ERA = re.compile(r"(江戸|室町|鎌倉|桃山|安土|平安|奈良|飛鳥|縄文|弥生|古墳)")
YEAR4 = re.compile(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(?!\d)")
CENTURY = re.compile(r"(\d{1,2})世紀")


def pdf_pages(pdf: bytes) -> list[list[tuple[float, float, float, str]]]:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        out = subprocess.run(["pdftotext", "-bbox", str(path), "-"], check=True,
                             capture_output=True, text=True).stdout
    pages = []
    for pg in out.split("<page ")[1:]:
        words = [(float(a), float(b), float(c), H.unescape(t).strip())
                 for a, b, c, _, t in PAT.findall(pg)]
        pages.append([w for w in words if w[3]])
    return pages


def _line_cells(ln: list[tuple[float, float, float, str]],
                hdr: list[tuple[str, float, float]]) -> dict[str, str]:
    """1 行の単語を列に振り分けて、列ごとの文字列にする。"""
    # 番号の列は見出し「No.」の横位置で決める。文字の列は、単語の左端が入る最も右の見出し
    # （作家名の見出しは本文より右に寄るため、どの見出しにも入らない単語は最初の文字の列にする）
    cells: dict[str, list[str]] = {k: [] for k, _, _ in hdr}
    text_cols = [h for h in hdr if h[0] != "no"]
    no_col = next((h for h in hdr if h[0] == "no"), None)
    for w in sorted(ln, key=lambda w: w[0]):
        if no_col and no_col[1] - 15 <= (w[0] + w[2]) / 2 <= no_col[2] + 15:
            col = "no"
        else:
            cand = [h[0] for h in text_cols if h[1] <= w[0] + 12]
            col = cand[-1] if cand else text_cols[0][0]
        cells.setdefault(col, []).append(w[3])
    return {k: "".join(v) for k, v in cells.items()}


def parse_pdf(pdf: bytes) -> tuple[list[dict], list[str]]:
    """出品リストの行を読む。戻り値は (行の辞書のリスト, 読めなかった行の説明のリスト)。"""
    entries: list[dict] = []
    problems: list[str] = []
    hdr: list[tuple[str, float, float]] | None = None
    hdr_y = -1.0
    for words in pdf_pages(pdf):
        labs = [w for w in words if w[3] in LABELS]
        if labs:
            ys = sorted({round(w[1]) for w in labs})
            best = max(ys, key=lambda y: sum(1 for w in labs if round(w[1]) == y))
            hl = [w for w in labs if abs(round(w[1]) - best) <= 3]
            if len({w[3] for w in hl}) >= 3 and any(w[3] == "作品名" for w in hl):
                hdr = sorted(((LABELS[w[3]], w[0], w[2]) for w in hl), key=lambda kv: kv[1])
                hdr_y = min(w[1] for w in hl)
        if hdr is None:
            continue
        body = sorted((w for w in words if w[1] > hdr_y + 6 and w[3] not in FLAG_WORDS),
                      key=lambda w: (w[1], w[0]))
        lines: list[list[tuple[float, float, float, str]]] = []
        cur: list[tuple[float, float, float, str]] = []
        cy: float | None = None
        for w in body:
            if cy is None or abs(w[1] - cy) > 3.5:
                if cur:
                    lines.append(cur)
                cur, cy = [w], w[1]
            else:
                cur.append(w)
        if cur:
            lines.append(cur)
        # 番号の行を作品の始まりとし、番号のない行（作品名・作家名の折り返し）は y 座標が最も近い作品に入れる
        rows: list[tuple[float, dict[str, str], list[tuple[float, dict[str, str]]]]] = []
        extras: list[tuple[float, dict[str, str]]] = []
        for ln in lines:
            text = _line_cells(ln, hdr)
            no = text.get("no", "").strip()
            y = ln[0][1]
            if re.fullmatch(r"\d{1,3}", no):
                rows.append((y, {k: text.get(k, "") for k in ("no", "artist", "title", "date", "tech")}, []))
            elif "".join(text.get(k, "") for k in TEXT_COLS).strip():
                extras.append((y, text))
        for ey, text in extras:
            near = min(rows, key=lambda r: abs(r[0] - ey), default=None)
            if near is None or abs(near[0] - ey) > 20 or re.match(r"[※＊*]", "".join(text.values())):
                problems.append(f"読めない行: {' | '.join(f'{k}:{v}' for k, v in text.items() if v)}")
                continue
            near[2].append((ey, text))
        for ry, first, pieces in rows:
            # 折り返しの断片を y 座標の順（上の行から）につなぐ
            cell = {k: "" for k in ("no", "artist", "title", "date", "tech")}
            cell["no"] = first["no"]
            for _, t in sorted([(ry, first)] + pieces, key=lambda pc: pc[0]):
                for k in TEXT_COLS:
                    if t.get(k):
                        prev = cell[k]
                        sep = " " if prev and t[k] and prev[-1:].isascii() and t[k][:1].isascii() else ""
                        cell[k] = (prev + sep + t[k]).strip()
            entries.append(cell)
    return entries, problems


def classify(date_text: str) -> str:
    """制作年の表記から 'pre'（1868 年より前と確認できる）/ 'post' / 'unknown' を返す。"""
    t = re.sub(r"\s+", "", date_text or "")
    if not t:
        return "unknown"
    if MODERN.search(t):
        return "post"
    years = [int(y) for y in YEAR4.findall(t)]
    if years:
        return "post" if max(years) >= 1868 else "pre"
    centuries = [int(c) for c in CENTURY.findall(t)]
    if centuries:
        if max(centuries) >= 20:
            return "post"
        if max(centuries) <= 18:
            return "pre"
        return "unknown"  # 19世紀は前後半で 1868 年の前後にまたがるため判断しない
    if PRE_ERA.search(t):
        return "pre"
    return "unknown"


def split_note(tech: str) -> tuple[str, str | None]:
    """技法欄の末尾に付いた備考（所蔵・寄託の注記）を分ける。"""
    for w in NOTE_WORDS:
        i = tech.find(w)
        if i > 0:
            return tech[:i], tech[i:]
    return tech, None


def item_of(e: dict, room: str, start: str, end: str) -> dict:
    title = clean(e["title"]) or ""
    artist = clean(e["artist"])
    _, note = split_note(e.get("tech", ""))
    note = clean(note)
    holder = None if note and any(w in note for w in ("寄託", "個人蔵")) else HOLDER
    # 「1959年、長崎市寄託」のように制作年の欄に所蔵の注記が続くことがある
    date_part, _, date_note = e["date"].partition("、")
    if date_note:
        note = clean(" ".join(x for x in (note, date_note) if x))
        holder = None if any(w in date_note for w in ("寄託", "個人蔵")) else holder
    return {
        "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None, "volume_index": None,
        "entity_key": f"ext:{holder or '所蔵者不明'}:{title}:{artist or '作者不詳'}:0",
        "designation": None, "title": title, "volume_or_part": None, "artist": artist,
        "era": clean(date_part), "holder": holder, "gallery": room, "start_date": start, "end_date": end,
        "date_overridden_by_note": False, "scene_note": None, "raw_note": note,
    }


def manual_exists(start: str, end: str, source_url: str, title: str) -> Path | None:
    """手作業で収録済みの同じ会期のファイルを探す（自動取得のファイル名以外）。"""
    for p in OUT_DIR.glob("*.json"):
        if AUTO_RE.match(p.name):
            continue
        try:
            old = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if old.get("default_start_date") == start and old.get("default_end_date") == end:
            if old.get("source_url") == source_url or old.get("exhibition_title") in title or title in old.get("exhibition_title", ""):
                return p
    return None


def scrape_exhibition(url: str, listing: str, today: dt.date) -> int:
    post_id = url.rsplit("/", 1)[1]
    # 取得済みで会期終了済みのものは再取得しない
    existing = sorted(OUT_DIR.glob(f"*_post{post_id}.json"))
    if existing:
        old = json.loads(existing[0].read_text(encoding="utf-8"))
        if dt.date.fromisoformat(old["default_end_date"]) < today:
            print(f"post{post_id}: 会期終了済み・取得済み（スキップ）")
            return 0
    page = get(url).text
    title, start, end, room, dline, pdfs = page_info(page)
    if not pdfs:
        print(f"post{post_id} {title}: 作品リストなし（{listing.rsplit('/', 1)[1]}）")
        return 0
    if manual_exists(start, end, url, title):
        print(f"post{post_id} {title}: 手作業で収録済み（スキップ）")
        return 0

    items: list[dict] = []
    count = 0
    for pdf in pdfs:
        res = get(pdf, referer=url)
        entries, problems = parse_pdf(res.content)
        if not entries:
            print(f"post{post_id}: 出品リストとして読めない PDF をスキップ: {pdf}", file=sys.stderr)
            continue
        count += len(entries)
        for p in problems:
            print(f"要確認（未収録）: post{post_id}: {p}", file=sys.stderr)
        for e in entries:
            kind = classify(e["date"])
            if (kind == "pre" or is_copy(e["title"])) and clean(e["title"]):
                items.append(item_of(e, room, start, end))
            else:
                reason = "明治以降" if kind == "post" else "年代不明・判断不能"
                print(f"{reason}（未収録）: post{post_id}: No.{e['no']} {e['artist']} / {e['title']} / {e['date']}",
                      file=sys.stderr)
    print(f"post{post_id} {title}: 出品 {count} 件 → 明治以前 {len(items)} 件")
    if not items:
        return 0

    record = {
        "schema_version": "1.0.0", "institution_code": "nagasaki", "venue": VENUE,
        "exhibition_title": title, "is_special": False,
        "default_start_date": start, "default_end_date": end, "source_url": url,
        "archived_from_wayback": False,
        "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"), "items": items,
    }
    out = OUT_DIR / f"{start.replace('-', '')}_{end.replace('-', '')}_post{post_id}.json"
    if out.exists():
        old = json.loads(out.read_text(encoding="utf-8"))
        key = lambda r: [(i["title"], i["artist"], i["era"], i["raw_note"]) for i in r["items"]]
        if key(old) == key(record):
            print(f"{out.name}: 変更なし")
            return len(items)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out} ({len(items)} items)")
    return len(items)


def main() -> int:
    today = dt.datetime.now(JST).date()
    links = listing_links()
    if not links:
        raise RuntimeError("展覧会一覧から展覧会ページを1件も見つけられません")
    total = 0
    for url, listing in links:
        try:
            total += scrape_exhibition(url, listing, today)
        except Stop:
            raise
        except Exception as e:  # 1 件の展覧会ページが読めなくても、ほかの展覧会は続ける
            print(f"要確認（この展覧会は未処理）: {url}: {e}", file=sys.stderr)
    print(f"合計 {total} 件（今回の実行で読めた明治以前の作品）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
