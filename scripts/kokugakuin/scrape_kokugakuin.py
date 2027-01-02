#!/usr/bin/env python3
"""國學院大學博物館（kokugakuin）の特別展・企画展の出品目録 PDF を data/kokugakuin/exhibitions/ に保存する。

使い方: python3 scripts/kokugakuin/scrape_kokugakuin.py

一覧ページ（特別展・企画展の一覧）を全ページたどり、詳細ページの会期と「出品目録PDF」を読む。
- data/ に既にある展覧会（source_url または会期の開始日・終了日が一致）は取得しない。
  ただし本スクリプトが作ったファイルで会期終了前のものは、目録を取り直して更新する。
- 目録が次の場合は書き出さず、標準出力に理由を出す:
  作品名が文字として読めない（画像の目録）、前期・後期で会期が分かれている、番号が飛んでいる、
  時代の欄が読めない行がある、会期が読めない。
- 明治以降の作品は除外する。時代が明治以前と確認できない作品は入れず、標準エラーに出す。
- 解説文・画像は保存しない。PDF と HTML はローカルの一時ディレクトリで読んで捨てる。
依存: 標準ライブラリと pdftotext（poppler-utils）のみ。OCR や LLM は使わない。
"""

from __future__ import annotations

import datetime as dt
import html as H
import json
import re
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path
from urllib.parse import urljoin

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import common_http  # noqa: E402
from copies import is_copy  # noqa: E402

INSTITUTION = "kokugakuin"
VENUE = "國學院大學博物館"
INDEX_URL = "https://museum.kokugakuin.ac.jp/special_exhibition/"
OUT_DIR = ROOT / "data" / INSTITUTION / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))

DETAIL_RE = re.compile(r'https://museum\.kokugakuin\.ac\.jp/special_exhibition/detail/[^"\'\s<>]+\.html')
PAGE_RE = re.compile(r'special_exhibition/\?pageID=(\d+)')
ANCHOR_PDF_RE = re.compile(r'<a [^>]*?href="([^"]+?\.pdf)"[^>]*>(.*?)</a>', re.S)
WORD_RE = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>')

# 会期の日付。「令和6(2024)年2月17日」「令和8年（2026）7月7日」「2026年7月7日」などに対応する
DATE_TOK = re.compile(
    r"(?:(令和|平成|昭和)\s*(\d+)\s*(?:[(（](\d{4})[)）])?\s*年\s*)?"
    r"(?:(\d{4})\s*年\s*)?(?:[(（](\d{4})[)）]\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*日"
)
ERA_BASE = {"令和": 2018, "平成": 1988, "昭和": 1925}

# 目録の列（ヘッダ語 → 列名）。「前期」「後期」の列があると会期が分かれるので扱わない
HEADER_WORDS = [("no", ("№", "No")), ("title", ("作品名称", "史料名称", "名称")), ("ruby", ("ルビ",)), ("qty", ("員数",)),
                ("artist", ("作者", "著者", "絵師")), ("era", ("時代", "刊年", "成立", "年代")),
                ("holder", ("所蔵",)), ("pub", ("板元",)), ("period", ("前期", "後期"))]
NUM_RE = re.compile(r"\d+(?:-\d+|[a-z])?")  # 19-1（枝番）、36a（枝番の字）

# 時代の判定（千葉市美術館の scraper と同じ考え方）
MODERN = re.compile(r"(明治|大正|昭和|平成|令和|近代|現代)")
PRE = re.compile(r"(江戸|室町|鎌倉|桃山|安土|平安|奈良|慶長|元和|寛永|正保|慶安|承応|明暦|万治|寛文|延宝|天和|貞享|元禄|宝永|正徳|享保|元文|寛保|延享|寛延|宝暦|明和|安永|天明|寛政|享和|文化|文政|天保|弘化|嘉永|安政|万延|文久|元治|慶応|慶應|\d{1,2}世紀)")
YEAR4 = re.compile(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(?!\d)")


class SkipList(ValueError):
    """目録を読めないと判断したとき。このファイルは書き出さない。"""


# ---------- 詳細ページ ----------

def page_lines(page: str) -> list[str]:
    body = re.sub(r"(?s)<(script|style).*?</\1>", "", page)
    body = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h\d|tr|td|dt|dd)>", "\n", body)
    text = H.unescape(re.sub(r"<[^>]+>", "", body))
    out = []
    for line in text.split("\n"):
        line = re.sub(r"[ \t\u3000\xa0]+", " ", line).strip()
        if line:
            out.append(line)
    return out


