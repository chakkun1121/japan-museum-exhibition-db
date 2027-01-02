#!/usr/bin/env python3
"""永青文庫（eisei）の展覧会の出品リスト（PDF）を data/eisei/exhibitions/ に保存する。

使い方: python3 scripts/eisei/scrape_eisei.py [--out DIR]

- 「展覧会スケジュール」（exhibition.html）と「過去の展覧会」の年別ページ（end_exhibition/YYYY.html）から
  出品リスト PDF（images_exhibition/…/*_list.pdf、英語版は除く）を集める。
- 展覧会名は年別ページの「■ 展覧会名」（マーカー「■」「●」の後）から取る。マーカーが無い版は書き出さない。
- 会期は PDF 1 ページ目の「YYYY年M月D日 ～ M月D日」から取る。前期・後期の別日程があれば注記する。
- 表は見出し語（No.・作品名・時代など）の座標で列を分ける。見出しが読めない、番号が 1 から連番にならない、
  作品名が空、時代が 1 割を超えて取れない場合は、その展覧会は書き出さず警告だけ出す。
- 既存ファイルの source_url（PDF の URL）・会期が一致するものには触らない（手作業の収録分を守る）。
- 明治以降の作品は除外する。時代が確認できない作品は入れない。解説文・画像・PDF 本体は保存しない
  （PDF は一時ディレクトリで処理して捨てる）。
依存: 標準ライブラリと pdftotext（poppler-utils）。OCR や LLM は使わない。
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

BASE = "https://www.eiseibunko.com"
HOLDER = "永青文庫"
START_YEAR = 2016  # 既存データの最初の展覧会に合わせる
OUT_DIR = ROOT / "data" / "eisei" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
PDF_LINK = re.compile(r'href="([^"]*images_exhibition/[^"]*\.pdf)"', re.I)
SKIP_PDF = re.compile(r"English|map|pressrelease|Infectious", re.I)  # 英語版・地図・プレスリリース等は対象外
DATE_RANGE = re.compile(r"(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日[^～〜~\-－–―]{0,12}[～〜~\-－–―]\s*"
                        r"(?:(\d{4})年\s*)?(\d{1,2})月\s*(\d{1,2})日")
PERIOD = re.compile(r"［(前期|後期)］\s*(\d{1,2})月\s*(\d{1,2})日[^～〜~\-－–―]{0,8}[～〜~\-－–―]\s*(\d{1,2})月\s*(\d{1,2})日")
KANJI = re.compile(r"[\u3400-\u9fff々〇]")
DESIG = {"国宝": "national-treasure", "重要文化財": "important-cultural-property",
         "重要美術品": "important-art-object"}
ERA_OK = re.compile(r"(時代|世紀|年\)?|\d{4}|江戸|室町|鎌倉|桃山|平安|奈良|安土|南北朝|戦国|宋|元|明|清|唐)")
MODERN = re.compile(r"(明治|大正|昭和|平成|令和|近代|現代|20世紀)")
WORD = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="[\d.]+" yMax="[\d.]+">(.*?)</word>')
CUT = re.compile(r"会期|Period|前期|後期|※|入館|【")


class Skip(Exception):
    """この展覧会は書き出さない（読み取りに自信が持てない）。理由は警告に出す。"""


def pdf_url(url: str) -> str:
    """日本語・空白を含む URL を送れる形（パーセントエンコード）にする。"""
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.quote(urllib.parse.unquote(parts.path), safe="/%")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def text_of(s: str) -> str:
    s = html.unescape(re.sub(r"<[^>]+>", " ", s)).replace("\u3000", " ")
    return re.sub(r"\s+", " ", s).strip()


# ---------- 展覧会の一覧 ----------

def decode(res: common_http.Response) -> str:
    try:
        return res.content.decode("utf-8")
    except UnicodeDecodeError:
        return res.content.decode("cp932", errors="replace")


def list_pages(today: dt.date) -> list[str]:
    pages = [f"{BASE}/exhibition.html"]
    pages += [f"{BASE}/end_exhibition/{y}.html" for y in range(START_YEAR, today.year + 1)]
    return pages


def candidates(today: dt.date) -> dict[str, str]:
    """PDF の URL → 展覧会名。年別ページの「■ 展覧会名」から取り、無ければ読めないものとして扱う。"""
    found: dict[str, str] = {}
    for page in list_pages(today):
        res = common_http.get(page)
        if res.status_code == 404:
            continue
        res.raise_for_status()
        body = decode(res)
        prev = 0
        for m in PDF_LINK.finditer(body):
            href = html.unescape(m[1])
            if SKIP_PDF.search(href):
                prev = m.end()
                continue
            url = urllib.parse.urljoin(page, href)
            seg = body[prev:m.start()]
            prev = m.end()
            title = ""
            # 出品リストの直前の見出しのうち、展覧会名らしいもの（「主な展示作品」等は除く）を使う
            for mk in reversed(list(re.finditer(r"[■●]", seg))):
                t = re.split(CUT, text_of(seg[mk.end():]))[0].strip().replace(" 「", "「")
                if "展" in t and not re.match(r"主な|展示作品|展示風景", t):
                    title = t
                    break
            found.setdefault(url, title)
    return found


def known_sources() -> tuple[set[str], set[tuple[str, str]]]:
    urls: set[str] = set()
    spans: set[tuple[str, str]] = set()
    for f in OUT_DIR.glob("*.json"):
        d = json.loads(f.read_text(encoding="utf-8"))
        urls.add(pdf_url(d.get("source_url") or ""))
        spans.add((d["default_start_date"], d["default_end_date"]))
    return urls, spans


# ---------- 出品目録 PDF ----------

def pages_of(pdf: bytes) -> list[list[tuple[float, float, str]]]:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        out = subprocess.run(["pdftotext", "-bbox", str(path), "-"], check=True,
                             capture_output=True, text=True).stdout
    return [[(float(x), float(y), html.unescape(w)) for x, y, w in WORD.findall(p)]
            for p in out.split("<page ")[1:]]


def lines_of(ws) -> list[tuple[float, list[tuple[float, str]]]]:
    groups: list[list] = []
    for x, y, w in sorted(ws, key=lambda t: (t[1], t[0])):
        if groups and y - groups[-1][0] <= 2.5:
            groups[-1][1].append((x, w))
        else:
            groups.append([y, [(x, w)]])
    return [(y, sorted(g, key=lambda t: t[0])) for y, g in groups]


def joined(ws) -> str:
    """語を左から連結し、漢字を含む行だけを残す（読み仮名や英語の行を除く）。"""
    return "".join("".join(w for _, w in g) for _, g in lines_of(ws)
                   if KANJI.search("".join(w for _, w in g)))


def period_of(pages) -> tuple[str, str, dict[str, tuple[str, str]]]:
    text = unicodedata.normalize("NFKC", " ".join(w for w in (t[2] for t in pages[0])))
    m = DATE_RANGE.search(text)
    if not m:
        raise Skip("会期（年月日の範囲）が読めません")
    y1, mo1, d1, y2, mo2, d2 = m.groups()
    start = dt.date(int(y1), int(mo1), int(d1))
    end = dt.date(int(y2 or y1), int(mo2), int(d2))
    if end < start:
        raise Skip(f"会期の終わりが始まりより前です: {m[0]}")
    periods = {}
    for kind, a, b, c, d in PERIOD.findall(text):
        periods[kind] = (dt.date(start.year, int(a), int(b)).isoformat(),
                         dt.date(start.year, int(c), int(d)).isoformat())
    return start.isoformat(), end.isoformat(), periods


def columns_of(words) -> tuple[float, list[tuple[str, float]]] | None:
    """見出し行（「作品名」を含む行）の語を、左端の x でまとめた列の一覧を返す。"""
    titles = [y for x, y, w in words if "作品名" in w]
    if not titles:
        return None
    hy = titles[0]
    zone = sorted([(x, y, w) for x, y, w in words if abs(y - hy) <= 4], key=lambda t: t[0])
    labels: list[tuple[str, float]] = []
    for x, y, w in zone:
        if labels and x - labels[-1][2] < 6:  # 隣接する語は同じ見出しの続き
            labels[-1] = (labels[-1][0] + w, labels[-1][1], x + 0.0)
        else:
            labels.append((w, x, x))
    cols = [(name, x) for name, x, _ in labels]
    return hy, cols


def col_index(cols: list[tuple[str, float]], x: float) -> int:
    idx = 0
    for i, (_, cx) in enumerate(cols):
        if x >= cx - 5:
            idx = i
    return idx


def find_col(cols, *keys) -> int | None:
    for i, (name, _) in enumerate(cols):
        if any(k in name for k in keys):
            return i
    return None


def rows_of(pdf: bytes) -> tuple[list[dict], tuple[str, ...]]:
    rows: list[dict] = []
    cols = None
    hy = None
    for page in pages_of(pdf):
        found = columns_of(page)
        if found:
            hy, cols = found
        if cols is None:
            raise Skip("列見出しが読めません")
        ci = {k: find_col(cols, *v) for k, v in {
            "no": ("No", "NO"), "title": ("作品名",), "era": ("時代", "年代"),
            "artist": ("作者", "筆者", "賛者", "窯"), "desig": ("指定",), "holder": ("所蔵",),
            "zen": ("前期",), "kou": ("後期",), "count": ("員数",)}.items()}
        if ci["no"] != 0 or ci["title"] is None or ci["era"] is None:
            raise Skip(f"列見出しが想定と違います: {[c[0] for c in cols]}")
        lo = max(hy + 5, 0)
        body = [t for t in page if t[1] > lo]
        anchors = sorted((y, int(w)) for x, y, w in body
                         if w.isdigit() and len(w) <= 3 and col_index(cols, x) == 0)
        if not anchors:
            continue
        # ページ頭（最初の番号より上）に時代の欄の文字があれば、番号のない行（特別展示など）
        if any("展示期間" in w or re.search(r"\d{1,2}/\d{1,2}", w) for _, _, w in page):
            raise Skip("作品ごとの展示期間（展示期間の欄・5/20～のような日付）があります。未対応")
        for y, g in lines_of([t for t in body if t[1] < anchors[0][0] - 12]):
            cells = {col_index(cols, x) for x, _ in g}
            if ci["era"] in cells and ci["count"] is not None and ci["count"] in cells:
                raise Skip("最初の番号より上に番号のない行があります（特別展示などの可能性）")
        pitch_end = max(t[1] for t in page) + 1
        for i, (ay, n) in enumerate(anchors):
            # 行の帯は隣の番号との中間で区切る（時代の欄の 2 行目が番号の上下に来ることがあるため）
            top = (anchors[i - 1][0] + ay) / 2 if i > 0 else ay - 12
            bottom = (ay + anchors[i + 1][0]) / 2 if i + 1 < len(anchors) else min(pitch_end, ay + 40)
            ws = [t for t in body if top <= t[1] < bottom]
            by_col: dict[int, list] = {}
            for x, y, w in ws:
                by_col.setdefault(col_index(cols, x), []).append((x, y, w))
            # 作品名・時代の欄の語（行の先頭が番号の行と、続きの行の両方）
            row = {"n": n, "ay": ay}
            # 番号のない行（特別展示の文書など）は、時代の欄と員数の欄が同じ行に並ぶ。番号の行の下に見つかれば書き出さない
            prev_y = None
            for y, g in lines_of(ws):
                cells = {col_index(cols, x) for x, _ in g}
                if abs(y - ay) > 2.5:
                    if ci["era"] in cells and ci["count"] is not None and ci["count"] in cells:
                        raise Skip(f"No.{n} の下に番号のない行があります（特別展示などの可能性）")
                    # 作品名の欄だけの行が番号の行から離れていれば、途中の見出し（例：「禅画コレクションのはじまり」）
                    if cells <= {0, ci["title"]} and any(not w.isdigit() for _, w in g) \
                            and y - (prev_y if prev_y is not None else ay) > 14:
                        raise Skip(f"No.{n} の近くに途中の見出しらしい行があります")
                prev_y = y
            row["title"] = joined(by_col.get(ci["title"], []))
            row["era"] = joined(by_col.get(ci["era"], []))
            row["artist"] = joined(by_col.get(ci["artist"], [])) if ci["artist"] is not None else ""
            row["desig"] = joined(by_col.get(ci["desig"], [])) if ci["desig"] is not None else ""
            row["holder"] = joined(by_col.get(ci["holder"], [])) if ci["holder"] is not None else ""
            row["zen"] = bool(ci["zen"] is not None and any(
                w == "○" for x, y, w in by_col.get(ci["zen"], [])))
            row["kou"] = bool(ci["kou"] is not None and any(
                w == "○" for x, y, w in by_col.get(ci["kou"], [])))
            rows.append(row)
    numbers = [r["n"] for r in rows]
    if not numbers or numbers != list(range(1, len(numbers) + 1)):
        raise Skip(f"番号が 1 から連番になりません: {numbers[:30]}…")
    return rows, tuple(c[0] for c in cols)


def modern(era: str) -> bool:
    if MODERN.search(era):
        return True
    years = [int(y) for y in re.findall(r"(\d{4})", era)]
    return bool(years) and years[0] >= 1868


def items_of(rows: list[dict], start: str, end: str, periods: dict, has_periods: bool) -> tuple[list[dict], int]:
    items, excluded, missing = [], 0, []
    for r in rows:
        n = r["n"]
        if not r["era"] or not ERA_OK.search(r["era"]):
            if r["era"] and modern(r["era"]) and not is_copy(r["title"]):
                excluded += 1
                continue
            missing.append(n)
            print(f"  warn: No.{n} {r['title']}: 時代が読めないため除外（時代欄「{r['era']}」）")
            continue
        if modern(r["era"]):
            excluded += 1
            continue
        if not r["title"]:
            raise Skip(f"No.{n}: 作品名が読めません")
        s, e, note = start, end, []
        if has_periods and r["zen"] != r["kou"]:  # 前期だけ・後期だけの出品
            if r["zen"] and "前期" in periods:
                e = periods["前期"][1]
                note.append("前期のみ展示")
            elif r["kou"] and "後期" in periods:
                s = periods["後期"][0]
                note.append("後期のみ展示")
        designation = next((v for k, v in DESIG.items() if k in r["desig"]), None)
        items.append({
            "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
            "volume_index": None, "entity_key": f"ext:{HOLDER}:{r['title']}:{r['artist'] or '作者不詳'}:0",
            "designation": designation, "title": r["title"], "volume_or_part": None,
            "artist": r["artist"] or None, "era": r["era"], "holder": r["holder"] or HOLDER,
            "gallery": None, "start_date": s, "end_date": e,
            "date_overridden_by_note": (s, e) != (start, end), "scene_note": None,
            "raw_note": "／".join(note) or None, "list_number": str(n),
        })
    if len(missing) * 10 > len(rows):
        raise Skip(f"時代が取れない作品が多すぎます: {missing}")
    return items, excluded


def stem_slug(url: str) -> str:
    stem = urllib.parse.unquote(url.rsplit("/", 1)[-1]).rsplit(".", 1)[0]
    stem = re.sub(r"_?list.*$", "", stem, flags=re.I)
    slug = re.sub(r"[^a-z0-9]+", "", stem.lower())
    return slug or "exhibition"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=OUT_DIR, help="出力先（既定は data/eisei/exhibitions）")
    args = ap.parse_args()
    out_dir: Path = args.out
    out_dir.mkdir(parents=True, exist_ok=True)

    today = dt.datetime.now(JST).date()
    known_urls, known_spans = known_sources() if out_dir == OUT_DIR else (set(), set())
    cands = candidates(today)
    print(f"候補 {len(cands)} 件（{START_YEAR}年〜）")
    wrote = 0
    for url, title in sorted(cands.items()):
        if pdf_url(url) in known_urls:
            continue
        try:
            if not title:
                raise Skip("展覧会名（「■」の見出し）が読めません")
            try:
                pdf = common_http.fetch_bytes(pdf_url(url), accept=common_http.PDF_ACCEPT)
            except urllib.error.HTTPError as e:
                if e.code == 404:  # リンク切れ（サイト側の不備）。このファイルだけ飛ばす
                    print(f"警告・書き出しません: {url}: 404（リンク切れ）")
                    continue
                raise
            pages = pages_of(pdf)
            start, end, periods = period_of(pages)
            if (start, end) in known_spans:
                continue
            rows, _ = rows_of(pdf)
            items, excluded = items_of(rows, start, end, periods, bool(periods))
        except common_http.Forbidden as e:
            print(f"警告: {e}。このサイトへの以降の取得を止める")
            return 1
        except Skip as s:
            print(f"警告・書き出しません: {url}: {s}")
            continue
        out = out_dir / f"{start[:4]}{start[5:7]}_{stem_slug(url)}.json"
        n = 2
        while out.exists():
            out = out_dir / f"{start[:4]}{start[5:7]}_{stem_slug(url)}-{n}.json"
            n += 1
        record = {
            "schema_version": "1.0.0", "institution_code": "eisei", "venue": "永青文庫",
            "exhibition_title": title, "is_special": True,
            "default_start_date": start, "default_end_date": end,
            "source_url": url, "archived_from_wayback": False,
            "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"), "items": items,
        }
        out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {out} ({len(items)} items, 明治以降で除外 {excluded})")
        known_spans.add((start, end))
        wrote += 1
    print(f"新規 {wrote} 件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
