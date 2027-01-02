#!/usr/bin/env python3
"""奈良文化財研究所 飛鳥資料館の特別展・企画展の展示品目録（PDF）を data/nabunken/exhibitions/ に保存する。

使い方: python3 scripts/nabunken/scrape_nabunken.py

- 「過去の展示一覧」ページ（pastexhibition.html）から展覧会の詳細ページを集める。写真コンテストは除く。
- 詳細ページのリンクのうち、文字「展示品目録」または file 名に目録（mokuroku）を含む PDF だけを目録として読む。
  チラシ・ワークシート・展示期間表は読まない。目録が無い展覧会は何もしない（件数だけ表示）。
- 既存ファイルの source_url / list_source_url と一致するものには触らない（手作業で収録した分を守る）。
- 目録 PDF は一時ディレクトリで処理し、保存しない。解説文・画像も保存しない。
- 表の列は見出し語（名称・時代・員数・所蔵）の座標で分ける。見出しが読めない、時代が読めない作品が
  1割を超える、などの場合はその展覧会を書き出さず警告だけ出す。
- 時代が空の作品（確認できない作品）は入れず、警告に出す。明治以降の時代の作品は除外する。
依存: 標準ライブラリと pdftotext（poppler-utils）。OCR や LLM は使わない。
"""

from __future__ import annotations

import datetime as dt
import html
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

BASE = "https://www.nabunken.go.jp/asuka/"
LIST_URL = BASE + "kikaku/pastexhibition.html"  # 過去の展示一覧（今年度の予定も含む）
OUT_DIR = ROOT / "data" / "nabunken" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
VENUE = "奈良文化財研究所 飛鳥資料館"
INSTITUTION = "奈良文化財研究所"  # 目録の所蔵欄。当館蔵と同じ扱いにする
DESIG = {"国宝": "national-treasure", "重要文化財": "important-cultural-property",
         "重要美術品": "important-art-object"}
ERA_BASE = {"令和": 2018, "平成": 1988, "昭和": 1925}
MODERN = re.compile(r"(明治|大正|昭和|平成|令和|近代|現代|20世紀)")  # 時代の始まりが明治以降
JAPANESE = re.compile(r"[\u3000-\u30ff\u3400-\u9fff\uff00-\uffef]")  # 英語行（ASCII 中心）を除く
WORD = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="[\d.]+" yMax="[\d.]+">(.*?)</word>')
LIST_ENTRY = re.compile(
    r'<dd class="season">(.*?)</dd>\s*<dd class="title"><a href="([^"]+)"[^>]*>(.*?)</a></dd>', re.S)
PDF_LINK = re.compile(r'<a\s[^>]*?href="([^"]+\.pdf)"[^>]*>(.*?)</a>', re.S | re.I)


class Skip(Exception):
    """この展覧会は書き出さない（読み取りに自信が持てない）。理由は警告に出す。"""


def clean(s: str) -> str:
    s = html.unescape(re.sub(r"<[^>]+>", "", s))
    return re.sub(r"\s+", " ", s).strip()


def known_sources() -> set[str]:
    known: set[str] = set()
    for f in OUT_DIR.glob("*.json"):
        d = json.loads(f.read_text(encoding="utf-8"))
        known.add(d.get("source_url") or "")
        known.add(d.get("list_source_url") or "")
    return known


def is_list_pdf(href: str, text: str) -> bool:
    name = urllib.parse.unquote(href)
    return "展示品目録" in text or "目録" in name or "mokuroku" in name.lower()


# ---------- 日付 ----------

def year_of(era: str | None, y: str) -> int:
    n = 1 if y == "元" else int(y)
    if era is None:
        if n < 1000:
            raise Skip(f"西暦・元号が読めません: {y}")
        return n
    return ERA_BASE[era] + n


def dates_of(page_text: str) -> tuple[dt.date, dt.date]:
    s = unicodedata.normalize("NFKC", page_text)
    s = re.sub(r"[（(][^）)]{0,6}[）)]", "", s)  # 曜日・休館日の注記（金）（月・祝）など
    pat = re.compile(
        r"(令和|平成|昭和)?\s*(\d+|元)年\s*(\d{1,2})月\s*(\d{1,2})日\s*(?:～|〜|~|-|－)\s*"
        r"(?:(令和|平成|昭和)?\s*(\d+|元)年\s*)?(\d{1,2})月\s*(\d{1,2})日")
    m = pat.search(s)
    if not m:
        raise Skip(f"会期が読めません: {s[:80]}")
    era1, y1, mo1, d1, era2, y2, mo2, d2 = m.groups()
    start = dt.date(year_of(era1 or None, y1), int(mo1), int(d1))
    ey = year_of(era2 or era1 or None, y2) if y2 else start.year
    end = dt.date(ey, int(mo2), int(d2))
    if not y2 and end < start:  # 年を跨ぐ会期（年の省略）
        end = dt.date(ey + 1, int(mo2), int(d2))
    return start, end