def parse_kaiki(text: str) -> tuple[str, str] | None:
    """会期の文字列から (開始日, 終了日) の ISO 文字列を返す。読めなければ None。"""
    t = unicodedata.normalize("NFKC", text)
    t = re.sub(r"[(（][月火水木金土日祝・\s]*[)）]", "", t)  # 曜日の括弧は外す
    toks = list(DATE_TOK.finditer(t))
    if len(toks) < 2:
        return None
    dates = []
    for m in toks[:2]:
        era, n = m.group(1), m.group(2)
        explicit = next((int(g) for g in (m.group(3), m.group(4), m.group(5)) if g), None)
        year = explicit or (ERA_BASE[era] + int(n) if era else None)
        dates.append((year, int(m.group(6)), int(m.group(7))))
    (y1, m1, d1), (y2, m2, d2) = dates
    if y1 is None:
        return None
    if y2 is None:
        y2 = y1 + ((m2, d2) < (m1, d1))  # 年を跨ぐ会期は翌年
    return dt.date(y1, m1, d1).isoformat(), dt.date(y2, m2, d2).isoformat()


def detail_info(page: str, url: str) -> dict:
    """詳細ページから題名・会期・出品目録PDFを読む。出品目録がなければ pdf は None。"""
    lines = page_lines(page)
    idx = next((i for i, l in enumerate(lines) if l.startswith("会期") and "日" in l), None)
    if idx is None:
        raise SkipList("会期が読めません")
    kaiki_text = " ".join(lines[idx:idx + 2])
    j = idx - 1
    if lines[j] == "会期" and j >= 1:
        j -= 1
    title = lines[j]
    while title[:1] in DASHES and j >= 1:  # 題名が2行に分かれている（2行目が「ー…ー」で始まる）
        j -= 1
        title = lines[j] + title
    dates = parse_kaiki(lines[idx])
    pdf = None
    for href, anchor in ANCHOR_PDF_RE.findall(page):
        label = re.sub(r"\s+", "", H.unescape(re.sub(r"<[^>]+>", "", anchor)))
        if "出品目録" in label and "チラシ" not in label:
            pdf = urljoin(url, H.unescape(href))
            break
    return {"title": title, "dates": dates, "kaiki": kaiki_text, "pdf": pdf}


# ---------- 出品目録 PDF ----------

def pages_of(pdf: bytes) -> list[list[tuple[float, float, str]]]:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        s = subprocess.run(["pdftotext", "-bbox", str(path), "-"], check=True,
                           capture_output=True, text=True).stdout
    out = []
    for pg in s.split("<page ")[1:]:
        words = [(float(a), float(b), H.unescape(t).strip()) for a, b, _, _, t in WORD_RE.findall(pg)]
        out.append([w for w in words if w[2]])
    return out


def find_header(words):
    """ヘッダ行（作品名称と時代が同じ行にある）を探し、(列名→x の一覧, 行の y) を返す。"""
    for _, y0, t0 in words:
        if not any(t0.startswith(p) for p in HEADER_WORDS[1][1]):
            continue
        band = [w for w in words if abs(w[1] - y0) <= 6]
        cols = []
        for x, _, t in band:
            for name, prefixes in HEADER_WORDS:
                if any(t.startswith(p) for p in prefixes):
                    cols.append((x, name))
        names = {n for _, n in cols}
        if {"title", "era"} <= names:
            return sorted(cols), y0
    return None


