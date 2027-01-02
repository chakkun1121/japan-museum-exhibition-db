#!/usr/bin/env python3
"""ふくやま美術館（福山市）の所蔵品展・特別展の出品リスト PDF を data/fukuyama/exhibitions/ に保存する。

使い方:
  python3 scripts/fukuyama/scrape_fukuyama.py
  python3 scripts/fukuyama/scrape_fukuyama.py --out DIR --force --detail 396195   # 検証用（data/ を書かない）

一覧ページ（特別展・所蔵品展）の各展示の詳細ページから「出品リスト」PDF を見つけ、
data/fukuyama/exhibitions/ に無い会期だけ取り込む。判定は会期（開始日・終了日）と館名で行い、
手作業で収録済みのファイルは上書きしない。
- 制作年が明治以降（または確認できない）の作品は収録しない（件数と該当行を標準エラーに出す）。
- 番号の欠け、表の読み違いが疑われる目録は、その展覧会を丸ごと書き出さず警告する。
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

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import common_http  # noqa: E402
from copies import is_copy  # noqa: E402

BASE = "https://www.city.fukuyama.hiroshima.jp"
# 一覧ページ（所蔵品展）。特別展は出品リストの体裁が展示ごとに違う（例: 2023年の刀剣目録は時代欄のみで
# 作家名がない、2025年の藝大名品展は指定・寸法の欄がある）ため自動化しない。手作業の収録を残す。
INDEXES = [
    (f"{BASE}/site/fukuyama-museum/373411.html", False, "collection"),
]
OUT_DIR = ROOT / "data" / "fukuyama" / "exhibitions"
VENUE = "ふくやま美術館"
MIN_START = dt.date(2020, 4, 1)  # これより前の展示は対象外（2020年度以前は PDF の体裁が異なる）
JST = dt.timezone(dt.timedelta(hours=9))

PAT = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>')
PAGE_PAT = re.compile(r'<page width="([\d.]+)" height="([\d.]+)">')
DATE_RE = re.compile(r"(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日[^~〜\-]{0,12}?[~〜\-]\s*(?:(\d{4})年\s*)?(\d{1,2})月\s*(\d{1,2})日")
ANCHOR = re.compile(r"<a\s[^>]*?href=\"([^\"]*)\"[^>]*>(.*?)</a>", re.S)
DETAIL_HREF = re.compile(r"/site/fukuyama-museum/(\d+)\.html$")
HEADER_KEYS = [("No.", "no"), ("作家名", "artist"), ("生没年", "life"), ("作品名", "title"),
               ("制作年", "date"), ("材質技法", "tech"), ("※", "note")]
COLS = ("no", "artist", "life", "title", "date", "tech", "size", "note")

MODERN = re.compile(r"(明治|大正|昭和|平成|令和|近代|現代)")
PRE = re.compile(r"(明時代|明代|清時代|清代|宋時代|宋代|元時代|唐時代|漢時代|朝鮮王朝|李朝|高麗|南北朝|縄文|弥生|古墳|飛鳥|戦国|江戸|室町|鎌倉|桃山|安土|平安|奈良|慶長|元和|寛永|正保|慶安|承応|明暦|万治|寛文|延宝|天和|貞享|元禄|宝永|正徳|享保|元文|寛保|延享|寛延|宝暦|明和|安永|天明|寛政|享和|文化|文政|天保|弘化|嘉永|安政|万延|文久|元治|慶応|慶應|慶長)")
YEAR4 = re.compile(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(?!\d)")


# ---------- HTML / 日付 ----------

def html_to_text(src: str) -> str:
    src = re.sub(r"(?s)<(script|style).*?</\1>", "", src)
    src = re.sub(r"<br\s*/?>|</p>|</li>|</tr>|</h\d>|</div>|</td>", "\n", src)
    return H.unescape(re.sub(r"<[^>]+>", "", src)).replace("\u200b", "")


def nfkc(s: str) -> str:
    return unicodedata.normalize("NFKC", s)


def dates_in(text: str):
    """テキスト中の最後の会期（開始日, 終了日）を返す。無ければ None。"""
    found = list(DATE_RE.finditer(nfkc(text)))
    if not found:
        return None
    m = found[-1]
    y1, mo1, d1 = int(m.group(1)), int(m.group(2)), int(m.group(3))
    mo2, d2 = int(m.group(5)), int(m.group(6))
    y2 = int(m.group(4)) if m.group(4) else y1 + ((mo2, d2) < (mo1, d1))
    return dt.date(y1, mo1, d1), dt.date(y2, mo2, d2)


def clean(s):
    s = re.sub(r"\s+", " ", nfkc(s or "")).strip()
    return s or None


# ---------- 制作年の判定 ----------

def classify(date_text: str | None) -> str:
    """'pre'（明治より前）/ 'post'（明治以降）/ 'unknown'（確認できない）。"""
    t = re.sub(r"\s+", "", nfkc(date_text or ""))
    if not t:
        return "unknown"
    years = [int(y) for y in YEAR4.findall(t)]
    if any(y >= 1868 for y in years):
        return "post"
    if MODERN.search(t):
        return "post"
    if years:
        return "pre"
    if re.search(r"(1[0-8]|[1-9])世紀", t) and not re.search(r"19世紀", t):
        return "pre"
    if PRE.search(t):
        return "pre"
    return "unknown"


# ---------- PDF の表読み取り ----------

def pdf_lines(pdf: bytes):
    """pdftotext -bbox の単語を行にまとめる。戻り値は [(page_index, page_height, [words...])]。"""
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        s = subprocess.run(["pdftotext", "-bbox", str(path), "-"], check=True,
                           capture_output=True, text=True).stdout
    out = []
    for pi, pg in enumerate(s.split("<page ")[1:]):
        m = PAGE_PAT.search(pg)
        height = float(m.group(2)) if m else 0.0
        words = [(float(a), float(b), H.unescape(t).strip()) for a, b, _, _, t in PAT.findall(pg)]
        words = sorted((w for w in words if w[2]), key=lambda w: (w[1], w[0]))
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
        out.append((pi, height, lines))
    return out


def header_cols(line):
    """表見出し行なら {列名: x} を返す。"""
    texts = [w[2] for w in line]
    if not ({"作家名", "作品名", "制作年"} <= set(texts)):
        return None
    cols = {}
    for w in line:
        t = w[2]
        if t == "No.":
            cols["no"] = w[0]
        elif t == "作家名":
            cols["artist"] = w[0]
        elif t == "生没年":
            cols["life"] = w[0]
        elif t == "作品名":
            cols["title"] = w[0]
        elif t == "制作年":
            cols["date"] = w[0]
        elif t == "材質技法":
            cols["tech"] = w[0]
        elif t.startswith("縦"):
            cols["size"] = w[0]
        elif t.startswith("※"):
            cols["note"] = w[0]
    return cols


def assign(line, cols):
    order = sorted(cols.items(), key=lambda kv: kv[1])
    cells = {k: [] for k in COLS}
    for x, _, t in [(w[0], w[1], w[2]) for w in line]:
        cand = [k for k, cx in order if cx <= x + 12]
        col = cand[-1] if cand else order[0][0]
        if t.startswith("※"):
            col = "note"
        cells[col].append(t)
    return {k: "".join(v) for k, v in cells.items()}


def parse_pdf(pdf: bytes, warn):
    """出品リストを行に読む。戻り値は [{room, no, artist, title, date, note, raw}]。
    表の体裁が読めないときは例外（呼び出し側がその展覧会を書き出さない）。"""
    rows, cols, room, last_no = [], None, "", 0
    section_rows = 0
    for pi, height, lines in pdf_lines(pdf):
        for line in lines:
            h = header_cols(line)
            if h:
                cols = h
                continue
            if cols is None:
                continue
            text = "".join(w[2] for w in line)
            # 1 行に 1 ページ番号だけが下端にある場合は無視する
            if height and line[0][1] > height - 40 and re.fullmatch(r"[\d\-]+", text):
                continue
            cell = assign(line, cols)
            if re.fullmatch(r"\d+", cell["no"]):
                rows.append({"room": room, "no": int(cell["no"]), "artist": cell["artist"],
                             "life": cell["life"], "title": cell["title"], "date": cell["date"],
                             "tech": cell["tech"], "note": cell["note"], "raw": text, "page": pi})
                section_rows += 1
                continue
            if not cell["no"] and not cell["artist"] and not cell["title"] and not cell["date"] \
                    and re.search(r"室|コレクション", text) and not re.search(r"\d+\.\d", text):
                # 展示室の見出し（例「第1・2室 生きもののせかい」）
                room = clean(text)
                section_rows = 0
                continue
            if rows:  # 行の続き（作品名・作家名・制作年が次の行に回り込んだもの）
                r = rows[-1]
                for k in ("artist", "life", "title", "date", "tech", "note"):
                    if cell[k]:
                        r[k] = (r[k] or "") + cell[k]
                r["raw"] += " / " + text
            elif text.strip():
                warn(f"表の先頭より前の行を無視: {text}")
    if not rows:
        raise RuntimeError("出品リストから作品行を読めませんでした")
    # 番号の連続性（展示室ごとに 1 から、または前の室の続き）
    prev = 0
    for r in rows:
        if r["no"] == 1 or r["no"] == prev + 1:
            prev = r["no"]
        else:
            raise RuntimeError(f"番号が連続しません: No.{r['no']} の前は No.{prev}（{r['raw'][:40]}）")
    return rows


# ---------- 展覧会の組み立て ----------

def item_of(r: dict, start: str, end: str, special: bool) -> dict | None:
    title = clean(r["title"])
    artist = clean(r["artist"])
    date = clean(r["date"])
    note = clean(r["note"])
    holder = None if special or note else VENUE  # 寄託（※）や特別展の借用品は所蔵者不明
    return {
        "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None, "volume_index": None,
        "entity_key": f"ext:{holder or '所蔵者不明'}:{title}:{artist or '作者不詳'}:0",
        "designation": None, "title": title, "volume_or_part": None, "artist": artist,
        "era": date, "holder": holder, "gallery": clean(r["room"]) or None,
        "start_date": start, "end_date": end, "date_overridden_by_note": False, "scene_note": None,
        "raw_note": note,
    }


def detail_info(url: str):
    """詳細ページから (展覧会名, 会期, 出品リストの PDF URL) を読む。"""
    res = common_http.get(url)
    res.raise_for_status()
    lines = [l.strip() for l in html_to_text(res.text).split("\n") if l.strip()]
    try:
        i = next(k for k, l in enumerate(lines) if "展覧会名" in l)
        title = clean(lines[i + 1])
    except (StopIteration, IndexError):
        raise RuntimeError(f"展覧会名が読めません: {url}")
    k0 = next((k for k, l in enumerate(lines) if "展覧会名" in l), 0)  # 「1．概要」の本文に出る「会期」は読まない
    j = next((k for k in range(k0, len(lines)) if "会期" in lines[k]), None)
    period = dates_in(" ".join(lines[j:j + 3])) if j is not None else None
    if not period:
        raise RuntimeError(f"会期が読めません: {url}")
    pdfs = []
    for href, txt in ANCHOR.findall(res.text):
        if href.lower().endswith(".pdf"):
            pdfs.append((clean(H.unescape(re.sub(r"<[^>]+>", "", txt))) or "", href))
    pick = next((h for t, h in pdfs if "出品リスト" in t), None) or next((h for t, h in pdfs if "目録" in t), None)
    if not pick:
        return title, period, None
    return title, period, pick if pick.startswith("http") else BASE + (pick if pick.startswith("/") else "/" + pick)


def existing_periods() -> set:
    out = set()
    for f in OUT_DIR.glob("*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if d.get("venue") == VENUE:
            out.add((d["default_start_date"], d["default_end_date"]))
    return out


def build(detail_url: str, special: bool, out_dir: Path, force: bool, existing: set, warn):
    title, (start, end), pdf_url = detail_info(detail_url)
    s_iso, e_iso = start.isoformat(), end.isoformat()
    if start < MIN_START:
        print(f"対象外（{MIN_START} より前）: {title} {s_iso}", file=sys.stderr)
        return None
    if (s_iso, e_iso) in existing and not force:
        print(f"収録済み（会期一致）のため取得しない: {title} {s_iso}〜{e_iso}")
        return None
    if not pdf_url:
        warn(f"出品リストがありません（未収録）: {title} {s_iso}〜{e_iso} {detail_url}")
        return None
    res = common_http.fetch_bytes(pdf_url, accept=common_http.PDF_ACCEPT)
    try:
        rows = parse_pdf(res, warn)
    except RuntimeError as e:
        warn(f"目録を読めないため書き出さない: {title} {s_iso}〜{e_iso}: {e}")
        return None
    items, post, unknown = [], 0, []
    for r in rows:
        date = clean(r["date"]) or ""
        if "×" in date or "cm" in date:
            warn(f"表の体裁が疑わしいため書き出さない: {title}: No.{r['no']} 制作年欄 {date!r}")
            return None
        k = classify(date)
        if k == "post" and not is_copy(r["title"]):
            post += 1
        elif (k == "unknown" and not is_copy(r["title"])) or not clean(r["title"]):
            unknown.append(r["raw"])
        else:
            items.append(item_of(r, s_iso, e_iso, special))
    for raw in unknown:
        warn(f"時代が確認できないため未収録: {title}: {raw}")
    print(f"{title} {s_iso}〜{e_iso}: 出品 {len(rows)} 件 / 明治以前 {len(items)} 件 / 明治以降 {post} 件 / 要確認 {len(unknown)} 件")
    if not items:
        print("  明治以前の作品なし")
        return None
    record = {
        "schema_version": "1.0.0", "institution_code": "fukuyama", "venue": VENUE,
        "exhibition_title": title, "is_special": special,
        "default_start_date": s_iso, "default_end_date": e_iso, "source_url": pdf_url,
        "archived_from_wayback": False,
        "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"), "items": items,
    }
    kind = "special" if special else "collection"
    out = out_dir / f"{kind}-{s_iso}-{detail_url.rsplit('/', 1)[-1].removesuffix('.html')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"  wrote {out} ({len(items)} items)")
    return out


def blocks(index_url: str):
    """一覧ページの「・展示内容」リンクを (詳細URL, 直前の文から読んだ会期 or None) で返す。"""
    res = common_http.get(index_url)
    res.raise_for_status()
    src = res.text
    out, prev_end = [], 0
    for m in ANCHOR.finditer(src):
        text = H.unescape(re.sub(r"<[^>]+>", "", m.group(2)))
        dm = DETAIL_HREF.search(m.group(1))
        if "展示内容" in text and dm:
            seg = html_to_text(src[prev_end:m.start()])
            out.append((f"{BASE}/site/fukuyama-museum/{dm.group(1)}.html", dates_in(seg)))
        prev_end = m.end()
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=OUT_DIR)
    ap.add_argument("--force", action="store_true", help="収録済みの判定を無視する（検証用）")
    ap.add_argument("--detail", action="append", default=[], help="詳細ページの ID を指定して処理する（検証用）")
    args = ap.parse_args()

    warnings: list[str] = []

    def warn(msg: str) -> None:
        warnings.append(msg)
        print(f"警告: {msg}", file=sys.stderr)

    existing = existing_periods()
    targets = []
    for index_url, special, _ in INDEXES:
        for url, seg in blocks(index_url):
            if args.detail and url.rsplit("/", 1)[-1].removesuffix(".html") not in args.detail:
                continue
            if seg and not args.force and (seg[0].isoformat(), seg[1].isoformat()) in existing:
                print(f"収録済み（一覧の会期一致）: {url}")
                continue
            targets.append((url, special))
    if not targets:
        print("新しく取り込む展示はありません")

    for url, special in targets:
        try:
            build(url, special, args.out, args.force, existing, warn)
        except common_http.Forbidden:
            raise  # 403 などは回避せず止める
        except Exception as e:  # 1 件の失敗で他の展示を止めない
            warn(f"取得に失敗: {url}: {e}")
    print(f"警告 {len(warnings)} 件", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