# ---------- 目録 PDF ----------

def words_of(pdf: bytes) -> list[list[tuple[float, float, str]]]:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        out = subprocess.run(["pdftotext", "-bbox", str(path), "-"], check=True,
                             capture_output=True, text=True).stdout
    return [[(float(x), float(y), html.unescape(w)) for x, y, w in WORD.findall(p)]
            for p in out.split("<page ")[1:]]


def header_of(page) -> dict[str, float] | None:
    """見出し行の左端の x。レイアウトA（名称・時代・員数・所蔵）かB（No.・資料名・年代・所蔵・資料群）。"""
    for _, y, w in page:
        if w not in ("名称", "資料名"):
            continue
        zone = [(x, w2) for x, y2, w2 in page if abs(y2 - y) <= 3]
        cols = {}
        labels = {"name": ("名称", "資料名"), "era": ("時代", "年代"), "count": ("員数",),
                  "holder": ("所蔵", "所蔵・資料群"), "no": ("No.",)}
        for key, names in labels.items():
            hits = [x for x, w2 in zone if w2 in names]
            if hits:
                cols[key] = min(hits)
        if "count" in cols and all(k in cols for k in ("name", "era", "holder")):
            cols["layout"] = "A"
            return cols
        if "no" in cols and all(k in cols for k in ("name", "era", "holder")):
            cols["layout"] = "B"
            return cols
    return None


def lines_join(ws, sep: str = "") -> str:
    """語を行ごとにまとめ（上から）、行の中は左から連結する。"""
    groups: list[list] = []
    for x, y, w in sorted(ws, key=lambda t: (t[1], t[0])):
        if groups and y - groups[-1][0] <= 2:
            groups[-1][1].append((x, w))
        else:
            groups.append([y, [(x, w)]])
    return sep.join("".join(w for _, w in sorted(g, key=lambda t: t[0])) for _, g in groups)


def rows_of(pdf: bytes) -> tuple[list[dict], dict[int, tuple[str, str]] | None]:
    """目録の行と、（レイアウトBのみ）各期の展示期間 {期: (開始 M/D, 終了 M/D)}。"""
    rows: list[dict] = []
    cols = None
    periods: dict[int, tuple[str, str]] | None = None
    for page in words_of(pdf):
        cols = header_of(page) or cols
        if cols is None:
            raise Skip("列見出し（名称・時代・員数・所蔵 / 資料名・年代・所蔵・資料群）が読めません")
        if cols["layout"] == "B":
            found = _periods_of(page) or periods
            if not found:
                raise Skip("各期の展示期間が読めません")
            periods = found
            rows += _rows_b(page, cols, found)
        else:
            rows += _rows_a(page, cols)
    if not rows:
        raise Skip("作品の行が 1 つも読めません")
    if periods:
        periods = {p: (s, e) for p, (s, e, _) in periods.items()}
    empty = [r["name"] for r in rows if not r["name"]]
    if empty:
        raise Skip(f"作品名が読めない行があります: {empty[:5]}")
    return rows, periods


def _rows_a(page, c) -> list[dict]:
    """員数（作品ごとに 1 つ）を行の目印にする表。"""
    hy = min((y for _, y, w in page if w == "名称"), default=0)
    ja = [t for t in page if JAPANESE.search(t[2])]
    counts = sorted((y, w) for x, y, w in page
                    if re.match(r"^\d+\S*$", w) and JAPANESE.search(w)
                    and c["count"] - 10 <= x < c["holder"] - 10 and y > hy + 5)
    out, prev = [], hy + 5
    for cy, cw in counts:
        block = [t for t in page if prev < t[1] <= cy + 10]
        prev = cy + 5
        out.append(_row_a(block, c, cw))
    leftover = [t for t in ja if t[1] > prev + 10 and t[1] > hy + 5 and t[0] >= c["name"] - 5]
    if leftover:
        raise Skip(f"員数の無い行があります: {lines_join(leftover, ' / ')[:80]}")
    return out