def col_of(text: str, x: float, cols: list[tuple[float, str]]) -> str:
    """単語の列を決める。見出しは列の中央付近にあり、データは見出しより左にはみ出すので、
    隣り合う見出しの x の中点を境界にする。番号の列にある番号以外の語は、
    番号の列の近くなら見出し・注記（section）、離れていれば作品名とみなす。"""
    name = cols[0][1]
    for i, (hx, n) in enumerate(cols):
        if i == 0 or x >= (cols[i - 1][0] + hx) / 2:
            name = n
    if name == "no" and not (NUM_RE.fullmatch(text) or text.startswith("参考")):
        no_x = cols[0][0]
        if x <= no_x + 6:
            return "section"
        return next(n for _, n in cols if n != "no")
    return name


def group_lines(words):
    """単語を y 座標で行にまとめる（行内は x 順）。"""
    words = sorted(words, key=lambda w: (w[1], w[0]))
    lines, cur, cy = [], [], None
    for w in words:
        if cy is None or abs(w[1] - cy) > 3.5:
            if cur:
                lines.append(sorted(cur, key=lambda w: w[0]))
            cur, cy = [w], w[1]
        else:
            cur.append(w)
    if cur:
        lines.append(sorted(cur, key=lambda w: w[0]))
    return lines


def join_cell(parts: list[str]) -> str:
    out = ""
    for p in parts:
        if out and re.search(r"[A-Za-z.]$", out) and re.match(r"[A-Za-z]", p):
            out += " "
        out += p
    return re.sub(r"\s+", " ", out).strip()


DASHES = "ー―─－-"
SECTION_RE = re.compile(r"^(■|※|●|［|\[|[0-9０-９]\))")


def parse_list(pdf: bytes) -> list[dict]:
    """目録の行を読む。作品は番号の行で始まり、他の行は y 座標が最も近い番号の作品に入る。
    返り値は {no, title, artist, era, holder} の一覧（参考は no='参考'）。"""
    cols = None
    rows: list[dict] = []
    prev_last = None
    for words in pages_of(pdf):
        found = find_header(words)
        if found:
            cols, band_y = found
            if any(n == "period" for _, n in cols):
                raise SkipList("前期・後期で会期が分かれています（個別会期は扱わない）")
            body = [w for w in words if w[1] > band_y + 6]
        elif cols is None:
            continue
        else:
            body = words
        markers, others = [], []  # markers: (y, row); others: (y, [(col, text)])
        for ln in group_lines(body):
            tagged = [(col_of(t, x, cols), t) for x, _, t in ln]
            text = "".join(t for _, t in tagged)
            nos = "".join(t for c, t in tagged if c == "no")
            if nos and (NUM_RE.fullmatch(nos) or nos.startswith("参考")):
                row = {"no": "参考" if nos.startswith("参考") else nos,
                       "title": [], "artist": [], "era": [], "holder": [], "qty": [], "ruby": []}
                rows.append(row)
                markers.append((ln[0][1], row))
                for c, t in tagged:
                    if c != "no" and c in row:
                        row[c].append(t)
            elif nos or any(c == "section" for c, _ in tagged) or SECTION_RE.match(text):
                continue  # 見出し・注記の行は作品に入れない
            else:
                others.append((ln[0][1], [(c, t) for c, t in tagged]))
        markers.sort(key=lambda m: m[0])
        for y, parts in others:
            if markers:
                # 行の y が最も近い番号の作品に入れる（番号は行の中央に来ることがある）
                row = min(markers, key=lambda m: abs(m[0] - y))[1]
            else:
                row = prev_last  # ページ先頭の続き行は前のページの最後の作品へ
            if row is None:
                continue
            for c, t in parts:
                if c != "no" and c in row:
                    row[c].append(t)
        if markers:
            prev_last = markers[-1][1]
    if not rows:
        raise SkipList("作品行が1つも読めません")
    return [{k: (join_cell(v) if isinstance(v, list) else v) for k, v in r.items() if k != "ruby"}
            for r in rows]


def classify_era(text: str) -> str:
    t = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    years = [int(y) for y in YEAR4.findall(t)]
    if any(y >= 1868 for y in years) or MODERN.search(t):
        return "post"
    if years:
        return "pre"
    if PRE.search(t):
        return "pre"
    return "unknown"


