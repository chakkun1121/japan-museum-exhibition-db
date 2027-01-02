#!/usr/bin/env python3
"""高野山霊宝館（reihokan）の展覧会の出品目録（展示リスト PDF）を data/reihokan/exhibitions/ に保存する。

使い方:
  python3 scripts/reihokan/scrape_reihokan.py
      お知らせ一覧（pages/151）から霊宝館の展覧会の告知を集め、展示リスト PDF を読む。
      既存の data/ と同じ source_url・同じ会期のものは取得し直さない。
  python3 scripts/reihokan/scrape_reihokan.py --pdf PATH --source-url URL --out-dir DIR
      ローカルの展示リスト PDF を読んで DIR に書く（検証用。data/ は変更しない）。

読み取れないもの（番号の欠け、時代が取れない・判定できない行、会期が読めない等）は
書き出さずに警告する。明治以降の作品（時代が明治以降と判定できるもの）は収録しない。
解説文・画像は保存しない。元の PDF はリポジトリに置かず、一時ディレクトリで処理する。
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

SITE = "https://reihokan.or.jp"
NOTICE_LIST_URL = f"{SITE}/pages/151?detail=1&b_id=908&view=list&block908_limit=20#block908"
NOTICE_URL = f"{SITE}/pages/151?detail=1&b_id=908&r_id={{rid}}#block908"
OUT_DIR = ROOT / "data" / "reihokan" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
VENUE = "高野山霊宝館"
INSTITUTION = "reihokan"

# 一覧から展覧会の告知を選ぶ条件（霊宝館自身の展覧会。他館の展覧会は除く）
NOTICE_RE = re.compile(r"(企画展|大宝蔵展|平常展|特別展).*開催のお知らせ")
NOTICE_EXCLUDE = ("東京国立博物館",)

PDF_RE = re.compile(r"/files/libs/\d+/[^\"'&\s<>]+\.pdf")
WORD_RE = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>')
PAGE_SPLIT = "<page "
HEADER_LABELS = ("番号", "指定", "種別", "名称", "所有", "時代", "備考")
GALLERY_RE = re.compile(r"^(本館|新館|別館)")
PERIOD_RE = re.compile(
    r"(会期|前期|後期)?\s*[：:]?\s*(?:(令和|平成)(\d+)年)?\s*(\d{1,2})月(\d{1,2})日(?:\s*[（(][^）)]*[）)])?"
    r"\s*[～〜~\-－ー]\s*(?:(令和|平成)(\d+)年)?\s*(\d{1,2})月(\d{1,2})日"
)
POST_RE = re.compile(r"(明治|大正|昭和|平成|令和|近代|現代)")
PRE_RE = re.compile(
    r"(飛鳥|奈良|平安|鎌倉|南北朝|室町|戦国|桃山|安土|江戸|縄文|弥生|古墳|高麗|朝鮮|中国|唐|宋|元|明|清|世紀|\d{3,4}年)"
)
DESIGNATION = {
    "国宝": "national-treasure",
    "重文": "important-cultural-property",
    "重文付属": "important-cultural-property",
    "重要美術品": "important-art-object",
    "未指定": "none",
    "県指定": "none",
    "国登録有形民俗": "none",
}


def nfkc(s: str) -> str:
    return unicodedata.normalize("NFKC", s)


def clean(s: str | None) -> str | None:
    s = re.sub(r"\s+", " ", (s or "")).strip()
    return s or None


# ---------- PDF の読み取り ----------

def pdf_pages(pdf: bytes) -> list[list[tuple[float, float, float, str]]]:
    """各ページの単語 (xMin, yMin, xMax, text) を返す。"""
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        out = subprocess.run(["pdftotext", "-bbox", str(path), "-"], check=True,
                             capture_output=True, text=True).stdout
    pages = []
    for part in out.split(PAGE_SPLIT)[1:]:
        words = [(float(a), float(b), float(c), H.unescape(t).strip())
                 for a, b, c, _, t in WORD_RE.findall(part)]
        pages.append([w for w in words if w[3]])
    return pages


def group_lines(words):
    words = sorted(words, key=lambda w: (w[1], w[0]))
    lines, cur, cy = [], [], None
    for w in words:
        if cy is None or abs(w[1] - cy) > 3.5:
            if cur:
                lines.append(cur)
            cur, cy = [w], w[1]
        else:
            cur.append(w)
    if cur:
        lines.append(cur)
    return lines


def join_words(ws) -> str:
    out, prev_x1 = "", None
    for x0, _, x1, t in sorted(ws, key=lambda w: w[0]):
        if prev_x1 is not None and x0 - prev_x1 > 3:
            out += " "
        out += t
        prev_x1 = x1
    return out.strip()


SYNONYMS = {"No": "番号", "所有者": "所有", "所有寺院": "所有"}  # 年度により表記が違う（№ は NFKC で No）


def header_columns(line) -> list[tuple[str, float]] | None:
    """ヘッダ行（番号・名称・時代 などの見出し）を見つけ、列名と左端 x を返す。"""
    labels = []
    seen_shubetsu = False
    for w in sorted(line, key=lambda w: w[0]):
        t = SYNONYMS.get(nfkc(w[3]), nfkc(w[3]))
        if t == "種別":
            # 「種別 種別」と重なる版があり、2つ目は名称の見出し
            t = "名称" if seen_shubetsu else "種別"
            seen_shubetsu = True
        if t in HEADER_LABELS or t in ("員数", "点数"):
            labels.append((t, w[0]))
    names = {t for t, _ in labels}
    if {"番号", "名称", "時代"} <= names:
        return labels
    return None


def column_of(x: float, cols: list[tuple[str, float]]) -> str:
    """ヘッダの左端の中点で列を決める（値は列の左端より少しずれて書かれることがあるため）。"""
    name = cols[0][0]
    for i in range(1, len(cols)):
        boundary = (cols[i - 1][1] + cols[i][1]) / 2
        if x >= boundary:
            name = cols[i][0]
    return name


def read_list(pdf: bytes):
    """展示リスト PDF を読む。

    戻り値: (header_lines, rows, warnings, errors)
      header_lines: 1ページ目の先頭の行（表題・会期）
      rows: 番号・指定・種別・名称・所有・時代・備考・展示欄 の dict のリスト
      errors: 収録を止める問題（空でなければ書き出さない）
      warnings: 注意（収録は続ける）
    """
    pages = pdf_pages(pdf)
    warnings: list[str] = []
    errors: list[str] = []
    header_lines: list[str] = []
    rows: list[dict] = []
    cols = None
    gallery = None
    for pi, words in enumerate(pages):
        for line in group_lines(words):
            text = nfkc(join_words(line))
            if pi == 0 and len(header_lines) < 6 and text:
                header_lines.append(text)
            cols_here = header_columns(line)
            if cols_here:
                cols = cols_here
                continue
            # 展示室名の行（番号の列だけに並ぶ語。最初の見出しより前に来ることもある）
            if all(w[0] < 40 for w in line) and GALLERY_RE.match(text):
                gallery = join_words(line)
                continue
            if cols is None:
                continue
            cells: dict[str, list] = {}
            for w in line:
                cells.setdefault(column_of(w[0], cols), []).append(w)
            joined = {k: join_words(v) for k, v in cells.items()}
            num = nfkc(joined.get("番号", ""))
            if re.fullmatch(r"\d+", num):
                rows.append({
                    "no": int(num), "shitei": joined.get("指定", ""), "shubetsu": joined.get("種別", ""),
                    "title": joined.get("名称", ""), "holder": joined.get("所有", ""),
                    "era": joined.get("時代", ""), "note": joined.get("備考", ""),
                    "gallery": gallery or "", "page": pi,
                })
            elif not num and not (set(joined) - {"名称"}) and rows and joined.get("名称"):
                # 名称が次の行へ続いた場合
                rows[-1]["title"] += joined["名称"]
                warnings.append(f"名称が折り返し: {rows[-1]['no']} 番 → {joined['名称']}")
            else:
                errors.append(f"読めない行（{pi + 1}ページ）: {text}")
    return header_lines, rows, warnings, errors


def parse_period(header_lines: list[str]):
    """会期・前期・後期の日付を読む（西暦に直す）。"""
    text = " ".join(header_lines)
    found: dict[str, tuple[str, str]] = {}
    year_hint = None
    for m in PERIOD_RE.finditer(text):
        # 会期の見出しがない版は、最初の日付範囲を会期とみなす
        label = m.group(1) or ("会期" if "会期" not in found else None)
        if label is None:
            continue
        era1, y1, mo1, d1 = m.group(2), m.group(3), int(m.group(4)), int(m.group(5))
        era2, y2, mo2, d2 = m.group(6), m.group(7), int(m.group(8)), int(m.group(9))
        if era1 and y1 and year_hint is None:
            year_hint = (2018 if era1 == "令和" else 1988) + int(y1)
        if year_hint is None:
            return None
        start_year = (2018 if era1 == "令和" else 1988) + int(y1) if era1 and y1 else year_hint
        if y2 and era2:
            end_year = (2018 if era2 == "令和" else 1988) + int(y2)
        else:
            end_year = start_year + ((mo2, d2) < (mo1, d1))
        found[label] = (dt.date(start_year, mo1, d1).isoformat(), dt.date(end_year, mo2, d2).isoformat())
    return found if "会期" in found else None


def title_of(header_lines: list[str]) -> str | None:
    for line in header_lines:
        if "展示リスト" in line:
            t = clean(line.replace("展示リスト", ""))
            return t or None
    return None


def era_status(era: str) -> str:
    """'pre'（明治以前）、'post'（明治以降）、'ambiguous'（両方に読める）、'unknown'（読めない）。"""
    e = nfkc(era).replace(" ", "")
    if not e:
        return "unknown"
    post = bool(POST_RE.search(e))
    pre = bool(PRE_RE.search(e.replace("明治", "")))
    if post and pre:
        return "ambiguous"
    if post:
        return "post"
    if pre:
        return "pre"
    return "unknown"


def build_items(period, rows, errors: list[str], warnings: list[str]) -> list[dict]:
    sd, ed = period["会期"]
    items = []
    numbers = [r["no"] for r in rows]
    if numbers != list(range(1, len(numbers) + 1)):
        errors.append(f"番号が連続していない（{numbers[:3]}…{numbers[-3:]}、{len(numbers)}件）")
    post_count = 0
    for r in rows:
        status = era_status(r["era"])
        if status == "post" and not is_copy(r["title"]):
            post_count += 1
            continue
        if status == "ambiguous" and not is_copy(r["title"]):
            warnings.append(f"時代が判定できず収録しない: {r['no']} 番 {r['title']}（時代: {r['era']}）")
            continue
        if status == "unknown":
            errors.append(f"時代が読めない: {r['no']} 番 {r['title']}（時代欄: {r['era']!r}）")
            continue
        if r["shitei"] not in DESIGNATION:
            errors.append(f"指定欄が読めない: {r['no']} 番（{r['shitei']!r}）")
            continue
        if not r["holder"]:
            errors.append(f"所有者が読めない: {r['no']} 番 {r['title']}")
            continue
        if not r["title"]:
            errors.append(f"名称が読めない: {r['no']} 番")
            continue
        note = r["note"]
        if note and note not in ("前期", "後期", "前後期巻替"):
            warnings.append(f"備考が標準外（そのまま raw_note に残す）: {r['no']} 番 {note}")
        start, end = sd, ed
        if note == "前期" and "前期" in period:
            start, end = sd, period["前期"][1]
        elif note == "後期" and "後期" in period:
            start, end = period["後期"][0], ed
        title = clean(r["title"])
        holder = clean(r["holder"])
        artist = None
        # 作者欄がないため、名称の末尾が「○○筆」の別語なら作者として分ける（例: 「…（十王図のうち） 武田信綱(信廉)筆」）
        m_artist = re.match(r"^(.+?)\s+([^\s]+筆)$", title or "")
        if m_artist:
            title, artist = m_artist.group(1), m_artist.group(2)
        raw_note = (f"展示リスト 番号{r['no']}；指定 {r['shitei']}；種別 {r['shubetsu']}；時代 {r['era']}；"
                    f"展示欄 {r['gallery'] or '（なし）'}；展示時期 {note or '前後期とも'}")
        items.append({
            "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
            "volume_index": None,
            "entity_key": f"ext:{holder}:{title}:{artist or '作者不詳'}:0",
            "designation": DESIGNATION[r["shitei"]], "title": title, "volume_or_part": None,
            "artist": artist, "era": clean(r["era"]), "holder": holder,
            "gallery": clean(r["gallery"]) or "", "start_date": start, "end_date": end,
            "raw_note": raw_note,
        })
    if post_count:
        print(f"  明治以降のため収録しない: {post_count} 件", file=sys.stderr)
    return items


def parse_list_pdf(pdf: bytes, source_url: str, is_special_hint: str | None = None):
    """展示リスト PDF を読んで展覧会レコードを返す。書き出せないときは None。"""
    header_lines, rows, warnings, errors = read_list(pdf)
    period = parse_period(header_lines)
    if not period:
        errors.append("会期が読めない")
        period = {}
    title = title_of(header_lines) or is_special_hint or ""
    if not rows:
        errors.append("出品行が1つも読めない")
    if errors or "会期" not in period:
        return None, warnings, errors
    items = build_items(period, rows, errors, warnings)
    if errors:
        return None, warnings, errors
    sd, ed = period["会期"]
    record = {
        "schema_version": "1.0.0", "institution_code": INSTITUTION, "venue": VENUE,
        "exhibition_title": title, "is_special": "平常展" not in title,
        "default_start_date": sd, "default_end_date": ed, "source_url": source_url,
        "archived_from_wayback": False,
        "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"), "items": items,
    }
    return record, warnings, errors


# ---------- 取得 ----------

def fetch_bytes(url: str) -> bytes:
    return common_http.fetch_bytes(url, accept=common_http.PDF_ACCEPT)


def notice_candidates() -> list[tuple[str, str]]:
    """お知らせ一覧から、霊宝館の展覧会の告知（rid, タイトル）を返す。"""
    page = common_http.get(NOTICE_LIST_URL)
    page.raise_for_status()
    found: dict[str, str] = {}
    for m in re.finditer(r'href="[^"]*r_id=(\d+)[^"]*"[^>]*>(.*?)</a>', page.text, re.S):
        title = clean(H.unescape(re.sub(r"<[^>]+>", "", m.group(2))))
        if not title:
            continue
        t = nfkc(title)
        if NOTICE_RE.search(t) and not any(x in t for x in NOTICE_EXCLUDE):
            found.setdefault(m.group(1), title)
    return sorted(found.items(), key=lambda kv: int(kv[0]), reverse=True)


def existing_records() -> list[tuple[Path, dict]]:
    out = []
    for p in sorted(OUT_DIR.glob("*.json")):
        try:
            out.append((p, json.loads(p.read_text(encoding="utf-8"))))
        except (OSError, json.JSONDecodeError):
            continue
    return out


def scrape_notice(rid: str, title: str, known: list[tuple[Path, dict]]) -> None:
    url = NOTICE_URL.format(rid=rid)
    page = common_http.get(url)
    page.raise_for_status()
    pdfs = list(dict.fromkeys(PDF_RE.findall(page.text)))
    if not pdfs:
        print(f"r_id={rid}: 出品目録（PDF）なし（{title}）")
        return
    known_urls = {rec.get("source_url") for _, rec in known}
    for path in pdfs:
        src = SITE + path
        if src in known_urls:
            print(f"r_id={rid}: 収録済み（source_url 一致）: {title}")
            return
    for path in pdfs:
        src = SITE + path
        pdf = fetch_bytes(src)
        if not pdf.startswith(b"%PDF"):
            print(f"warn: PDF ではない応答: {src}", file=sys.stderr)
            continue
        record, warnings, errors = parse_list_pdf(pdf, src, title)
        if record is None:
            if pdf_has_text(pdf):  # 文字として読める PDF（画像だけの PDF は対象外）
                print(f"書き出さない（要確認）: {title}（{src}）", file=sys.stderr)
                for e in errors[:10]:
                    print(f"  {e}", file=sys.stderr)
                for w in warnings:
                    print(f"  warn: {w}", file=sys.stderr)
            continue
        for w in warnings:
            print(f"  warn: {w}", file=sys.stderr)
        dup = [p.name for p, rec in known if rec.get("default_start_date") == record["default_start_date"]
               and rec.get("default_end_date") == record["default_end_date"]]
        if dup:
            print(f"r_id={rid}: 同じ会期の収録済みファイルあり（{dup[0]}）。書き出さない")
            return
        out = OUT_DIR / f"{record['default_start_date'][:7]}_notice{rid}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {out} ({len(record['items'])} items)")
        return
    print(f"r_id={rid}: 展示リストを読めず収録しない（{title}）")


def pdf_has_text(pdf: bytes) -> bool:
    """文字情報を持つ PDF か（スキャン画像だけの PDF は読めないので対象外にする）。"""
    return any(w[3] for words in pdf_pages(pdf) for w in words)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pdf", help="ローカルの展示リスト PDF を読む（検証用）")
    ap.add_argument("--source-url", help="--pdf のときの source_url")
    ap.add_argument("--out-dir", help="出力先（既定: data/reihokan/exhibitions）")
    args = ap.parse_args()
    global OUT_DIR
    if args.out_dir:
        OUT_DIR = Path(args.out_dir)

    if args.pdf:
        pdf = Path(args.pdf).read_bytes()
        record, warnings, errors = parse_list_pdf(pdf, args.source_url or f"file://{Path(args.pdf).name}")
        for w in warnings:
            print(f"warn: {w}", file=sys.stderr)
        if record is None:
            for e in errors:
                print(f"書き出さない: {e}", file=sys.stderr)
            return 1
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        out = OUT_DIR / f"{record['default_start_date'][:7]}_local.json"
        out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {out} ({len(record['items'])} items)")
        return 0

    known = existing_records()
    candidates = notice_candidates()
    if not candidates:
        raise RuntimeError("お知らせ一覧に展覧会の告知が見つかりません")
    for rid, title in candidates:
        scrape_notice(rid, title, known)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