def _row_a(block, c, count_text: str) -> dict:
    name_hi = c["name"] + 250  # 名称の欄（指定の欄の手前まで）
    # 「※」で始まる行は備考（展示時期の注記など）。その高さの語は列の読みから外す
    note_ys = [y for x, y, w in block if w.startswith("※")]
    notes = [t for t in block if any(abs(t[1] - ny) <= 2 for ny in note_ys) and t[0] < c["count"] - 10]
    body = [t for t in block if not any(abs(t[1] - ny) <= 2 for ny in note_ys)]

    def col(lo, hi):
        return [t for t in body if lo <= t[0] < hi and JAPANESE.search(t[2])]
    return {
        "name": lines_join(col(c["name"] - 5, name_hi)),
        "desig": "".join(w for _, _, w in col(name_hi, c["era"] - 5)),
        "era": lines_join(col(c["era"] - 5, c["count"] - 5), sep="・"),
        "count": count_text.strip(),
        "holder": lines_join(col(c["holder"] - 5, 10_000)),
        "note": lines_join([t for t in notes if JAPANESE.search(t[2]) or t[2].startswith("※")]),
        "marks": None,
        "no": None,
    }


def _periods_of(page) -> dict[int, tuple[str, str, float]] | None:
    """レイアウトB の見出し上の「１期」…と、その下の「4/14-4/26」形式の期間を結ぶ。"""
    heads = {}
    for x, y, w in page:
        m = re.match(r"^([１２３４1-4])期$", w)
        if m:
            heads[{"１": 1, "２": 2, "３": 3, "４": 4}.get(m[1], None) or int(m[1])] = (x, y)
    dates = [(x, y, w) for x, y, w in page if re.match(r"^\d{1,2}/\d{1,2}-\d{1,2}/\d{1,2}$", w)]
    if not heads or not dates:
        return None
    out = {}
    for p, (hx, hy) in heads.items():
        near = min(dates, key=lambda d: abs(d[0] - hx) + abs(d[1] - hy) * 0.1)
        s, e = near[2].split("-")
        out[p] = (s, e, hx)
    return out


def _rows_b(page, c, found) -> list[dict]:
    """No. を目印にする表（展示構成・資料名・年代・所蔵・資料群・各期の〇）。"""
    hy = min((y for _, y, w in page if w == "資料名"), default=0)
    anchors = sorted((y, w) for x, y, w in page
                     if re.match(r"^\d{1,3}$", w) and c["no"] - 10 <= x < c["name"] - 5 and y > hy + 5)
    marks_words = [(x, y, w) for x, y, w in page if w == "〇"]
    mark_x = min((x for x, _, _ in marks_words), default=10_000)
    out = []
    for ay, aw in anchors:
        block = [t for t in page if ay - 8 < t[1] < ay + 26 and t[0] >= c["name"] - 5]
        name = lines_join([t for t in block if c["name"] - 5 <= t[0] < c["era"] - 5
                           and JAPANESE.search(t[2])])
        era = lines_join([t for t in block if c["era"] - 5 <= t[0] < c["holder"] - 5
                          and JAPANESE.search(t[2])], sep="・")
        holder = lines_join([t for t in block if c["holder"] - 5 <= t[0] < mark_x - 5
                             and JAPANESE.search(t[2])])
        marks = sorted(min(found, key=lambda p: abs(found[p][2] - x)) for x, y, w in block if w == "〇")
        out.append({"name": name, "desig": "", "era": era, "count": "", "holder": holder,
                    "note": "", "marks": marks, "no": int(aw)})
    return out