def clean(s: str | None, latin: bool = False) -> str | None:
    s = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", s or "")).strip()
    if latin:  # 英文の併記（題名の訳・ローマ字）は収録しない
        s = re.sub(r"[A-Za-z][A-Za-z .'’,:&\-]*", " ", s)
    s = re.split(r"[■※●]|(?<![0-9０-９(（])[0-9０-９]\)", s)[0].strip()  # 行内に紛れた章見出し・注記を切る
    return s or None


def build_items(rows: list[dict], start: str, end: str) -> tuple[list[dict], dict]:
    period_mark = re.compile(r"(前期|後期)\s*[:：\[［]|(前期|後期)\s*[/／・]\s*(前期|後期)|(前期|後期)のみ|(前期|後期)展示|[（(](前期|後期)[）)]")
    for r in rows:
        if any(period_mark.search(v) for k, v in r.items() if k != "no" and v):
            raise SkipList(f"作品ごとに前期・後期の別があります（番号 {r['no']}）")
    works = [r for r in rows if r["no"] != "参考"]
    excluded_ref = len(rows) - len(works)
    bases = sorted({int(re.match(r"\d+", r["no"]).group()) for r in works})
    if not bases or bases != list(range(1, bases[-1] + 1)):
        raise SkipList(f"番号が飛んでいる、または欠けています: {bases[:5]}…")
    items, modern, unknown, replica = [], 0, [], 0
    for r in works:
        title, era = clean(r["title"], latin=True), clean(r["era"])
        title = re.sub(rf"^[{DASHES}]+", "", title or "") or None
        size = None
        m = re.search(r"\s*(\d+(?:\.\d+)?\s*[×x]\s*\d+(?:\.\d+)?)$", era or "")  # 法量は時代欄から外す
        if m:
            size, era = m.group(1), era[: m.start()].strip()
        if not title:
            raise SkipList(f"作品名が読めません（番号 {r['no']}）。画像の目録の可能性")
        if not era:
            raise SkipList(f"時代が読めません（番号 {r['no']}: {title}）")
        kind = classify_era(era)
        if re.search(r"複製|レプリカ|\[画像\]|［画像］", title):
            replica += 1  # 実物ではないものは除外（既存の収録と同じ扱い）
            continue
        if kind == "post" and not is_copy(title):
            modern += 1
            continue
        if kind == "unknown" and not is_copy(title):
            unknown.append(f"{r['no']} {title} [{era}]")
            continue
        artist = clean(r["artist"], latin=True)
        holder = clean(r["holder"], latin=True)
        note = f"法量: {size}" if size else None
        if artist and re.search(r"出土|旧蔵|伝来|寄贈|寄託", artist):  # 出土・伝来の欄は作者ではない
            note, artist = "; ".join(filter(None, [note, f"出土・伝来: {artist}"])), None
        elif artist in ("-", "―", "－"):
            artist = None
        items.append({
            "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
            "volume_index": None,
            "entity_key": f"ext:{holder or '所蔵者不明'}:{title}:{artist or '作者不詳'}:0",
            "designation": None, "title": title, "volume_or_part": None, "artist": artist,
            "era": era, "holder": holder, "gallery": None, "start_date": start, "end_date": end,
            "date_overridden_by_note": False, "scene_note": None, "raw_note": note,
            "list_number": r["no"],
        })
    # 列の読み違い（書名の括弧や「ー」の混入、時代欄に作品名が入る等）の疑いがあれば書き出さない
    for it in items:
        if re.search(r"[『』「」【】{}｛｝×]|展示|まで|から", it["era"] or "") or re.search(r"[【】{}｛｝]|^ー", it["title"]):
            raise SkipList(f"列の読み違いの疑い（{it['title']} / {it['era']}）")
    for u in unknown:
        print(f"時代が確認できないため未収録: {u}", file=sys.stderr)
    stats = {"works": len(works), "modern": modern, "unknown": len(unknown), "replica": replica,
             "reference": excluded_ref, "first": bases[0], "last": bases[-1]}
    return items, stats


