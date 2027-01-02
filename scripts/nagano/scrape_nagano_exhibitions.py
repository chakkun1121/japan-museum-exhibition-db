#!/usr/bin/env python3
"""長野県立歴史館（npmh.net）の過去の企画展・所蔵品展の出品目録 PDF を data/nagano/exhibitions/ に保存する。

使い方:
  python3 scripts/nagano/scrape_nagano_exhibitions.py
  python3 scripts/nagano/scrape_nagano_exhibitions.py --years 2022,2024 --out-dir DIR --ignore-existing  （検証用）

過去の企画展の年度別一覧を読み、展覧会ごとに出品目録（日本語 PDF）を探す。
- 手作業で収録済みの展覧会（会期の開始日・終了日、または出品目録の URL が既存ファイルと一致）は触らない。
- 本スクリプトが作ったファイルのうち、会期前〜会期中のものだけ上書き更新する。
目録は PDF のテキスト層を pdftotext -bbox の座標で列に分ける。見出し（番号・資料名・時代）が読めない、
番号が 1 から連番にならない、画像だけの PDF などは何も書かず標準出力に警告する。
明治以降・時代不明の作品は収録しない（理由を標準出力に出す）。解説文・画像は保存しない。
依存: 標準ライブラリと pdftotext（poppler-utils）。
"""

from __future__ import annotations

import argparse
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

PAST_URL = "https://www.npmh.net/exhibition/past.php"
DATA_DIR = ROOT / "data" / "nagano" / "exhibitions"
VENUE = "長野県立歴史館"
JST = dt.timezone(dt.timedelta(hours=9))
AUTO_MARK = "（自動取得）"  # list_status の先頭に付ける。これが付いたファイルだけ本スクリプトが更新する
CAP = 20.0  # 行の折り返し語をどの行に含めるかの上限（pt）

