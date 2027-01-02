#!/usr/bin/env python3
"""泉屋博古館（senoku）の展覧会ページから「出品リスト」PDF を読み、data/senoku/exhibitions/ に保存する。

使い方:
  python3 scripts/senoku/scrape_senoku.py
      展覧会一覧（現在・予定・過去・東京会場）を見て、出品リストがあり、まだ収録していない展覧会だけを追加する。
      既存ファイル（手作業分も含む）は上書きしない。source_url が一致する既存ファイルがあれば飛ばす。
  python3 scripts/senoku/scrape_senoku.py --url PAGE --out DIR
      検証用。指定した展覧会ページだけを読み、DIR に書き出す（収録済みの判定をしない）。

読み取り対象は「番号 / 作品名 / よみがな / 年代 / 作品名（英）」の列を持つ出品リスト（ブロンズギャラリー系）
だけ。ほかの体裁の目録（段組み、近代絵画、現代美術など）は書き出さず、理由を標準出力に出す。
- 行の番号が連番にならない（読み落としの疑い）目録は、その展覧会全体を書き出さない。
- 時代（年代）が読めない行は収録せず、件数と行を警告する。
- 明治以降の作品は除外する。時代が確認できない作品は入れない。
- 作品解説文・画像は保存しない。PDF は一時ディレクトリで読み、リポジトリには置かない。
依存: 標準ライブラリと pdftotext（poppler-utils）。HTTP は scripts/common_http.py（robots.txt・5秒間隔）。
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import re
import subprocess
import sys
import tempfile
import unicodedata
import urllib.error
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import common_http  # noqa: E402
from copies import is_copy  # noqa: E402

BASE = "https://sen-oku.or.jp"
LIST_PAGES = [
    f"{BASE}/program/",           # 現在・開催予定（京都）
    f"{BASE}/kyoto/program/past",  # 過去の展覧会（京都）
    f"{BASE}/tokyo",               # 東京会場
    f"{BASE}/tokyo/program_t",     # 東京会場の展覧会一覧
]
OUT_DIR = ROOT / "data" / "senoku" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
HOLDER_KYOTO = "泉屋博古館"
HOLDER_TOKYO = "泉屋博古館東京"
VENUE_KYOTO = "泉屋博古館"
VENUE_TOKYO = "泉屋博古館東京"
LIST_LABEL = "出品リスト"
MIN_ROWS = 5

PROGRAM_RE = re.compile(r'href="((?:https://sen-oku\.or\.jp)?/program/[^"#?]+)"')
ROW_RE = re.compile(r"^\s*((?:\d{1,2}|[IVX]{1,4})\s*[-－]\s*\d{1,3})(?=\s)\s*(.*?)\s*$")
GALLERY_RE = re.compile(r"^\s*(?:Gallery_\d+|第\s*\d+\s*展示室)\s{2,}(.+?)\s*$")
ERA_MARK = re.compile(r"[／/]|BCE|CE")  # 時代の欄: 「殷後期／ BCE12-11c」「平安/ CE12c」の形
JAPANESE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")
PERIOD_RE = re.compile(r"(通期|(\d{1,2})/(\d{1,2})\s*[〜～~\-]\s*(\d{1,2})/(\d{1,2}))\s*$")  # 行末の展示期間
MARK_DESIG = {"◉": "national-treasure", "⦿": "national-treasure", "◎": "important-cultural-property",
              "〇": "important-art-object", "○": "important-art-object", "◯": "important-art-object"}
MODERN = re.compile(r"明治|大正|昭和|平成|令和|近代|現代|20世紀|19世紀|\d{4}")
YOMI_RE = re.compile(r"^[ぁ-んー・ゝゞ]+$")
SPLIT_CELLS = re.compile(r"\s{2,}")


class Skip(Exception):
    """書き出さずに次へ進む理由。"""


class Stop(Exception):
    """サイトが拒否・障害を返した。このサイトへのアクセスをやめる（回避はしない）。"""


def check_status(res) -> None:
    """403 / 429 / 5xx はアクセスをやめる合図。404 など個別の不在は呼び出し側で扱う。"""
    if res.status_code in (403, 429) or res.status_code >= 500:
        raise Stop(f"HTTP {res.status_code} が返りました: {res.url}")


# ---------- 展覧会ページ ----------

def program_urls() -> list[str]:
    found: list[str] = []
    for page_url in LIST_PAGES:
        res = common_http.get(page_url)
        check_status(res)
        if not res.ok:
            print(f"warn: 一覧ページを取得できませんでした（HTTP {res.status_code}）: {page_url}")
            continue
        for href in PROGRAM_RE.findall(res.text):
            url = urllib.parse.urljoin(BASE, html.unescape(href))
            if not url.endswith("/"):
                url += "/"
            if url not in found:
                found.append(url)
    return found


def clean_text(s: str) -> str:
    s = re.sub(r"<br\s*/?>", "　", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = unicodedata.normalize("NFKC", html.unescape(s))
    return re.sub(r"\s+", " ", s).strip()


def page_info(page: str, page_url: str) -> dict:
    """展覧会ページから タイトル・会期・会場・出品リスト PDF の URL を読む。"""
    m = re.search(r"<title>(.*?)</title>", page, re.S)
    title = clean_text(m[1]).split(" | ")[0].strip() if m else ""  # <title> は「展覧会名 | 展覧会 | 会場」の形
    if not title:
        raise Skip("<title> から展覧会名が読めません")
    block = re.search(r"開催期間(.*?)開催場所", page, re.S)
    if not block:
        raise Skip("開催期間が読めません")
    dates = re.findall(r"(\d{4})\.(\d{1,2})\.(\d{1,2})", block[1])
    if len(dates) < 2:
        raise Skip("開催期間の日付が2つ読めません")
    start, end = (f"{y}-{int(mo):02d}-{int(d):02d}" for y, mo, d in dates[:2])
    place_m = re.search(r"開催場所(.*?)</", page, re.S)
    place = clean_text(place_m[1]) if place_m else ""
    pdf_url = None
    for href, label in re.findall(r'<a [^>]*href="([^"]+\.pdf)"[^>]*>(.*?)</a>', page, re.S):
        if clean_text(label) == LIST_LABEL:
            pdf_url = urllib.parse.quote(urllib.parse.urljoin(page_url, html.unescape(href)), safe=":/?=&%#")
            break
    return {"title": title, "start": start, "end": end, "place": place, "pdf": pdf_url}


# ---------- 出品リスト PDF ----------

def pdf_text(pdf: bytes) -> str:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        return subprocess.run(["pdftotext", "-layout", str(path), "-"], check=True,
                              capture_output=True, text=True).stdout


HEADER_RANGE = re.compile(r"(\d{1,2})[/.](\d{1,2})\s*\S{0,6}\s*[〜～~\-]\s*(\d{1,2})[/.](\d{1,2})")


def check_header(text: str, info: dict) -> None:
    """目録の冒頭に会期（M/D〜M/D）があれば、展覧会ページの会期と一致するか確かめる。
    違えば、特集展示だけの期間など別の期間の目録かもしれないので書き出さない。"""
    head = "\n".join(unicodedata.normalize("NFKC", t) for t in text.splitlines()[:40])
    m = HEADER_RANGE.search(head)
    if not m:
        return
    start = (int(m[1]), int(m[2]))
    end = (int(m[3]), int(m[4]))
    ps = (int(info["start"][5:7]), int(info["start"][8:10]))
    pe = (int(info["end"][5:7]), int(info["end"][8:10]))
    if (start, end) != (ps, pe):
        raise Skip(f"目録の冒頭の会期 {m[1]}/{m[2]}〜{m[3]}/{m[4]} が展覧会ページ（{ps[0]}/{ps[1]}〜{pe[0]}/{pe[1]}）と違う")


def parse_rows(text: str, year: int) -> tuple[list[dict], list[str]]:
    """(行の一覧, 警告) を返す。行 = {num, gallery, title, era, designation, period, start, end}。
    時代が読めない行は除く。year は行の展示期間（M/D）に付ける年（会期の開始年）。"""
    rows: list[dict] = []
    warns: list[str] = []
    gallery = ""
    raw_nums: list[str] = []
    for line in text.splitlines():
        line = unicodedata.normalize("NFKC", line).replace("\u3000", " ")
        g = GALLERY_RE.match(line)
        if g:
            gallery = re.sub(r"\s+", " ", re.sub(r"^特集展示\s*", "", g[1])).strip()
            continue
        m = ROW_RE.match(line)
        if not m:
            continue
        num = re.sub(r"\s*-\s*", "-", m[1])
        raw_nums.append(num)
        rest = m[2]
        period = None
        pm = PERIOD_RE.search(rest)
        if pm:
            period = pm[1]
            rest = rest[: pm.start()].rstrip()
        cells = [c for c in SPLIT_CELLS.split(rest) if c]
        era_idx = next((i for i in range(1, len(cells))
                        if ERA_MARK.search(cells[i]) and not re.search(r"\d+/\d+", cells[i])), None)
        era = ""
        if era_idx is not None:
            head = re.split(r"[／/（(]", cells[era_idx])[0].split()  # よみがなと時代が同じ欄に並ぶ場合は最後の語
            era = head[-1] if head else ""
        if not era or re.search(r"[A-Za-z]", era) or not JAPANESE.search(era):
            warns.append(f"  時代が読めない行を除外: {num} {m[2][:60]}")
            continue
        before = cells[:era_idx]
        if len(before) >= 2 and YOMI_RE.match(before[-1].replace(" ", "")):
            before = before[:-1]  # よみがなの欄
        title = "".join(before).strip().replace("(", "（").replace(")", "）")  # 作品名は全角の括弧
        designation = "none"
        if title and title[0] in MARK_DESIG:
            designation = MARK_DESIG[title[0]]
            title = title[1:].strip()
        if not title:
            warns.append(f"  作品名が読めない行を除外: {num} {m[2][:60]}")
            continue
        if (MODERN.search(era) or era == "清") and not is_copy(title):
            continue  # 明治以降は除外。清は明治にかかるため時代が確定しない
        row_start, row_end = None, None
        if period and period != "通期":
            pm2 = PERIOD_RE.search(period)
            m1, d1, m2, d2 = int(pm2[2]), int(pm2[3]), int(pm2[4]), int(pm2[5])
            y2 = year + 1 if m2 < m1 else year
            row_start, row_end = f"{year}-{m1:02d}-{d1:02d}", f"{y2}-{m2:02d}-{d2:02d}"
        rows.append({"num": num, "gallery": gallery, "title": title, "era": era,
                     "designation": designation, "period": period,
                     "start": row_start, "end": row_end})
    # 番号が連番になっていなければ読み落としの疑いがあるので全体を止める
    by_prefix: dict[str, set[int]] = {}
    for n in raw_nums:
        p, _, sfx = n.rpartition("-")
        by_prefix.setdefault(p, set()).add(int(sfx))
    for p, nums in by_prefix.items():
        missing = [i for i in range(1, max(nums) + 1) if i not in nums]
        if missing:
            raise Skip(f"番号 {p}- が連番になっていません（欠け: {missing[:8]}）。読み落としの疑い")
    return rows, warns


# ---------- 書き出し ----------

def build_record(info: dict, rows: list[dict], page_url: str, pdf_url: str) -> dict:
    tokyo = "東京" in info["place"]
    venue = VENUE_TOKYO if tokyo else VENUE_KYOTO
    holder = HOLDER_TOKYO if tokyo else HOLDER_KYOTO
    title = info["title"]
    items = []
    for r in rows:
        start = r["start"] or info["start"]
        end = r["end"] or info["end"]
        overridden = r["start"] is not None
        items.append({
            "raw_catalog_id": None,
            "base_catalog_id": None,
            "normalized_catalog_id": None,
            "volume_index": None,
            "entity_key": f"ext:{holder}:{r['title']}:作者不詳:0",
            "designation": r["designation"],
            "title": r["title"],
            "volume_or_part": None,
            "artist": None,
            "era": r["era"],
            "holder": holder,
            "gallery": r["gallery"] or None,
            "start_date": start,
            "end_date": end,
            "date_overridden_by_note": overridden,
            "scene_note": None,
            "raw_note": f"展示期間 {r['period']}" if overridden else None,
            "list_number": r["num"],
        })
    return {
        "schema_version": "1.0.0",
        "institution_code": "senoku",
        "venue": venue,
        "exhibition_title": title,
        "is_special": title.startswith("特別展"),
        "default_start_date": info["start"],
        "default_end_date": info["end"],
        "source_url": page_url,
        "list_source_url": pdf_url,
        "list_status": f"出品リスト（PDF）から自動取得。時代が読める作品を収録（{len(items)}件）",
        "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"),
        "items": items,
    }


def out_name(page_url: str, start: str) -> str:
    slug = urllib.parse.urlsplit(page_url).path.strip("/").rpartition("/")[2]
    m = re.match(r"^(t_)?(\d{6,8})_(.+)$", slug)
    if m:
        return f"{m[1] or ''}{start[:7]}_{m[3]}.json"
    return f"{start[:7]}_{slug}.json"


def existing_source_urls() -> set[str]:
    urls = set()
    for f in OUT_DIR.glob("*.json"):
        try:
            urls.add(json.loads(f.read_text(encoding="utf-8")).get("source_url", "").rstrip("/"))
        except (OSError, json.JSONDecodeError):
            print(f"warn: 読めない既存ファイル: {f}")
    return urls


def process(page_url: str) -> dict | None:
    """1 展覧会を読んで record を返す。書き出さない。読めなければ理由を出して None。"""
    res = common_http.get(page_url)
    check_status(res)
    if not res.ok:
        print(f"skip: 展覧会ページを取得できませんでした（HTTP {res.status_code}）: {page_url}")
        return None
    info = page_info(res.text, page_url)
    if not info["pdf"]:
        print(f"skip: 出品リストがありません: {info['title']} {page_url}")
        return None
    try:
        pdf = common_http.fetch_bytes(info["pdf"], accept=common_http.PDF_ACCEPT)
    except urllib.error.HTTPError as e:
        if e.code in (403, 429) or e.code >= 500:
            raise Stop(f"HTTP {e.code} が返りました: {info['pdf']}") from e
        raise Skip(f"出品リストを取得できませんでした（HTTP {e.code}）") from e
    text = pdf_text(pdf)
    check_header(text, info)
    rows, warns = parse_rows(text, int(info["start"][:4]))
    for w in warns:
        print(w)
    if len(rows) < MIN_ROWS:
        raise Skip(f"読めた行が {len(rows)} 件しかありません（レイアウトが違う可能性）")
    print(f"read: {info['title']} {info['start']}〜{info['end']} 収録 {len(rows)} 件 {page_url}")
    return build_record(info, rows, page_url.rstrip("/") + "/", info["pdf"])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", help="検証用: この展覧会ページだけを読む")
    ap.add_argument("--out", help="検証用: 書き出し先ディレクトリ（--url と併用）")
    args = ap.parse_args()

    if args.url:
        out_dir = Path(args.out) if args.out else None
        if out_dir is None:
            print("--url には --out も必要です")
            return 2
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            rec = process(args.url)
        except Skip as e:
            print(f"skip: {e}: {args.url}")
            return 0
        if rec:
            name = out_name(args.url, rec["default_start_date"])
            (out_dir / name).write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"wrote: {out_dir / name} ({len(rec['items'])} 件)")
        return 0

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    known = existing_source_urls()
    written = 0
    try:
        for url in program_urls():
            if url.rstrip("/") in known:
                continue  # 収録済み（手作業分を含む）。上書きしない
            try:
                rec = process(url)
            except Skip as e:
                print(f"skip: {e}: {url}")
                continue
            if not rec:
                continue
            path = OUT_DIR / out_name(url, rec["default_start_date"])
            if path.exists():
                print(f"skip: 同名のファイルが既にあります: {path.name}")
                continue
            path.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            known.add(url.rstrip("/"))
            written += 1
            print(f"wrote: {path.relative_to(ROOT)} ({len(rec['items'])} 件)")
    except common_http.Forbidden as e:
        print(f"error: {e}。このサイトへのアクセスを止めます。回避はしません")
        return 1
    except Stop as e:
        print(f"error: {e}。このサイトへのアクセスを止めます。回避はしません")
        return 1
    except (urllib.error.URLError, TimeoutError) as e:
        print(f"error: 接続できませんでした（{e}）。このサイトへのアクセスを止めます")
        return 1
    print(f"新規 {written} 件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
