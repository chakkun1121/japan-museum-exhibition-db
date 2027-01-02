#!/usr/bin/env python3
"""群馬県立近代美術館（gunma）の「コレクション展示」の出品目録（作品リスト PDF）を data/gunma/exhibitions/ に保存する。

使い方: python3 scripts/gunma/scrape_gunma_collection.py

- 「展示」一覧（現在・予定）と「過去の展示」一覧（rel=next で全ページ）から、タイトルが「コレクション展示」で
  始まる展示を集める。特別展・特別展示・企画展は対象外。
- 各展示のページにある作品リスト（「目録」「リスト」を含む PDF）を読む。PDF は一時ディレクトリで処理し、保存しない。
- 既存ファイルの source_url / list_source_url（展示ページ・目録 PDF）と一致するものには触らない（手作業の収録分を守る）。
  このスクリプトが作ったファイルは、会期が終わっていれば再取得しない。会期中・会期前は更新してよい。
- 表の列は見出し語の座標で分ける。見出しが読めない、番号が 1 から連番にならない、作品名・時代が
  取れない作品が多すぎる場合は、その PDF は書き出さず警告だけ出す。
- 明治以降（時代の欄が 1868 年以降・明治以降の語・19世紀以降の世紀表記）の作品は除外する。
  時代が確認できない作品は入れない。解説文・画像・PDF 本体は保存しない。
- サイトが 403・429・5xx を返したら、そこで取得をやめる（回避・リトライはしない）。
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

BASE = "https://mmag.pref.gunma.jp"
CURRENT_URL = f"{BASE}/exhibition"  # 現在・予定の展示
PAST_URL = f"{BASE}/exhibition-cat/end"  # 過去の展示（rel=next で次ページ）
OUT_DIR = ROOT / "data" / "gunma" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
HOLDER = "群馬県立近代美術館"
HOLDER_COLL = "群馬県立近代美術館・戸方庵井上コレクション"
START_YEAR = 2022  # この年以降の展示だけ見る（収録の開始年。手作業の既存データは 2024 年の特別展のみ）
TITLE_PREFIX = "コレクション展示"
DESIG = {"国宝": "national-treasure", "重要文化財": "important-cultural-property",
         "重要美術品": "important-art-object", "重文": "important-cultural-property"}
LIST_PDF_NAME = re.compile(r"目録|リスト|list", re.I)
MODERN = re.compile(r"(明治|大正|昭和|平成|令和|近代|現代)|[明大昭平令][0-9元]")  # 「昭45」等の略記も含む
YEAR_ANY = re.compile(r"(1[89]\d\d|20\d\d)")  # 「（1947-50）年頃」「1965-75」等の西暦
CENTURY = re.compile(r"(\d{1,2})(?:[〜～-]\d{1,2})?世紀")  # 「19世紀」「18〜19世紀」等。始まりの世紀で判定する
KANJI = re.compile(r"[\u3400-\u9fff々〇]")
ENTRY = re.compile(r'<a href="(https://mmag\.pref\.gunma\.jp/exhibition/exhibition-\d+)" class="exhibition-item">(.*?)</a>', re.S)
NEXT = re.compile(r'<link rel="next" href="([^"]+)"')
WORD = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="[\d.]+" yMax="[\d.]+">(.*?)</word>')
FOOTER = ("作品保護", "次回予告", "群馬県立近代美術館")  # 表の下に続く注記の目印
DATE = re.compile(r"(?:(\d{4})年)?\s*(\d{1,2})月\s*(\d{1,2})日")


class Skip(Exception):
    """この展示（PDF）は書き出さない。理由は警告に出す。"""


class Stop(Exception):
    """サイトが 403・429・5xx を返した。以降のアクセスをやめる。"""


# ---------- HTTP ----------

def get_text(url: str) -> str:
    try:
        res = common_http.get(url)
    except common_http.Forbidden as e:
        raise Stop(str(e)) from e
    if res.status_code in (403, 429) or res.status_code >= 500:
        raise Stop(f"HTTP {res.status_code}: {url}")
    res.raise_for_status()
    return res.text


def get_pdf(url: str) -> bytes:
    try:
        return common_http.fetch_bytes(url, accept=common_http.PDF_ACCEPT)
    except common_http.Forbidden as e:
        raise Stop(str(e)) from e
    except Exception as e:  # urllib の HTTPError（5xx など）
        code = getattr(e, "code", None)
        if code in (403, 429) or (code is not None and code >= 500):
            raise Stop(f"HTTP {code}: {url}") from e
        raise


def ascii_url(url: str) -> str:
    """日本語を含む URL を送れる形（パーセントエンコード）にする。記録には読める形を使う。"""
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.quote(urllib.parse.unquote(parts.path), safe="/%")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def clean(s: str) -> str:
    s = html.unescape(re.sub(r"<[^>]+>", "", s))
    return re.sub(r"[ \u3000\s]+", " ", s).strip()


# ---------- 一覧 ----------

def list_entries(url: str) -> list[dict]:
    """一覧ページを（rel=next で）全部読み、展示の一覧を返す。"""
    out: list[dict] = []
    seen_pages: set[str] = set()
    while url and url not in seen_pages and len(seen_pages) < 30:
        seen_pages.add(url)
        body = get_text(url)
        for page_url, inner in ENTRY.findall(body):
            title = clean(re.search(r'<h3[^>]*>(.*?)</h3>', inner, re.S)[1]) if re.search(r'<h3[^>]*>', inner) else ""
            date = clean(re.search(r'<p class="date">(.*?)</p>', inner, re.S)[1]) if '<p class="date">' in inner else ""
            out.append({"url": page_url, "title": title, "date": date})
        m = NEXT.search(body)
        url = urllib.parse.urljoin(url, m[1]) if m else ""
    return out


def period_of(date_text: str) -> tuple[str, str] | None:
    """「2026年9月19日（土）から10月12日（月・祝）」のような表記から全体の会期を取る。年は直前の年を引き継ぐ。"""
    s = unicodedata.normalize("NFKC", date_text)
    found = []
    year = None
    for y, mo, d in DATE.findall(s):
        year = int(y) if y else year
        if year is None:
            return None
        found.append(dt.date(year, int(mo), int(d)))
    if not found:
        return None
    return min(found).isoformat(), max(found).isoformat()


# ---------- 作品リスト PDF ----------

def pages_of(pdf: bytes) -> list[list[tuple[float, float, str]]]:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        out = subprocess.run(["pdftotext", "-bbox", str(path), "-"], check=True,
                             capture_output=True, text=True).stdout
    return [[(float(x), float(y), html.unescape(w)) for x, y, w in WORD.findall(p)]
            for p in out.split("<page ")[1:]]


LABELS = {  # 見出し語 → 列の名前（版式によって語が違うので、ここで読み替える）
    "no": ("№", "No.", "番号"), "desig": ("［指定］", "[指定]"), "kiln": ("作者名", "作家名"),
    "title": ("作品名",), "era": ("制作年",), "tech": ("技法材質・形状", "技法材質", "材質技法"),
    "size": ("寸法", "法量"), "note": ("備考",), "holder": ("所蔵",), "period": ("展示期間",),
}


def columns_of(words) -> dict[str, float] | None:
    """見出し行（「作品名」の行）の語の左端。見出しが無いページは None（前のページの列を使う）。"""
    titles = [y for x, y, w in words if w == "作品名"]
    if not titles:
        return None
    hy = titles[0]
    zone = [(x, y, w) for x, y, w in words if abs(y - hy) <= 14]
    cols = {}
    for key, names in LABELS.items():
        hits = [x for x, _, w in zone if w in names]
        if hits:
            cols[key] = min(hits)
    if any(k not in cols for k in ("no", "kiln", "title", "era")):
        raise Skip(f"列見出しが揃っていません: {sorted(cols)}")
    return cols


def lines_of(ws) -> list[str]:
    """語を行ごとにまとめ、行の中は左から順に連結する。"""
    groups: list[list] = []
    for x, y, w in sorted(ws, key=lambda t: (t[1], t[0])):
        if groups and y - groups[-1][0] <= 2:
            groups[-1][1].append((x, w))
        else:
            groups.append([y, [(x, w)]])
    return ["".join(w for _, w in sorted(g, key=lambda t: t[0])) for _, g in groups]


def ja(ws) -> str:
    """漢字を含む行だけを連結する（読み仮名・英語の行を除く）。"""
    return "".join(line for line in lines_of(ws) if KANJI.search(line))


def col(ws, lo: float, hi: float):
    return [t for t in ws if lo <= t[0] < hi]


def row_of(n: int, ws, c: dict[str, float]) -> dict:
    """列の左端から次の列の左端までを、その列の欄とする（列の並び順に依らない）。"""
    order = sorted(c.items(), key=lambda kv: kv[1])
    bounds = {}
    for i, (key, x) in enumerate(order):
        hi = order[i + 1][1] - 5 if i + 1 < len(order) else 10_000
        bounds[key] = (x - 5, hi)
    text = {k: ja(col(ws, lo, hi)) for k, (lo, hi) in bounds.items() if k != "no"}
    return {
        "n": n,
        "kiln": text.get("kiln", ""),
        "title": text.get("title", ""),
        "era": text.get("era", ""),
        "desig": text.get("desig", ""),
        "holder": text.get("holder", ""),
        "note": text.get("note", ""),
        "all": "".join(w for _, _, w in ws),
    }


def rows_of(pdf: bytes) -> tuple[list[dict], str]:
    """作品の行と、PDF 全体の注記（「すべて戸方庵井上コレクション」など）を返す。"""
    rows: list[dict] = []
    cols = None
    text_all: list[str] = []
    for page in pages_of(pdf):
        cols = columns_of(page) or cols
        if cols is None:
            raise Skip("列見出しが読めません")
        text_all.append("".join(w for _, _, w in page))
        hy = min((y for x, y, w in page if w in ("作品名",)), default=0)
        anchors = sorted((y, int(w)) for x, y, w in page
                         if w.isdigit() and y > hy + 5 and cols["no"] - 6 <= x < cols["kiln"] - 5)
        # 表の下の注記（「＊作品保護のため…」「【次回予告】」など）に行の範囲を広げない
        foot = [y for x, y, w in page if y > hy + 5 and any(k in w for k in FOOTER)]
        foot_y = min(foot) - 2 if foot else 10_000
        for i, (ay, n) in enumerate(anchors):
            end = anchors[i + 1][0] - 5 if i + 1 < len(anchors) else min(ay + 80, foot_y)
            ws = [t for t in page if ay - 5 <= t[1] < end]
            rows.append(row_of(n, ws, cols))
    numbers = [r["n"] for r in rows]
    if not numbers or numbers != list(range(1, len(numbers) + 1)):
        raise Skip(f"番号が 1 から連番になりません: {numbers[:30]}…")
    return rows, "".join(text_all)


def designation_of(text: str) -> str | None:
    """国の指定（国宝・重要文化財・重要美術品）だけを返す。県・市の指定は対象外（null）。"""
    if any(k in text for k in ("県指定", "市指定", "町指定", "村指定")):
        return None
    return next((v for k, v in DESIG.items() if k in text), None)


def era_is_modern(era: str) -> bool:
    if MODERN.search(era):
        return True
    if any(int(y) >= 1868 for y in YEAR_ANY.findall(era)):
        return True
    c = CENTURY.search(era)  # 「19世紀」「18〜19世紀」は始まりの世紀で見る（18世紀から始まるものは残す）
    return bool(c and int(c[1]) >= 19)


def items_of(rows: list[dict], page_text: str, start: str, end: str) -> tuple[list[dict], int, int]:
    all_coll = "戸方庵井上コレクション" in page_text
    items, excluded, missing = [], 0, []
    for r in rows:
        n = r["n"]
        if era_is_modern(r["era"]) and not is_copy(r["title"]):
            excluded += 1
            continue
        if not r["era"]:
            missing.append(n)
            print(f"  warn: No.{n} {r['title']}: 時代が読めないため除外")
            continue
        if not r["title"]:
            raise Skip(f"No.{n}: 作品名が読めません")
        if "戸方庵" in r["holder"] or all_coll or "戸方庵" in r["note"] or "戸方庵" in r["all"]:
            holder = HOLDER_COLL
        elif r["holder"] and r["holder"] != HOLDER:
            holder = r["holder"]  # 所蔵の欄がある版式で、他の所蔵者（借用品など）
        else:
            holder = HOLDER
        title = re.sub(r"[［\[][^］\]]*[］\]]", "", r["title"]).strip()  # 「［重要美術品］」は指定として扱う
        bracket = " ".join(re.findall(r"[［\[]([^］\]]*)[］\]]", r["title"]))
        designation = designation_of(r["desig"] + " " + r["note"] + " " + bracket)
        note = [f"目録No.{n}"]
        if r["note"]:
            note.append(f"備考：{r['note']}")
        if r["desig"]:
            note.append(f"指定：{r['desig']}")
        if r["kiln"]:
            note.append(f"作者：{r['kiln']}")
        artist = r["kiln"] or None
        if "不詳" in r["era"]:  # 時代が確認できない作品は入れない
            continue
        items.append({
            "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
            "volume_index": None,
            "entity_key": f"ext:{holder}:{title}:{artist or '作者不詳'}:0",
            "designation": designation, "title": title, "volume_or_part": None, "artist": artist,
            "era": r["era"], "holder": holder, "gallery": None, "start_date": start,
            "end_date": end, "date_overridden_by_note": False, "scene_note": None,
            "raw_note": "／".join(note), "list_number": n,
        })
    if len(missing) * 10 > len(rows):  # 1割を超えて時代が取れないなら読み取りが怪しい
        raise Skip(f"時代が取れない作品が多すぎます: {missing}")
    # 同じ作者・作品名の別作品（同じ題で複数点）が同じ entity_key になると配信側で1件に統合されてしまうので、
    # 作品名に (1)(2) を添えて区別する
    keys = [i["entity_key"] for i in items]
    dup = {k for k in keys if keys.count(k) > 1}
    if dup:
        print(f"  warn: 同じ entity_key が重複（作品名に連番を添えて区別）: {sorted(dup)[:5]}")
    order: dict[str, int] = {}
    for it in items:
            if it["entity_key"] in dup:
                k = it["entity_key"]
                order[k] = order.get(k, 0) + 1
                h, t, rest = k[4:].split(":", 2)
                it["entity_key"] = f"ext:{h}:{t}({order[k]}):{rest}"
    return items, excluded, len(missing)


# ---------- 既存データ・保存 ----------

def known_sources() -> dict[str, dict]:
    """既存ファイルの source_url / list_source_url → (ファイル情報) の対応。"""
    known: dict[str, dict] = {}
    for f in OUT_DIR.glob("*.json"):
        d = json.loads(f.read_text(encoding="utf-8"))
        info = {"file": f, "start": d.get("default_start_date"), "end": d.get("default_end_date"),
                "title": d.get("exhibition_title"), "ours": "_collection-" in f.stem}
        for key in ("source_url", "list_source_url"):
            if d.get(key):
                known[d[key]] = info
    return known


def pdf_links(page_url: str, body: str) -> list[tuple[str, str]]:
    """展示ページの PDF リンク（URL, リンク文字列）のうち、作品リストらしいもの。"""
    out = []
    for href, label in re.findall(r'<a[^>]*href="([^"]+\.pdf)"[^>]*>(.*?)</a>', body, re.S):
        url = urllib.parse.urljoin(page_url, html.unescape(href))
        text = clean(label)
        if LIST_PDF_NAME.search(text) or LIST_PDF_NAME.search(urllib.parse.unquote(url)):
            out.append((url, text))
    return out


def gallery_of(label: str, url: str) -> str | None:
    m = re.search(r"展示室\s*(\d+)", unicodedata.normalize("NFKC", label + urllib.parse.unquote(url)))
    return f"展示室{m[1]}" if m else None


def write_record(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    known = known_sources()
    today = dt.date.today()
    entries: dict[str, dict] = {}
    try:
        for e in list_entries(CURRENT_URL) + list_entries(PAST_URL):
            if e["title"].startswith(TITLE_PREFIX):
                entries.setdefault(e["url"], e)
    except Stop as s:
        print(f"中断: {s}")
        return 1
    print(f"コレクション展示 {len(entries)} 件を一覧から取得")
    wrote = 0
    try:
        for page_url, e in sorted(entries.items()):
            per = period_of(e["date"])
            if not per:
                print(f"{page_url}: 会期が読めません（{e['date']}）。スキップ")
                continue
            start, end = per
            if int(start[:4]) < START_YEAR:
                continue
            prev = known.get(page_url)
            if prev and prev["ours"] and prev["end"] and prev["end"] < today.isoformat():
                continue  # 会期が終わった自分の取得分は再取得しない
            body = get_text(page_url)
            links = pdf_links(page_url, body)
            if not links:
                print(f"{page_url}: 作品リスト PDF がありません（{e['title']}）")
                continue
            for k, (pdf_url, label) in enumerate(links, 1):
                if pdf_url in known:  # 手作業の収録分、または作成済みの分には触らない
                    print(f"{page_url}: 目録 PDF は収録済み（{known[pdf_url]['file'].name}）。触りません")
                    continue
                try:
                    pdf = get_pdf(ascii_url(pdf_url))
                    rows, page_text = rows_of(pdf)
                    items, excluded, missing = items_of(rows, page_text, start, end)
                except Skip as s:
                    print(f"{page_url}: 警告・書き出しません: {s}")
                    continue
                if not items:
                    print(f"{page_url}: 明治以前の作品がありません。書き出しません")
                    continue
                slug = re.search(r"exhibition-(\d+)", page_url)[1]
                suffix = f"-{k}" if len(links) > 1 else ""
                out = OUT_DIR / f"{start[:4]}{start[5:7]}_collection-{slug}{suffix}.json"
                record = {
                    "schema_version": "1.0.0", "institution_code": "gunma", "venue": HOLDER,
                    "exhibition_title": clean(e["title"]), "is_special": False,
                    "default_start_date": start, "default_end_date": end,
                    "source_url": page_url, "list_source_url": pdf_url, "archived_from_wayback": False,
                    "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"),
                    "status_note": f"作品リストの欄名: {label}",
                    "items": items,
                }
                for it in items:
                    it["gallery"] = gallery_of(label, pdf_url)
                if out.exists():
                    print(f"{out.name}: 既にあるため触りません")
                    continue
                write_record(out, record)
                print(f"wrote {out} ({len(items)} items, 明治以降で除外 {excluded}, 時代不明 {missing})")
                wrote += 1
    except Stop as s:
        print(f"中断（サイトが拒否）: {s}。ここまでに書いたファイルは残します")
        print(f"新規 {wrote} 件")
        return 1
    print(f"新規 {wrote} 件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
