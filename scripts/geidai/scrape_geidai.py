#!/usr/bin/env python3
"""東京藝術大学大学美術館（geidai）の展覧会ページの出品目録 PDF から、明治以前の作品を data/geidai/exhibitions/ に保存する。

使い方:
  python3 scripts/geidai/scrape_geidai.py                 実際の data/geidai/ へ書き出す
  python3 scripts/geidai/scrape_geidai.py --out-dir DIR   DIR へ書き出す（検証用。既存データとの重複チェックはしない）
  python3 scripts/geidai/scrape_geidai.py --page URL      展覧会ページを1件だけ対象にする

- 年別一覧（/exhibit/{年}/）から展覧会ページを集める（2022 年から）。ページに出品目録 PDF
  （ファイル名・リンク文字が list / リスト / 目録 / 作品 などのもの）があるものだけを読む。
- source_url が既存の data/geidai/exhibitions/ のどの記録とも同じなら取得しない（手作業の収録分を守る）。
- 出品目録は pdftotext -bbox の座標で、見出し「作品名」「作者名」「制作年」「技法」「指定」の列に分ける。
  見出しが読めない目録は書き出さず警告する。作品名・作者名があるのに時代欄が空の行が1つでもあれば、
  その展覧会は書き出さない。時代が明治以降・判定できないものは行ごとに外し、警告する。
- 明治以降の作品は除外する。解説文・画像・PDF 本体は保存しない（PDF は一時ディレクトリで処理する）。
- 会期は展覧会ページの「日程」から読む。読めなければ書き出さない。
依存: 標準ライブラリと pdftotext（poppler-utils）。OCR や LLM は使わない。
"""

from __future__ import annotations

import argparse
import datetime as dt
import glob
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

BASE = "https://museum.geidai.ac.jp"
YEAR_URL = BASE + "/exhibit/{y}/"
YEAR_PAGE = re.compile(r'href="(https://museum\.geidai\.ac\.jp/exhibit/(\d{4})/\d\d/[^"#\s]+\.html)"')
START_YEAR = 2022  # 収録の開始年（既存データの最初の館蔵・学内展に合わせる）
OUT_DIR = ROOT / "data" / "geidai" / "exhibitions"
DATA_DIR = ROOT / "data" / "geidai" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
VENUE = "東京藝術大学大学美術館"
HOLDER = "東京藝術大学"

LIST_NAME = re.compile(r"list|リスト|目録|作品|出品", re.I)
NOT_LIST = re.compile(r"press|flyer|event|program|presentation|schedule|paper|poster|チラシ|ポスター|論文|発表|日程|趣旨|プレス|alt_txt", re.I)
WORD = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="[\d.]+" yMax="[\d.]+">(.*?)</word>')
PAGE = re.compile(r'<page width="([\d.]+)" height="([\d.]+)">')
DESIG = {"◉": "national-treasure", "◎": "important-cultural-property", "〇": "important-cultural-property", "○": "important-cultural-property"}

# 時代の判定。先に出てきた語で決める（「江戸時代・文化11年–明治11年」は江戸から始まるので残す）
MODERN_TOKEN = re.compile(r"明治|大正|昭和|平成|令和|近代|現代|2[01]世紀")
AMBIGUOUS_TOKEN = re.compile(r"19世紀")  # 幕末・明治にまたがるため判定しない
PRE_TOKEN = re.compile(r"江戸|室町|鎌倉|桃山|安土|平安|奈良|飛鳥|白鳳|天平|縄文|弥生|古墳|南宋|北宋|五代|唐|宋|元|明時代|清|遼|金|戦国|中世|古代|近世|1[0-8]世紀")
YEAR_TOKEN = re.compile(r"(?<!\d)(1\d{3}|20\d{2})(?!\d)")
JP = re.compile(r"[\u3040-\u30ff\u3400-\u9fff々〇]")  # 日本語を含む文字（英語だけの折り返し行と区別する）


class Skip(Exception):
    """この展覧会は書き出さない（読み取りに自信が持てない）。理由は警告に出す。"""