def items_of(rows: list[dict], start: str, end: str,
             periods: dict[int, tuple[str, str]] | None = None) -> tuple[list[dict], list[str]]:
    items, missing, excluded = [], [], []
    year = dt.date.fromisoformat(start).year
    for r in rows:
        if not r["era"]:
            if re.search(r"復原|復元|複製|レプリカ|模造", r["name"]) and not is_copy(r["name"]):
                excluded.append(r["name"])  # 現代に作られた複製・復元品は明治以降の作品として除外
                continue
            missing.append(r["name"])  # 時代が確認できない作品は入れない
            print(f"  warn: {r['name']}: 時代が空のため除外")
            continue
        if MODERN.match(r["era"]) and not is_copy(r["name"]):
            excluded.append(r["name"])
            continue
        holder_base, inner = re.match(r"^([^（]*)(?:（([^）]*）))?", r["holder"]).groups()
        holder_base = (holder_base or "").strip()
        if not holder_base:
            raise Skip(f"所蔵が読めません: {r['name']}")
        holder = VENUE if holder_base in (INSTITUTION, "当館蔵") else holder_base
        item_start, item_end, overridden, period_note = start, end, False, None
        if r["marks"] is not None:
            if not r["marks"]:
                raise Skip(f"展示期の印が読めません: {r['name']}")
            ps = r["marks"]
            if periods:
                item_start = _date_of(periods[ps[0]][0], year)
                item_end = _date_of(periods[ps[-1]][1], year)
                if item_end < item_start:
                    item_end = _date_of(periods[ps[-1]][1], year + 1)
                item_start, item_end = item_start.isoformat(), item_end.isoformat()
                overridden = (item_start, item_end) != (start, end)
                period_note = "・".join(f"{p}期" for p in ps)
        note = []
        if r["no"] is not None:
            note.append(f"出品番号 番号{r['no']}")
        if period_note:
            note.append(f"展示期 {period_note}")
        if r["count"]:
            note.append("員数：" + r["count"])
        if inner:
            note.append(f"注記：{inner.rstrip('）')}")
        if r["note"]:
            note.append(r["note"])
        if holder_base == "当館蔵" or holder_base == INSTITUTION:
            note.append("所蔵・資料群 当館蔵")
        designation = next((v for k, v in DESIG.items() if k in r["desig"]), None)
        items.append({
            "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
            "volume_index": None, "entity_key": f"ext:{holder}:{r['name']}:作者不詳:0",
            "designation": designation, "title": r["name"], "volume_or_part": None, "artist": None,
            "era": r["era"], "holder": holder, "gallery": None, "start_date": item_start,
            "end_date": item_end, "date_overridden_by_note": overridden, "scene_note": None,
            "raw_note": "／".join(note) or None,
        })
    if len(missing) * 10 > len(rows):  # 1割を超えて時代が取れないなら、読み取りが怪しいので書き出さない
        raise Skip(f"時代が取れない作品が多すぎます: {missing}")
    keys = [i["entity_key"] for i in items]
    dup = sorted({k for k in keys if keys.count(k) > 1})
    if dup:
        print(f"  warn: 同じ entity_key が重複: {dup[:5]}")
    return items, excluded


def _date_of(md: str, year: int) -> dt.date:
    mo, d = md.split("/")
    return dt.date(year, int(mo), int(d))


# ---------- HTTP・展覧会 ----------

def list_entries() -> list[tuple[str, str, str]]:
    """（展示の種別, 展覧会名, 詳細ページの URL）。写真コンテストは除く。"""
    body = common_http.fetch_text(LIST_URL)
    out = []
    for season, href, title in LIST_ENTRY.findall(body):
        if "contest" in href:
            continue
        out.append((clean(season), clean(title), urllib.parse.urljoin(LIST_URL, href)))
    return out


def slug_of(url: str) -> str:
    path = urllib.parse.urlsplit(url).path
    return re.sub(r"\.html$", "", path.replace("/asuka/", "")).strip("/").replace("/", "-")


def main() -> int:
    known = known_sources()
    wrote = 0
    for season, title, page in list_entries():
        if page in known:
            continue
        try:
            body = common_http.fetch_text(page)
            pdfs = [urllib.parse.urljoin(page, h) for h, t in PDF_LINK.findall(body)
                    if is_list_pdf(h, clean(t))]
            if not pdfs:
                continue  # 目録の無い展覧会（チラシのみ・未公開）は対象外
            if pdfs[0] in known:
                continue
            text = clean(body)
            # 会期は「日時」「会期」などの見出しの後から読む（サイドバーの日付を拾わないため）
            at = min((i for i in (text.find(k) for k in ("日時", "会期", "開催期間", "期間")) if i >= 0),
                     default=0)
            start, end = dates_of(text[at:])
            pdf_url = pdfs[0]
            pdf = common_http.fetch_bytes(pdf_url, accept=common_http.PDF_ACCEPT)
            rows, periods = rows_of(pdf)
            items, excluded = items_of(rows, start.isoformat(), end.isoformat(), periods)
        except Skip as s:
            print(f"{page}: 警告・書き出しません: {s}")
            continue
        is_special = "特別展" in season
        tag = "special" if is_special else "planned"
        out = OUT_DIR / f"{start:%Y%m}_{tag}-{slug_of(page)}.json"
        if out.exists():
            print(f"{out.name}: 既にあるため触りません")
            continue
        title_full = f"{season}「{title.strip('「」')}」" if "「" not in title else f"{season}{title}"
        record = {
            "schema_version": "1.0.0", "institution_code": "nabunken", "venue": VENUE,
            "exhibition_title": title_full, "is_special": is_special,
            "default_start_date": start.isoformat(), "default_end_date": end.isoformat(),
            "source_url": page, "list_source_url": pdf_url,
            "list_status": "展示品目録（PDF）から収録。明治以降の作品は除外。",
            "archived_from_wayback": False,
            "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"), "items": items,
        }
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {out} ({len(items)} items, 明治以降で除外 {len(excluded)})")
        wrote += 1
    print(f"新規 {wrote} 件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
