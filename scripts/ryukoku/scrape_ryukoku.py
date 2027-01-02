#!/usr/bin/env python3
"""龍谷ミュージアムの展覧会の出品目録（list_j.pdf）から、明治以前の作品を data/ryukoku/exhibitions/ に保存する。

使い方: python3 scripts/ryukoku/scrape_ryukoku.py [出力先ディレクトリ]
  出力先を省略すると data/ryukoku/exhibitions/ に書く。検証用に一時ディレクトリを指定できる。
  指定した出力先に既に同じ source_url のファイルがあれば、そのページは飛ばす（data/ryukoku 全体で判定）。

- 一覧: /exhibition/past.html（過去）と /exhibition/（開催中・今後）から展覧会ページの URL を集める。
- 展覧会ページから、題名・会期（「会期 2025年9月20日…」）と出品リスト images/list_j.pdf（または list_ex_j.pdf）を見つける。
- PDF は pdftotext -layout で読む。読めない・怪しい目録は書き出さず警告する（番号の欠け、文字化け、
  作品名が空、時代が読めない行など）。明治以降・複製は除外。時代が確認できない作品は入れない。
- 解説文・画像は保存しない。PDF は一時ディレクトリで処理し、リポジトリには置かない。
依存: 標準ライブラリと pdftotext（poppler-utils）。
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
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import common_http  # noqa: E402
from copies import is_copy  # noqa: E402

BASE = "https://museum.ryukoku.ac.jp"
LIST_PAGES = [f"{BASE}/exhibition/past.html", f"{BASE}/exhibition/"]
DATA_DIR = ROOT / "data" / "ryukoku" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
HOLDER_DEFAULT = "龍谷ミュージアム"
# 一覧ページのリンク。past.html は相対（"2019/12ten/"）、/exhibition/ は絶対パスで書かれている
EXH_RE = re.compile(r'href="(?:https?://museum\.ryukoku\.ac\.jp)?(?:/exhibition/)?(\d{4})/([A-Za-z0-9_\-]+)/"')

# 行頭が「番号 + 空白」の行を作品の始まりとみなす（例: "1   史記 巻第九十五 ...", "1-1  ナーガ..."）
ROW_RE = re.compile(r"^\s{0,24}(\d{1,3}(?:-\d{1,2})?)\s+(?:([◎◉])\s+)?(\S.*?)\s*$")
# 番号だけの行（作品名は次の行から始まる。例: "18" の次の行に "日光・月光…"）
BARE_RE = re.compile(r"^\s{0,24}(\d{1,3}(?:-\d{1,2})?)\s*([◎◉])?\s*$")
MARKS = {"〇", "○", "◯"}
SPLIT_RE = re.compile(r"\s{2,}")
RANGE_PAREN = re.compile(r"[（(]\s*\d{4}\s*[〜～~\-‐―ー]\s*\d{0,4}\s*[）)]")
YEAR_RE = re.compile(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(?!\d)")
POST_RE = re.compile(r"(明治|大正|昭和|平成|令和|近代|現代)")
PRE_ERA_RE = re.compile(r"(江戸|室町|鎌倉|桃山|安土|平安|奈良|飛鳥|白鳳|南北朝|元禄|享保|寛政|文化|文政|天保|嘉永|安政|慶長|元和|寛永|承応|明暦|寛文|延宝|貞享|宝永|正徳|元文|宝暦|明和|安永|天明|享和|弘化|万延|文久|元治|慶応|寛保|延享|寛延|正保|慶安|万治|天和|貞亨|貞治|応永|永享|文明|明応|天文|永禄|元亀|天正|文禄|慶安|寛正|康正|長禄|宝徳|享徳|康暦|至徳|嘉慶|明徳|元中|応安|貞和|観応|正平|建武|延慶|正安|永仁|弘安|建治|文永|正応|元久|建保|承久|貞応|嘉禄|安貞|寛喜|貞永|仁治|寛元|宝治|建長|康元|正嘉|正元|文応|弘長|建仁|元徳|元弘|嘉暦|正中|文保|元応|元亨|文和|康安|応安|永和|康応|明徳|応永|永享|嘉吉|文安|宝徳|享徳|寛正|文正|応仁|文明|長享|延徳|明応|永正|大永|享禄|天文|弘治|永禄|元亀|天正|文禄|慶長|元和)")
CENTURY_RE = re.compile(r"(\d{1,2})世紀")
BCE_RE = re.compile(r"前\s?\d+(?:[〜～~\-]\d+)?(?:年|世紀)")  # 例: 前2000年頃、前8～前3世紀頃（紀元前は明治以前）

ARTIST_HINT_RE = re.compile(r"(筆|画|賛|絵：|詞：|写$|作者|撰)")
MATERIAL_RE = re.compile(r"(紙本|絹本|木造|銅造|石製|粘土|鍍金|漆|金銅|墨画|彩色|着色)")
OUT_TITLE_SUFFIX = re.compile(r"\s*[|｜].*$")


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def norm(s: str) -> str:
    return unicodedata.normalize("NFKC", s)


def clean(s: str | None) -> str | None:
    s = re.sub(r"\s+", " ", (s or "")).strip()
    return s or None


# ---------- 展覧会ページ ----------

def page_info(page: str, url: str) -> tuple[str, str, str, str] | None:
    """(題名, 開始日, 終了日, 出品リスト URL) を返す。読めなければ None。"""
    m = re.search(r"<title>([^<]*)</title>", page)
    title = clean(H.unescape(OUT_TITLE_SUFFIX.sub("", m.group(1) if m else "")))
    text = clean(H.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"(?s)<(script|style).*?</\1>", "", page))))
    d = re.search(
        r"会期\s*(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日.*?[〜～~\-–]\s*(?:(\d{4})年\s*)?(\d{1,2})月\s*(\d{1,2})日",
        norm(text or ""),
    )
    if not title or not d:
        return None
    y1, mo1, d1, mo2, d2 = (int(d.group(n)) for n in (1, 2, 3, 5, 6))
    y2 = int(d.group(4)) if d.group(4) else y1 + ((mo2, d2) < (mo1, d1))
    start, end = dt.date(y1, mo1, d1).isoformat(), dt.date(y2, mo2, d2).isoformat()
    pdfs = list(dict.fromkeys(re.findall(r'href="(images/list_(?:ex_)?j\.pdf)', page)))
    if not pdfs:
        return title, start, end, ""
    return title, start, end, f"{url.rstrip('/')}/{pdfs[0]}"


# ---------- PDF ----------

def pdf_text(pdf: bytes) -> str:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        return subprocess.run(["pdftotext", "-layout", str(path), "-"], check=True,
                              capture_output=True, text=True).stdout


def is_garbled(s: str) -> bool:
    """フォント埋め込みの都合で文字化けした出力（私用領域・CJK 以外の記号だらけ）を検出する。"""
    if not s:
        return False
    pua = sum(1 for c in s if "\ue000" <= c <= "\uf8ff")
    good = sum(1 for c in s if c.isascii() and c.isalnum() or "\u3040" <= c <= "\u30ff" or "\u4e00" <= c <= "\u9fff")
    return pua > 0 or good < max(1, len(s)) * 0.5


def era_of(cell: str) -> str | None:
    """時代が読める（明治以前）なら時代の文字列、読めない・明治以降なら None。"""
    t = RANGE_PAREN.sub("", cell)
    if POST_RE.search(t):
        return None
    years = [int(y) for y in YEAR_RE.findall(t)]
    if any(y >= 1868 for y in years):
        return None
    if years or PRE_ERA_RE.search(t):
        return cell
    if BCE_RE.search(t):
        return cell
    centuries = [int(c) for c in CENTURY_RE.findall(t)]
    if centuries and max(centuries) <= 18:
        return cell
    return None


def has_era_marker(cell: str) -> bool:
    t = RANGE_PAREN.sub("", cell)
    return bool(YEAR_RE.search(t) or PRE_ERA_RE.search(t) or CENTURY_RE.search(t) or BCE_RE.search(t) or POST_RE.search(t))


def parse_rows(text: str):
    """(rows, problems) を返す。rows は作品ごとの dict。problems は警告文の一覧。"""
    lines = []
    for page in text.split("\f"):
        for ln in page.split("\n"):
            lines.append(norm(ln).rstrip())
    blocks: list[dict] = []
    cur = None
    for ln in lines:
        if not ln.strip():
            continue
        m = ROW_RE.match(ln)
        if m and not re.match(r"^\s*\d{1,2}\s*[〜～~]", ln):
            cur = {"no": m.group(1), "mark": m.group(2), "lines": [m.group(3)]}
            blocks.append(cur)
            continue
        b = BARE_RE.match(ln)
        if b:
            cur = {"no": b.group(1), "mark": b.group(2), "lines": []}
            blocks.append(cur)
            continue
        if cur is None:
            continue
        s = ln.strip()
        # ページ見出し・章見出し・凡例は作品の続きではない
        if re.match(r"^(第[0-9一二三四五六七八九十]+章|No|№|▶|前期|後期|参考|\d{4}年|※|・)", s):
            if re.match(r"^(第|No|№|▶|参考)", s):
                cur = None
            continue
        cur["lines"].append(ln.strip())

    rows, problems = [], []
    for b in blocks:
        cells_all = []
        marks_here = 0
        holder_guess = None
        for ln in b["lines"]:
            parts = [p for p in SPLIT_RE.split(ln.strip()) if p]
            cells_all.append(parts)
            if any(p in MARKS for p in parts):
                marks_here += sum(1 for p in parts if p in MARKS)
                non_mark = [p for p in parts if p not in MARKS and not p.startswith(("前期", "後期"))]
                if non_mark and holder_guess is None:
                    holder_guess = non_mark[-1]
        first = next((parts for parts in cells_all if parts), [])
        name = re.sub(r"^[◎◉]\s*", "", first[0]) if first else ""
        if not name or is_garbled(name) or not re.search(r"[\u3040-\u30ff\u4e00-\u9fffA-Za-z]", name):
            problems.append(f"作品名が読めない（番号{b['no']}）: {' / '.join(b['lines'])}")
            rows.append({"no": b["no"], "bad": True})
            continue
        flat_cells = [c for parts in cells_all for c in parts]
        era_cells = [c for c in flat_cells if has_era_marker(c) and c != name and not c.startswith(("詞", "絵", "筆"))]
        era_raw = next((c for c in era_cells if era_of(c) or POST_RE.search(RANGE_PAREN.sub("", c))), None)
        era = era_of(era_raw) if era_raw else None
        post = bool(era_raw and POST_RE.search(RANGE_PAREN.sub("", era_raw)))
        # 作者は「筆」「画」「賛」「絵：」「詞：」など作者であることが分かる表記のときだけ採る
        # （材質欄〔粘土焼成・木造など〕を作者と誤認しないため）
        artist = None
        for c in first[1:2]:
            if ARTIST_HINT_RE.search(c) and not has_era_marker(c) and not MATERIAL_RE.search(c):
                artist = c
        if holder_guess is None and first:  # 前期/後期の印がない表は、行末の欄を所蔵者とみなす
            last = first[-1]
            if len(first) >= 3 and not has_era_marker(last) and last not in MARKS:
                holder_guess = last
        holder = holder_guess if holder_guess and not has_era_marker(holder_guess) else None
        if holder and re.search(r"前期|後期|替|巻第|第.{1,3}幅|\d+月|\d+/\d+|展示", holder):  # 展示期間・巻替えの欄は所蔵者ではない
            holder = None
        rows.append({
            "no": b["no"], "mark": b["mark"], "name": clean(name), "artist": clean(artist),
            "era": clean(era), "post": post, "holder": clean(holder), "marks": marks_here,
            "raw": " / ".join(b["lines"]),
        })
    return rows, problems


def check_numbering(rows) -> str | None:
    nums = [r["no"] for r in rows]
    if not nums:
        return "番号が1つも読めない"
    if all(n.isdigit() for n in nums):
        seq = [int(n) for n in nums]
        if seq != list(range(1, len(seq) + 1)):
            missing = sorted(set(range(1, max(seq) + 1)) - set(seq))[:10]
            return f"番号が欠けている・順序が乱れている（欠け: {missing}）"
    return None


def build_items(rows, title, start, end, url):
    items, skipped = [], []
    for r in rows:
        if r.get("bad"):
            continue
        if r["post"] and not is_copy(r["name"]):
            continue
        if "複製" in r["name"]:
            continue
        if re.search(r"(うち|の|・|、|（|\()$", r["name"]):
            skipped.append(f"作品名が途中で切れている可能性（番号{r['no']}）: {r['name']}")
            continue
        if not r["era"]:
            skipped.append(f"時代が読めない（番号{r['no']}）: {r['raw']}")
            continue
        holder = r["holder"] or "所蔵者不明"
        title_w = r["name"]
        items.append({
            "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
            "volume_index": None,
            "entity_key": f"ext:{holder}:{title_w}:{r['artist'] or '作者不詳'}:0#{r['no']}",
            "designation": "important-cultural-property" if r["mark"] == "◎" else
                           ("national-treasure" if r["mark"] == "◉" else None),
            "title": title_w, "volume_or_part": None, "artist": r["artist"], "era": r["era"],
            "holder": r["holder"], "gallery": None, "start_date": start, "end_date": end,
            "date_overridden_by_note": False, "scene_note": None,
            "raw_note": f"目録番号{r['no']}；前期/後期の区分は出品リスト参照（本記録は会期全体）",
            "list_number": r["no"],
        })
    return items, skipped


def existing_sources() -> set[str]:
    out = set()
    for p in DATA_DIR.glob("*.json"):
        try:
            out.add(json.loads(p.read_text(encoding="utf-8")).get("source_url", ""))
        except (OSError, json.JSONDecodeError):
            pass
    return out


def scrape_exhibition(url: str, out_dir: Path) -> None:
    page = common_http.fetch_text(url)
    info = page_info(page, url)
    if not info:
        log(f"{url}: 題名または会期が読めない。飛ばす")
        return
    title, start, end, list_url = info
    if not list_url:
        log(f"{url}: 出品リストなし（飛ばす）")
        return
    try:
        pdf = common_http.fetch_bytes(list_url, accept=common_http.PDF_ACCEPT)
    except urllib.error.HTTPError as e:
        if e.code != 404:  # 403/429/5xx はサイトが拒否・混雑している。回避せず止める
            raise
        log(f"{url}: 出品リストが 404（飛ばす）")
        return
    text = pdf_text(pdf)
    rows, problems = parse_rows(text)
    if not rows:
        log(f"{url}: 出品リストから作品を読めない。書き出さない")
        return
    numbering = check_numbering(rows)
    if numbering:
        log(f"{url}: {numbering}。目録が怪しいので書き出さない")
        return
    if sum(1 for r in rows if r.get("bad")) > max(1, len(rows) // 10):
        log(f"{url}: 作品名が読めない行が多い。書き出さない")
        return
    items, skipped = build_items(rows, title, start, end, url)
    for p in problems + skipped:
        log(f"  未収録: {url} {p}")
    if not items:
        log(f"{url}: 明治以前の作品なし")
        return
    record = {
        "schema_version": "1.0.0", "institution_code": "ryukoku", "venue": HOLDER_DEFAULT,
        "exhibition_title": title, "is_special": "特別展" in title or "企画展" in title,
        "default_start_date": start, "default_end_date": end, "source_url": url,
        "archived_from_wayback": False,
        "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"),
        "list_source_url": list_url, "items": items,
    }
    out = out_dir / f"{start[:4]}-{url.rstrip('/').split('/')[-1]}.json"
    if out.exists():  # 既存ファイル（手作業の収録を含む）は上書きしない
        log(f"{out.name}: 既に存在するため書き出さない")
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out} ({len(items)} items, 未収録 {len(skipped)} 件・読み取り警告 {len(problems)} 件)")


def main() -> int:
    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else DATA_DIR
    known = existing_sources()
    urls: list[str] = []
    for lp in LIST_PAGES:
        for slug_year, slug in EXH_RE.findall(common_http.fetch_text(lp)):
            u = f"{BASE}/exhibition/{slug_year}/{slug}/"
            if u not in urls:
                urls.append(u)
    if not urls:
        raise RuntimeError("一覧ページから展覧会が見つからない")
    for u in urls:
        if u in known:
            continue
        scrape_exhibition(u, out_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