# ---------- HTTP ----------

def fetch(url: str, referer: str | None = None) -> common_http.Response:
    res = common_http.get(url, referer=referer)
    res.raise_for_status()
    return res


# ---------- 展覧会ページ ----------

def clean(s: str) -> str:
    s = H.unescape(re.sub(r"<[^>]+>", " ", s))
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", s)).strip()


def page_info(url: str, page: str) -> tuple[str, str, str]:
    body = re.sub(r"(?s)<(script|style).*?</\1>", " ", page)
    text = clean(body)
    m = re.search(r"HOME > 展覧会・催し物 > (.+?) 展覧会・催し物", text)
    if not m:
        raise Skip("展覧会名が読めません")
    title = m.group(1).strip()
    d = re.search(r"日程 (\d{4})年(\d{1,2})月(\d{1,2})日[^-－]*?[-－–~〜] ?(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日", text)
    if not d:  # 「日程」の見出しがないページは、最初の会期の表記を使う
        d = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日[^-－]*?[-－–~〜] ?(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日", text)
    if not d:
        raise Skip("会期（日程）が読めません")
    y1, mo1, d1 = int(d[1]), int(d[2]), int(d[3])
    y2 = int(d[4]) if d[4] else y1 + ((int(d[5]), int(d[6])) < (mo1, d1))
    start = dt.date(y1, mo1, d1).isoformat()
    end = dt.date(y2, int(d[5]), int(d[6])).isoformat()
    return title, start, end


def list_pdfs(page_url: str, page: str) -> list[str]:
    out = []
    for m in re.finditer(r'<a [^>]*href="([^"]+\.pdf)"[^>]*>(.*?)</a>', page, re.S | re.I):
        href, label = m.group(1), clean(m.group(2))
        name = urllib.parse.unquote(href)
        if NOT_LIST.search(name) or NOT_LIST.search(label):
            continue
        if LIST_NAME.search(name) or LIST_NAME.search(label):
            out.append(urllib.parse.urljoin(page_url, href))
    return list(dict.fromkeys(out))


# ---------- 出品目録 PDF ----------

def pages_of(pdf: bytes) -> list[tuple[float, list[tuple[float, float, str]]]]:
    """ページごとに (ページの高さ, [(x, y, 文字)]) を返す。"""
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        s = subprocess.run(["pdftotext", "-bbox", str(path), "-"], check=True,
                           capture_output=True, text=True).stdout
    out = []
    for pg in s.split("<page ")[1:]:
        m = PAGE.search("<page " + pg)
        height = float(m[2]) if m else 0.0
        words = []
        for x, y, t in WORD.findall(pg):
            t = clean(t)
            if t:
                words.append((float(x), float(y), t))
        out.append((height, words))
    return out


def column_of(name: str) -> str | None:
    if name.startswith("作品名"):
        return "name"
    if name.startswith("作者"):
        return "artist"
    if name.startswith("制作年"):
        return "date"
    if name.startswith("技法"):
        return "tech"
    if name == "指定":
        return "mark"
    if name.startswith("所蔵"):
        return "holder"
    return None


def parse_pdf(pdf: bytes) -> tuple[list[dict], list[str]]:
    """出品目録の各行を読む。戻り値は (行の一覧, 警告)。見出しが無ければ Skip。"""
    cols: dict[str, float] | None = None
    entries: list[dict] = []
    warnings: list[str] = []
    for pi, (height, words) in enumerate(pages_of(pdf)):
        # 見出し行を探す（作品名の行を基準に、同じ行の見出しを集める）
        names = [w for w in words if w[2].startswith("作品名")]
        if names:
            hy = names[0][1]
            head = [w for w in words if abs(w[1] - hy) <= 8 and column_of(w[2])]
            found = {column_of(w[2]): w[0] for w in head}
            if "name" in found and "date" in found:
                cols = found
                body_top = hy + 5
            else:
                raise Skip(f"見出しの列が読めません（{pi + 1}ページ）")
        elif cols is None:
            continue  # 見出しの前のページ（表紙・凡例など）
        else:
            body_top = -1.0
        if cols is None:
            raise Skip("作品名・制作年の見出しが見つかりません")
        order = sorted(cols.items(), key=lambda kv: kv[1])
        body = [w for w in words if w[1] > body_top and (height == 0 or w[1] < height - 30)]
        body.sort(key=lambda w: (w[1], w[0]))
        lines, cur, cy = [], [], None
        for w in body:
            if cy is None or abs(w[1] - cy) > 3.5:
                if cur:
                    lines.append(cur)
                cur, cy = [w], w[1]
            else:
                cur.append(w)
        if cur:
            lines.append(cur)
        rows = []
        for ln in lines:
            cells: dict[str, list[str]] = {k: [] for k in ("name", "artist", "date", "tech", "mark", "holder", "lead")}
            for x, y, t in sorted(ln, key=lambda w: w[0]):
                cand = [k for k, cx in order if cx <= x + 12]
                col = cand[-1] if cand else "lead"
                cells[col].append(t)
            row = {k: "".join(v) for k, v in cells.items()}
            if re.fullmatch(r"[\d/ .\-]*", row["name"] + row["artist"] + row["date"] + row["lead"] or "x"):
                continue  # ページ番号など
            row["y"] = round(ln[0][1], 1)
            row["page"] = pi + 1
            rows.append(row)
        # 時代や作者が作品名の行をまたぐとき（上下に分かれて印字されたとき）は、近い作品名の行へ寄せる
        titled = [r for r in rows if r["name"].strip()]
        orphans = []
        for r in rows:
            if r["name"].strip():
                continue
            near = [t for t in titled if abs(t["y"] - r["y"]) <= 14]
            if not near:
                orphans.append(r)
                continue
            tgt = min(near, key=lambda t: abs(t["y"] - r["y"]))
            if re.search(r"[\u3040-\u30ff\u3400-\u9fff0-9]", r["date"]):
                tgt["date"] += r["date"]
            if JP.search(r["artist"]) and not JP.search(tgt["artist"]):
                tgt["artist"] += r["artist"]
            tgt["mark"] += r["mark"] + r["lead"]
        for row in titled + orphans:
            mark_text = row["mark"] + row["lead"]
            row["designation"] = next((DESIG[c] for c in mark_text if c in DESIG), None)
            row["rawline"] = " | ".join(f"{k}:{v}" for k, v in row.items() if k in ("name", "artist", "date", "tech") and v)
            has_date = bool(row["date"].strip())
            has_title = bool(row["name"].strip())
            if has_date and has_title:
                entries.append(row)
            elif has_date and not has_title and entries:
                if re.search(r"[\u3040-\u30ff\u3400-\u9fff0-9]", row["date"]):
                    entries[-1]["date"] += row["date"]
            elif has_title and not has_date:
                if JP.search(row["artist"]) or (JP.search(row["name"]) and row["artist"].strip()):
                    # 作品名か作者があるのに時代欄が空の行は、読み取りに自信を持てない
                    raise Skip(f"時代欄が読めない行があります: {row['rawline']}")
                if JP.search(row["name"]):
                    warnings.append(f"見出し・続き行として無視: {row['name']}")
            elif JP.search(row["artist"]) and not has_date:
                raise Skip(f"時代欄が読めない行があります: {row['rawline'] or row['artist']}")
    return entries, warnings


def classify(date_text: str) -> str:
    """時代欄の文字列から 'pre'（明治以前）/ 'post'（明治以降）/ 'unknown' を返す。"""
    t = unicodedata.normalize("NFKC", date_text)
    t = re.sub(r"\s+", "", t)
    if MODERN_TOKEN.search(t) and PRE_TOKEN.search(t):
        return "unknown"  # 江戸〜明治のように幕末・明治にまたがる時代は、明治以前とは確認できない
    cands = []
    for kind, pat in (("post", MODERN_TOKEN), ("unknown", AMBIGUOUS_TOKEN), ("pre", PRE_TOKEN)):
        m = pat.search(t)
        if m:
            cands.append((m.start(), kind))
    for m in YEAR_TOKEN.finditer(t):
        cands.append((m.start(), "post" if int(m[1]) >= 1868 else "pre"))
    if not cands:
        return "unknown"
    return min(cands)[1]


def clean_text(s: str | None) -> str | None:
    s = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", s or "")).strip()
    return s or None


def item_of(e: dict, start: str, end: str) -> dict:
    title = clean_text(e["name"])
    artist = clean_text(e["artist"])
    return {
        "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None, "volume_index": None,
        "entity_key": f"ext:{HOLDER}:{title}:{artist or '作者不詳'}:0",
        "designation": e["designation"], "title": title, "volume_or_part": None, "artist": artist,
        "era": clean_text(e["date"]), "holder": HOLDER, "gallery": None,
        "start_date": start, "end_date": end,
        "date_overridden_by_note": False, "scene_note": None, "raw_note": None,
    }


def known_source_urls() -> set[str]:
    urls = set()
    for f in glob.glob(str(DATA_DIR / "*.json")):
        try:
            urls.add(json.loads(Path(f).read_text(encoding="utf-8")).get("source_url", ""))
        except (OSError, ValueError):
            continue
    return urls


def scrape_page(url: str, out_dir: Path, check_known: bool) -> str:
    page = fetch(url).text
    pdfs = list_pdfs(url, page)
    if not pdfs:
        return "出品目録なし"
    title, start, end = page_info(url, page)
    items: list[dict] = []
    count = 0
    for pdf in pdfs:
        res = fetch(pdf, referer=url)
        entries, warnings = parse_pdf(res.content)
        count += len(entries)
        for w in warnings:
            print(f"  {w}", file=sys.stderr)
        for e in entries:
            kind = classify(e["date"])
            if kind == "pre":
                items.append(item_of(e, start, end))
            elif kind == "unknown":
                print(f"  要確認（未収録）: {e['rawline']}", file=sys.stderr)
    if not count:
        raise Skip("出品目録から作品を読めません")
    if not items:
        return "明治以前の作品なし"
    is_special = "コレクション" not in title
    record = {
        "schema_version": "1.0.0", "institution_code": "geidai", "venue": VENUE,
        "exhibition_title": title, "is_special": is_special,
        "default_start_date": start, "default_end_date": end, "source_url": url,
        "archived_from_wayback": False,
        "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"), "items": items,
    }
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".html")).strip("-")
    out = out_dir / f"{start[:7]}_{slug}.json"
    if out.exists():
        return f"既存ファイルあり（未上書き）: {out.name}"
    out_dir.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return f"wrote {out} ({len(items)} items / 読めた行 {count})"