def make_record(detail_url: str, info: dict, pdf_url: str, pdf: bytes, now: str) -> tuple[dict, str]:
    if not info["dates"]:
        raise SkipList("会期の日付が読めません")
    start, end = info["dates"]
    rows = parse_list(pdf)
    items, st = build_items(rows, start, end)
    if not items:
        raise SkipList("明治以前の作品がありません")
    status = "partial" if st["unknown"] else "complete"
    note = (f"出品目録PDF（番号{st['first']}〜{st['last']}、{st['works']}件）から自動収録。"
            f"明治以降 {st['modern']}件、複製・模造 {st['replica']}件、参考 {st['reference']}件を除外。"
            + (f"時代が確認できない {st['unknown']}件も除外。" if st["unknown"] else "")
            + "前期・後期の別はなし（会期全体）。")
    record = {
        "schema_version": "1.0.0", "institution_code": INSTITUTION, "venue": VENUE,
        "exhibition_title": info["title"], "is_special": info["title"].startswith("特別展"),
        "default_start_date": start, "default_end_date": end, "source_url": detail_url,
        "archived_from_wayback": False, "scraped_at": now,
        "list_source_url": pdf_url, "list_status": status, "status_note": note, "items": items,
    }
    fname = f"{start.replace('-', '')}_{end.replace('-', '')}_{Path(detail_url).stem}.json"
    return record, fname


# ---------- 取得 ----------

def fetch_text(url: str) -> str:
    res = common_http.get(url)
    res.raise_for_status()
    return res.text


def load_existing() -> tuple[dict[str, Path], set[tuple[str, str]]]:
    by_url, by_dates = {}, set()
    for p in sorted(OUT_DIR.glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        by_url[d["source_url"]] = p
        by_dates.add((d["default_start_date"], d["default_end_date"]))
    return by_url, by_dates


def list_detail_urls() -> list[str]:
    first = fetch_text(INDEX_URL)
    pages = {1} | {int(p) for p in PAGE_RE.findall(first)}
    urls = list(DETAIL_RE.findall(first))
    for n in sorted(pages - {1}):
        urls += DETAIL_RE.findall(fetch_text(f"{INDEX_URL}?pageID={n}"))
    return list(dict.fromkeys(urls))


def main() -> int:
    now = dt.datetime.now(JST).isoformat(timespec="seconds")
    today = dt.datetime.now(JST).date().isoformat()
    by_url, by_dates = load_existing()
    urls = list_detail_urls()
    print(f"詳細ページ {len(urls)} 件")
    wrote = 0
    for url in urls:
        refresh = False
        if url in by_url:
            old = json.loads(by_url[url].read_text(encoding="utf-8"))
            # 本スクリプトが作った（ファイル名が日付で始まる）会期中のものだけ取り直す
            if not re.match(r"^\d{8}_\d{8}_", by_url[url].name) or old["default_end_date"] < today:
                continue
            refresh = True
        res = common_http.get(url)
        if res.status_code == 404:
            print(f"詳細ページが見つかりません（未収録）: {url}", file=sys.stderr)
            continue
        res.raise_for_status()
        page = res.text
        try:
            info = detail_info(page, url)
            if not info["pdf"]:
                print(f"出品目録PDFなし（未収録）: {url}")
                continue
            if "前期" in info["kaiki"] or "後期" in info["kaiki"]:
                print(f"前期・後期で会期が分かれるため未収録: {url}", file=sys.stderr)
                continue
            if info["dates"] in by_dates and not refresh:
                print(f"会期が既存の展覧会と一致するため未収録: {url} {info['dates']}")
                continue
            res = common_http.get(info["pdf"], referer=url)
            if res.status_code == 404:
                print(f"目録PDFが見つかりません（未収録）: {info['pdf']}", file=sys.stderr)
                continue
            res.raise_for_status()
            record, fname = make_record(url, info, info["pdf"], res.content, now)
        except SkipList as e:
            print(f"目録を読めないため未収録: {url}: {e}", file=sys.stderr)
            continue
        out = OUT_DIR / fname
        if out.exists():
            old = json.loads(out.read_text(encoding="utf-8"))
            if old.get("items") == record["items"] and old.get("exhibition_title") == record["exhibition_title"]:
                print(f"{out.name}: 変更なし")
                continue
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {out} ({len(record['items'])} items)")
        wrote += 1
    print(f"完了: {wrote} 件を書き出し")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