WORD = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="[\d.]+" yMax="[\d.]+">(.*?)</word>')
NUM_HDR = re.compile(r"^(番号|展示番号|目録番号|No\.?|NO\.?|№)$")
TITLE_HDR = re.compile(r"(資料名|史料名|作品名|資史料)")
HEADER_KEYS = [
    (NUM_HDR, "number"),
    (TITLE_HDR, "title"),
    (re.compile(r"^時代$"), "era"),
    (re.compile(r"^西暦$"), "seireki"),
    (re.compile(r"^(所蔵者|所蔵先|所蔵)$"), "holder"),
    (re.compile(r"^指定$"), "designation"),
    (re.compile(r"^備考$"), "note"),
    (re.compile(r"^展示期間$"), "period"),
]
ANCHOR = re.compile(r"^(\d+)(?:-\d+)?$|^参$")  # 行の番号（2-1 のような枝番も可）
LIST_LABEL = re.compile(r"(目録|資料一覧|史資料一覧)")  # 「展示示目録」のような誤字もあるため語の一部で判定する
LIST_EXCLUDE = re.compile(r"(英語|English|List of|チラシ|申込|講演)", re.I)
DATE_RANGE = re.compile(r"(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日.*?[~〜\-―−]\s*(?:(\d{4})年\s*)?(?:(\d{1,2})月\s*)?(\d{1,2})日")
PERIOD = re.compile(r"(前期|後期)\s*[:：]?\s*(\d{1,2})\s*[/月]\s*(\d{1,2})日?\s*(?:[（(][^）)]*[）)])?\s*[~〜\-―─−]\s*(?:(\d{1,2})\s*[/月]\s*)?(\d{1,2})")
MARK_PREFIX = re.compile(r"^[◎◯〇○⦿●]+")
MODERN = re.compile(r"(明治|大正|昭和|平成|令和|近代|現代|戦後|慶応4|慶應4|20世紀|19--20|19～20|19-20)")
YEAR4 = re.compile(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(?!\d)")
PRE = re.compile(r"(江戸|室町|鎌倉|桃山|安土|平安|奈良|飛鳥|縄文|弥生|古墳|戦国|中世|近世|\d{1,2}世紀)")


class ParseError(ValueError):
    """この展覧会の目録は読み取れない（書き出さない）。"""


# ---------- PDF の座標読み取り ----------

def pages_of(pdf: bytes) -> list[list[tuple[float, float, str]]]:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        out = subprocess.run(["pdftotext", "-bbox", str(path), "-"], check=True,
                             capture_output=True, text=True).stdout
    pages = []
    for pg in out.split("<page ")[1:]:
        words = [(float(x), float(y), H.unescape(t)) for x, y, t in WORD.findall(pg)]
        pages.append([w for w in words if w[2].strip()])
    return pages


def lines_of(words, tol=5.0):
    """y が近い語を 1 行にまとめる。[(y, [(x, y, text), ...]), ...]（上から順）"""
    lines: list[tuple[float, list]] = []
    for w in sorted(words, key=lambda w: (w[1], w[0])):
        if lines and abs(w[1] - lines[-1][0]) <= tol:
            lines[-1][1].append(w)
        else:
            lines.append((w[1], [w]))
    return [(y, sorted(ws, key=lambda w: w[0])) for y, ws in lines]


def header_of(words):
    """番号・資料名・時代を同じ行に持つ見出し行を探す。(見出し行の y, [(列の左端 x, 列の種類)])"""
    for y, line in lines_of(words):
        texts = [t for _, _, t in line]
        if not any(NUM_HDR.match(t) for t in texts):
            continue
        if not any(TITLE_HDR.search(t) for t in texts) or "時代" not in texts:
            continue
        cols = []
        for x, _, t in line:
            key = next((k for p, k in HEADER_KEYS if p.search(t)), "other")
            cols.append((x, key))
        return y, sorted(cols)
    return None


def col_of(cols, x):
    key = cols[0][1]
    for cx, k in cols:
        if cx <= x + 3:
            key = k
        else:
            break
    return key


ALIGN_TOL = 8.0  # 見出しの左端からこの範囲に作品名・時代の左端が無ければ、列の位置が合わない表とみなす
ERA_TOKEN = re.compile(r"(時代|年|世紀|不明|不詳|以降|江戸|室町|鎌倉|桃山|安土|平安|奈良|明治|大正|昭和|平成|令和|現代|近代|戦国|中世|近世|もしくは|\d|[〇一二三四五六七八九十元])")


def table_rows(pages) -> list[dict]:
    rows: list[dict] = []
    cols = None
    aligned = {"title": [0, 0], "era": [0, 0]}  # [左端が見出しに合う行数, 行数]
    for words in pages:
        hdr = header_of(words)
        if hdr:
            hy, cols = hdr
            top = hy + 5
        elif cols is None:
            continue
        else:
            top = 0
        stop = min((y for _, y, t in words if t.startswith("凡例")), default=float("inf"))
        body = [w for w in words if top < w[1] < stop]
        anchors = sorted(((y, t) for x, y, t in body if col_of(cols, x) == "number" and ANCHOR.match(t)))
        if not anchors:
            continue
        cells = [{} for _ in anchors]
        for x, y, t in body:
            key = col_of(cols, x)
            i = min(range(len(anchors)), key=lambda i: abs(anchors[i][0] - y))
            if abs(anchors[i][0] - y) > CAP:
                continue
            if key == "number":
                continue
            cells[i].setdefault(key, []).append((y, x, t))
        hx = {k: x for x, k in cols}
        for (ay, no), c in zip(anchors, cells):
            # 作品名が長くて時代の列に食い込んだ語（時代らしい文字を含まないもの）は作品名に戻す
            moved = [p for p in c.get("era", []) if not ERA_TOKEN.search(p[2])]
            if moved:
                c["era"] = [p for p in c["era"] if ERA_TOKEN.search(p[2])]
                c.setdefault("title", []).extend(moved)
            row = {"number": no}
            for key in ("title", "era", "seireki", "holder", "designation", "note", "period", "other"):
                parts = sorted(c.get(key, []), key=lambda p: (round(p[0] / 4), p[1]))
                row[key] = "".join(t for _, _, t in parts)
                if key in aligned and parts and key in hx:
                    aligned[key][1] += 1
                    aligned[key][0] += abs(min(x for _, x, _ in parts) - hx[key]) <= ALIGN_TOL
            rows.append(row)
    for key, (ok, n) in aligned.items():
        if n and ok < n * 0.9:
            raise ParseError(f"見出しと{key}の左端が合わない表です（{ok}/{n} 行）")
    return rows


def lines_text(pages) -> str:
    out = []
    for words in pages:
        for _, line in lines_of(words):
            out.append("".join(t for _, _, t in line))
    return "\n".join(out)


# ---------- 日付・時代・番号 ----------

def _date_in(base_year: int, base_month: int, m: int, d: int) -> dt.date:
    y = base_year + (1 if m < base_month - 6 else 0)
    return dt.date(y, m, d)


def period_dates(text: str, start: dt.date) -> dict[str, tuple[str, str]]:
    s = unicodedata.normalize("NFKC", text)
    out = {}
    for match in PERIOD.finditer(s):
        k, m1, d1, a, b = match.group(1), int(match.group(2)), int(match.group(3)), match.group(4), match.group(5)
        m2, d2 = (int(a), int(b)) if a else (m1, int(b))
        if k in out:
            continue
        p_start = _date_in(start.year, start.month, m1, d1)
        p_end = _date_in(start.year, start.month, m2, d2)
        if p_end < p_start:
            p_end = p_end.replace(year=p_end.year + 1)
        out[k] = (p_start.isoformat(), p_end.isoformat())
    return out


def era_class(era: str) -> str:
    t = re.sub(r"\s+", "", unicodedata.normalize("NFKC", era or ""))
    if not t:
        return "unknown"
    if MODERN.search(t):
        return "post"
    years = [int(y) for y in YEAR4.findall(t)]
    if any(y >= 1868 for y in years):
        return "post"
    if years or PRE.search(t):
        return "pre"
    return "unknown"


def check_numbers(rows) -> None:
    nums = [int(re.match(r"\d+", r["number"])[0]) for r in rows if re.match(r"\d", r["number"])]
    if not nums:
        raise ParseError("番号が読めません")
    missing = sorted(set(range(1, max(nums) + 1)) - set(nums))
    if missing:
        raise ParseError(f"番号が欠けています: {missing[:20]}")


def clean(s: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFC", s or ""))


def parse_list(pdf: bytes, start: dt.date, end: dt.date):
    """出品目録 PDF を読む。(items, 総件数, 除外メモ) を返す。読めなければ ParseError。"""
    pages = pages_of(pdf)
    if not any(pages):
        raise ParseError("文字の層がありません（画像のみの PDF）")
    periods = period_dates(lines_text(pages), start)
    rows = table_rows(pages)
    if not rows:
        raise ParseError("見出し（番号・資料名・時代）が読めません")
    check_numbers(rows)
    items, excluded = [], []
    for r in rows:
        title = clean(MARK_PREFIX.sub("", r["title"]))
        if not title:
            raise ParseError(f"作品名が読めない行があります: No.{r['number']}")
        era = unicodedata.normalize("NFKC", r["era"]).replace(" ", "")
        if r["seireki"] and r["seireki"] not in era:
            era = f"{era}（{unicodedata.normalize('NFKC', r['seireki'])}）" if era else ""
        kind = era_class(era)
        if kind != "pre" and not is_copy(title):
            reason = "明治以降" if kind == "post" else "時代不明"
            excluded.append(f"{r['number']}（{reason}）")
            continue
        # 時代の列の「鎌倉時代後期」などは期間ではないので除く。備考が所蔵先の列に食い込むことがあるため他の列は全部見る
        row_text = "".join(v for k, v in r.items() if k not in ("number", "era"))
        before, after = "前期" in row_text, "後期" in row_text
        if before and not after:
            if "前期" not in periods:
                raise ParseError(f"前期の期間が読めません: No.{r['number']}")
            s, e = periods["前期"]
            overridden = True
        elif after and not before:
            if "後期" not in periods:
                raise ParseError(f"後期の期間が読めません: No.{r['number']}")
            s, e = periods["後期"]
            overridden = True
        else:
            s, e = start.isoformat(), end.isoformat()
            overridden = False
        mark = "".join(MARK_PREFIX.findall(r["title"]))
        des = clean(r["designation"])
        if "国宝" in des or "⦿" in mark:
            designation = "national-treasure"
        elif "重要文化財" in des or "重文" in des or "◎" in mark:
            designation = "important-cultural-property"
        else:
            designation = None
        holder = clean(r["holder"]) or None
        notes = []
        if holder and re.search(r"(筆|前期|後期)", holder):
            # 所蔵先の列に作者名や期間の注記が混ざっている行は、所蔵先を確定できないので空にして原文を残す
            notes.append(f"所蔵先欄 {r['holder'].strip()}")
            holder = None
        if holder == "当館":
            holder = VENUE
        if r["note"].strip():
            notes.append(r["note"].strip())
        if r["period"].strip():
            notes.append(f"展示期間 {r['period'].strip()}")
        if des and designation is None:
            notes.append(f"指定 {des}")
        if "◯" in mark or "〇" in mark or "○" in mark:
            notes.append("指定記号 " + mark)
        num = r["number"]
        items.append({
            "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
            "volume_index": None,
            "entity_key": f"ext:{holder or '所蔵者不明'}:{title}:作者不詳:0",
            "designation": designation, "title": title, "volume_or_part": None, "artist": None,
            "era": era or None, "holder": holder, "gallery": None,
            "start_date": s, "end_date": e, "date_overridden_by_note": overridden,
            "scene_note": None, "raw_note": " / ".join(notes) or None,
            "list_number": int(num) if num.isdigit() else num,
        })
    return items, len(rows), excluded


# ---------- 一覧ページ ----------

def fetch(url: str) -> str:
    res = common_http.get(url)
    res.raise_for_status()
    return res.text


def clean_html(s: str) -> str:
    s = re.sub(r"<br\s*/?>", " ", s)
    return re.sub(r"\s+", " ", H.unescape(re.sub(r"<[^>]+>", "", s))).strip()


def year_urls(base_html: str) -> list[str]:
    opts = re.findall(r'<option value="(\?f=\d{8}&amp;t=\d{8}&amp;p=1)"', base_html)
    return [PAST_URL + H.unescape(o) for o in dict.fromkeys(opts)]


def page_urls(url: str, html: str) -> list[str]:
    block = re.search(r'<div class="pagging">(.*?)</div>', html, re.S)
    nums = [int(p) for p in re.findall(r"p=(\d+)", block.group(1))] if block else []
    top = max(nums, default=1)
    return [re.sub(r"p=\d+$", f"p={p}", url) for p in range(1, top + 1)]


def cards_of(html: str, page_url: str) -> list[dict]:
    i, j = html.find("<article"), html.find("</article>")
    body = html[i:j] if i >= 0 and j > i else html
    cards = []
    for part in body.split("<h4>")[1:]:
        head, _, block = part.partition("</h4>")
        block = block.split("<h4>")[0]
        m = re.search(r"<dt>\s*期間[：:]?\s*</dt>\s*<dd>(.*?)</dd>", block, re.S)
        if not m:
            continue
        links = [(urljoin(page_url, H.unescape(href)), clean_html(label))
                 for href, label in re.findall(r'<a [^>]*?href="([^"]+)"[^>]*>(.*?)</a>', block, re.S)]
        detail = next((u for u, lab in links if "詳細ページ" in lab), None)
        cards.append({"title": clean_html(head), "period": clean_html(m.group(1)),
                      "links": links, "detail": detail})
    return cards


def card_dates(period: str):
    m = DATE_RANGE.search(unicodedata.normalize("NFKC", period))
    if not m:
        return None
    y1, m1, d1 = int(m[1]), int(m[2]), int(m[3])
    m2, d2 = int(m[5] or m[2]), int(m[6])
    y2 = int(m[4]) if m[4] else y1 + (1 if (m2, d2) < (m1, d1) else 0)
    return dt.date(y1, m1, d1), dt.date(y2, m2, d2)


def list_pdf_of(links) -> str | None:
    for url, label in links:
        if url.lower().endswith(".pdf") and LIST_LABEL.search(label) and not LIST_EXCLUDE.search(label):
            return url
    return None


# ---------- 保存済みデータ ----------

def load_existing() -> list[tuple[Path, dict]]:
    out = []
    for p in sorted(DATA_DIR.glob("*.json")):
        out.append((p, json.loads(p.read_text(encoding="utf-8"))))
    return out


def is_ours(rec: dict) -> bool:
    return (rec.get("list_status") or "").startswith(AUTO_MARK)


def find_record(existing, start, end, pdf_url):
    for p, rec in existing:
        if rec.get("default_start_date") == start.isoformat() and rec.get("default_end_date") == end.isoformat():
            return p, rec
        if pdf_url and rec.get("list_source_url") == pdf_url:
            return p, rec
    return None, None


def stem_of(url: str | None, fallback: str) -> str:
    if not url:
        return fallback
    name = Path(url.split("?")[0]).stem
    name = re.sub(r"[^A-Za-z0-9_-]", "", name)
    return name or fallback


# ---------- メイン ----------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", help="対象の年度の開始年（例: 2022,2024）。省略時は一覧にある全年度")
    ap.add_argument("--out-dir", type=Path, default=DATA_DIR)
    ap.add_argument("--ignore-existing", action="store_true", help="検証用: 収録済みの判定を行わない")
    args = ap.parse_args()
    today = dt.datetime.now(JST).date()
    now = dt.datetime.now(JST).isoformat(timespec="seconds")
    args.out_dir.mkdir(parents=True, exist_ok=True)

    base = fetch(PAST_URL)
    urls = year_urls(base) or [PAST_URL]
    if args.years:
        keep = set(args.years.split(","))
        urls = [u for u in urls if re.search(r"f=(\d{4})", u)[1] in keep]

    cards = []
    for url in urls:
        html = fetch(url)
        for pu in page_urls(url, html)[1:]:
            html += fetch(pu)  # 年度内の追加ページ
        cards += cards_of(html, url)
    print(f"一覧: {len(urls)} 年度、{len(cards)} 件の展覧会")

    existing = [] if args.ignore_existing else load_existing()
    seen = set()
    for c in cards:
        dates = card_dates(c["period"])
        if not dates:
            print(f"会期が読めません（未収録）: {c['title']} / {c['period']}")
            continue
        start, end = dates
        if (c["title"], start) in seen:
            continue
        seen.add((c["title"], start))
        pdf_url = list_pdf_of(c["links"])
        path, rec = find_record(existing, start, end, pdf_url)
        if rec and not (is_ours(rec) and end >= today):
            print(f"収録済み（触らない）: {c['title']} {start}〜{end} → {path.name}")
            continue
        detail_html = None
        if not pdf_url and c["detail"]:
            detail_html = fetch(c["detail"])
            pdf_url = list_pdf_of([(urljoin(c["detail"], H.unescape(h)), clean_html(l))
                                   for h, l in re.findall(r'<a [^>]*?href="([^"]+)"[^>]*>(.*?)</a>', detail_html, re.S)])
            if pdf_url:
                path, rec = find_record(existing, start, end, pdf_url)
                if rec and not (is_ours(rec) and end >= today):
                    print(f"収録済み（触らない）: {c['title']} → {path.name}")
                    continue
        if not pdf_url:
            print(f"出品目録なし（未収録）: {c['title']} {start}〜{end}")
            continue
        res = common_http.get(pdf_url, referer=c["detail"] or c["links"][0][0])
        res.raise_for_status()
        try:
            items, total, excluded = parse_list(res.content, start, end)
        except ParseError as e:
            print(f"読み取り不可（未収録）: {c['title']} {start}〜{end} / {pdf_url} : {e}")
            continue
        if not items:
            print(f"収録する作品なし（未収録）: {c['title']} {start}〜{end}")
            continue
        if path is None:
            name = f"{start:%Y%m}_{stem_of(c['detail'], stem_of(pdf_url, 'list'))}"
            path = args.out_dir / f"{name}.json"
            n = 2
            while path.exists():
                path = args.out_dir / f"{name}_{n}.json"
                n += 1
        excl = "、".join(excluded)
        record = {
            "schema_version": "1.0.0", "institution_code": "nagano", "venue": VENUE,
            "exhibition_title": c["title"], "is_special": "所蔵品展" not in c["title"],
            "default_start_date": start.isoformat(), "default_end_date": end.isoformat(),
            "source_url": c["detail"] or PAST_URL,
            "list_source_url": pdf_url,
            "list_status": f"{AUTO_MARK}出品目録（PDF のテキスト層を座標で分割）を取得。全{total}件中、"
                           f"明治以降・時代不明の{len(excluded)}件を除き{len(items)}件を収録",
            "archived_from_wayback": False, "scraped_at": now,
            "status_note": (f"除外: {excl}。" if excl else "除外なし。") +
                           "前期・後期の表記がある作品は、その期間を開始日・終了日に入れた。",
            "items": items,
        }
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"保存: {path.name} {c['title']} 全{total}件 → {len(items)}件（除外 {len(excluded)}）")
        if rec is None:
            existing.append((path, record))
    return 0


if __name__ == "__main__":
    sys.exit(main())