def discover(years: list[int]) -> list[str]:
    urls: list[str] = []
    for y in years:
        page = fetch(YEAR_URL.format(y=y)).text
        urls += [u for u, yy in YEAR_PAGE.findall(page) if int(yy) == y]
    return list(dict.fromkeys(urls))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", type=Path)
    ap.add_argument("--page", action="append", default=[])
    args = ap.parse_args(argv)
    out_dir = args.out_dir or OUT_DIR
    check_known = args.out_dir is None
    if args.page:
        urls = args.page
    else:
        years = list(range(START_YEAR, dt.date.today().year + 2))
        urls = discover(years)
    known = known_source_urls() if check_known else set()
    failed = 0
    for url in urls:
        if url in known:
            continue
        print(f"== {url}", flush=True)
        try:
            print(f"  {scrape_page(url, out_dir, check_known)}", flush=True)
        except Skip as e:
            print(f"  警告（未収録）: {e}", file=sys.stderr)
        except common_http.Forbidden as e:
            print(f"  取得を停止: {e}", file=sys.stderr)
            return 1
        except Exception as e:  # 1 件の失敗で他の展覧会を止めない
            failed += 1
            print(f"  失敗: {e}", file=sys.stderr)
    return 1 if failed and failed == len(urls) else 0


if __name__ == "__main__":
    raise SystemExit(main())
