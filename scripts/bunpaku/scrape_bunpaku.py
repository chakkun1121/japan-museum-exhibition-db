#!/usr/bin/env python3
"""京都文化博物館（bunpaku）の総合展示・特別展の出品目録 PDF を data/bunpaku/exhibitions/ に保存する。

使い方:
  python3 scripts/bunpaku/scrape_bunpaku.py                 # 総合展示・特別展のスケジュールから全件
  python3 scripts/bunpaku/scrape_bunpaku.py --url URL ...   # 指定の展覧会ページだけ（検証用）
  python3 scripts/bunpaku/scrape_bunpaku.py --out-dir DIR   # 出力先を変える（検証用。既定は data/bunpaku/exhibitions）

流れ:
  1. 総合展示スケジュール・特別展スケジュールから展覧会ページ（exhi_sogo_post / exhi_special_post）を集める。
  2. 各ページの「Title」「Date」「会場」と、「出品目録」と書かれた PDF のリンクを読む。
     出品目録 PDF が無いページ（チラシのみ、準備中など）は何も書かず警告する。
  3. PDF の表（通番・名称・筆者等・年代・所蔵・前期/後期）を座標で列に割り当てて読む。
     明治以降の作品は除外。年代が確認できない作品、番号の欠けがある目録は書き出さず警告する。
  4. 手作業で収録済みの展覧会（source_url が一致するファイル）は上書きしない。
     自動で作ったファイル（ファイル名がスラッグ.json）は、会期中・会期前なら内容が変わったときだけ更新する。

依存: 標準ライブラリと pdftotext（poppler-utils）。OCR や LLM は使わない。
PDF・HTML は一時ディレクトリで処理し、リポジトリには保存しない。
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

BASE = "https://www.bunpaku.or.jp/"
SCHEDULES = [BASE + "exhi_sogo/schedule/", BASE + "exhi_special/schedule/"]
OUT_DIR = ROOT / "data" / "bunpaku" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
VENUE = "京都文化博物館"
INSTITUTION = "bunpaku"

POST_RE = re.compile(r"https://www\.bunpaku\.or\.jp/exhi_(sogo|special)_post/[^\"'#\s<>]+?/")
PAT = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>')

# PDF の表の見出し（NFKC 正規化後の語）→ 内部の列名
HEADERS = {
    "通番": "no", "No.": "no", "No": "no", "番号": "no",
    "指定": "designation",
    "作品名": "title", "名称": "title", "作品名称": "title",
    "作家名": "artist", "筆者等": "artist", "作者": "artist", "作者名": "artist", "作者等": "artist",
    "制作年": "era", "年代": "era", "時代": "era", "制作年代": "era",
    "所蔵": "holder",
    "員数": "count",
    "材質": "material",
    "前期": "front", "後期": "back",
    "展示期間": "period",
}
# 見出しが「寸法(高さ×幅mm)」のように長い列は前方一致で割り当てる（読まないが、年代列に混ざらないように）
HEADER_PREFIXES = {"寸法": "size"}
# 章見出し（作品ではない）
SECTION_RE = re.compile(r"^第\s*\d+\s*章")
# 表の終わり（脚注）の始まり。これ以降の行は作品ではない。
FOOTNOTE_RE = re.compile(r"^(※|◎は|★は|所蔵は|注|\*)")
PRE_RE = re.compile(
    r"(縄文|弥生|古墳|飛鳥|白鳳|奈良|平安|鎌倉|南北朝|室町|戦国|桃山|安土|江戸|紀元前|旧石器|新石器|"
    r"古代|中世|中国|朝鮮|ローマ|エジプト|江戶|元禄|慶長|元和|寛永|正保|慶安|承応|明暦|万治|寛文|延宝|天和|貞享|"
    r"宝永|正徳|享保|元文|寛保|延享|寛延|宝暦|明和|安永|天明|寛政|享和|文化|文政|天保|弘化|嘉永|安政|万延|文久|"
    r"元治|慶応|天正|文禄|永禄|元亀|天文|弘治|永正|大永|享禄|文明|応仁|応永|永享|嘉吉|享徳|長禄|寛正|文正|永正|慶長|\d{1,2}世紀|[一二三四五六七八九十]+世紀|\d{1,2}－\d{1,2}世紀|\d{1,2}-\d{1,2}世紀)"
)
MODERN_RE = re.compile(r"(明治|大正|昭和|平成|令和|近代|現代|現在)")
YEAR4_RE = re.compile(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(?!\d)")
NUMERIC_RE = re.compile(r"^\d{1,3}$")
DATE_RE = r"(?:(\d{4})[年.])?\s*(\d{1,2})[月.]\s*(\d{1,2})日?"


# NFKC で正規化されない部首（CJK 部首補助）。PDF の文字化けを既存データの字体に合わせる
RADICAL_FIX = str.maketrans({"\u2ed1": "長", "\u2ec4": "西", "\u2ed8": "青"})


def nfkc(s: str) -> str:
    return unicodedata.normalize("NFKC", s).translate(RADICAL_FIX)


def fw(s: str | None) -> str | None:
    """NFKC で ASCII 化した括弧を、既存データと同じ全角に戻す。"""
    return None if s is None else s.replace("(", "（").replace(")", "）")


def fetch(url: str, *, referer: str | None = None) -> str:
    res = common_http.get(url, referer=referer)
    res.raise_for_status()
    return res.text


def page_lines(page: str) -> list[str]:
    body = re.sub(r"(?s)<(script|style).*?</\1>|<!--.*?-->", "", page)
    m = re.search(r"(?s)<main.*?</main>", body) or re.search(r"(?s)<body.*?</body>", body)
    body = m.group(0) if m else body
    body = re.sub(r"<(br|/p|/div|/li|/h\d|/tr|/td|/th)[^>]*>", "\n", body)
    txt = H.unescape(re.sub(r"<[^>]+>", "", body))
    return [re.sub(r"\s+", " ", nfkc(l)).strip() for l in txt.splitlines() if l.strip()]


def value_after(lines: list[str], label: str) -> str:
    i = lines.index(label)  # 見つからなければ ValueError（呼び出し側で扱う）
    return lines[i + 1]


def parse_date_range(text: str) -> tuple[str, str]:
    """「2026.12.5(土) 〜 2027.2.14(日)」「2027.2.20(土) 〜 4.11(日)」を ISO の開始・終了にする。"""
    t = nfkc(text).replace(" ", "")
    m = re.match(r"(\d{4})\.(\d{1,2})\.(\d{1,2}).*?[〜～~\-–]+(?:(\d{4})\.)?(\d{1,2})\.(\d{1,2})", t)
    if not m:
        raise RuntimeError(f"会期が読めません: {text}")
    y1, mo1, d1 = int(m.group(1)), int(m.group(2)), int(m.group(3))
    y2 = int(m.group(4)) if m.group(4) else y1
    mo2, d2 = int(m.group(5)), int(m.group(6))
    if not m.group(4) and (mo2, d2) < (mo1, d1):
        y2 += 1
    return dt.date(y1, mo1, d1).isoformat(), dt.date(y2, mo2, d2).isoformat()


def find_pdf(page: str, url: str) -> str | None:
    """「出品目録」「出品リスト」と書かれたリンクの PDF を返す。チラシ等しか無ければ None。"""
    for href, label in re.findall(r'<a[^>]*href="([^"]+\.pdf)"[^>]*>(.*?)</a>', page, re.S):
        text = nfkc(H.unescape(re.sub(r"<[^>]+>", "", label)))
        if "出品目録" in text or "出品リスト" in text:
            return urljoin(url, H.unescape(href))
    return None


def pdf_pages(pdf: bytes) -> list[list[tuple[float, float, float, str]]]:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        s = subprocess.run(["pdftotext", "-bbox", str(path), "-"], check=True,
                           capture_output=True, text=True).stdout
    out = []
    for pg in s.split("<page ")[1:]:
        words = []
        for a, b, c, _d, t in PAT.findall(pg):
            w = re.sub(r"\s+", "", nfkc(H.unescape(t)))
            if w:
                words.append((float(a), float(b), float(c), w))
        out.append(words)
    return out


def header_of(words) -> dict[str, float] | None:
    labs = [(x, y, HEADERS.get(w) or next((v for k, v in HEADER_PREFIXES.items() if w.startswith(k)), None))
            for x, y, _, w in words]
    labs = [(x, y, c) for x, y, c in labs if c]
    if not labs:
        return None
    ys = sorted({round(y) for _, y, _ in labs})
    best = max(ys, key=lambda yy: sum(1 for _, y, _ in labs if round(y) == yy))
    row = [(x, c) for x, y, c in labs if abs(round(y) - best) <= 3]
    cols = {c: x for x, c in row}
    if len(cols) < 3 or "title" not in cols or ("era" not in cols and "holder" not in cols):
        return None
    cols["_y"] = best
    return cols


def group_lines(words):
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


def join_cell(words) -> str:
    """同じセルの語をつなぐ。行が変わるときは空白を入れず（日本語）、同じ行で間が広いときだけ空白を入れる。"""
    out, prev_x, prev_y = "", None, None
    seen = []
    for w in sorted(words, key=lambda w: (round(w[1]), w[0])):
        if any(w[3] == t and abs(w[0] - x) < 1 and abs(w[1] - y) < 1 for x, y, t in seen):
            continue  # PDF が同じ語を重ねて描いている場合（太字の擬似表示など）
        seen.append((w[0], w[1], w[3]))
        if prev_y is not None and abs(w[1] - prev_y) <= 3.5 and prev_x is not None and w[0] - prev_x > 4:
            out += " "
        out += w[3]
        prev_x, prev_y = w[2], w[1]
    return out.strip()


def _col_of(w, order) -> str:
    cand = [k for k, x in order if x <= w[0] + 12]
    return cand[-1] if cand else "_pre"


def _is_full_row(ln, order, title_x) -> bool:
    """通番のない行のうち、題名の列と員数・時代・所蔵の列の両方に語がある行は独立した作品。"""
    if ln[0][3][:1] in "（(":  # 「（名物…）」で始まる行は前の題名の続き
        return False
    cols = {_col_of(w, order) for w in ln}
    return "title" in cols and bool(cols & {"count", "era", "holder"}) and ln[0][0] >= title_x - 12


def _is_separate_title(ln, order, title_x, page_rows) -> bool:
    """題名の列に語があり、最も近い通番の行から大きく離れている行は、前の作品の続きではなく別の作品。"""
    if not any(_col_of(w, order) == "title" for w in ln):
        return False
    if ln[0][3][:1] in "（(":  # 「（名物…）」で始まる行は前の題名の続き
        return False
    nearest = min(abs(r["_y"] - ln[0][1]) for r in page_rows)
    return nearest > 22


def parse_table(pages):
    """PDF の全ページから作品行を読む。戻り値: (行の list, 脚注の行テキスト)。

    作品行は通番で始まる行。通番のない行は、同じページで最も近い通番の行に付ける
    （セルが上下にまたがるため。例: 「京都文化博物館」の次の行に「（古代学協会寄贈）」）。
    表の終わり（※ や「所蔵は…」など）以降は脚注として集める。
    """
    rows: list[dict] = []
    footnotes: list[str] = []
    hdr = None
    ended = False
    for words in pages:
        h = header_of(words)
        if h:
            hdr = h
        if hdr is None:
            continue
        order = sorted(((k, v) for k, v in hdr.items() if not k.startswith("_")), key=lambda kv: kv[1])
        title_x = hdr["title"]
        body = [w for w in words if w[1] > hdr["_y"] + 6]
        page_rows: list[dict] = []
        pending: list[list] = []
        for ln in group_lines(body):
            text = "".join(w[3] for w in ln)
            if ended or FOOTNOTE_RE.match(text):
                ended = True
                footnotes.append(text)
                continue
            if SECTION_RE.match(text):  # 「第1章 菊と葵」などの章見出しは作品ではない
                continue
            first = ln[0]
            if NUMERIC_RE.match(first[3]) and first[0] < title_x - 5:
                r = {"_words": ln, "_first": first, "_order": order, "_y": first[1],
                     "_has_desig": "designation" in hdr,
                     "_has_period": bool({"front", "back", "period"} & set(hdr))}
                page_rows.append(r)
            elif page_rows and (_is_full_row(ln, order, title_x) or _is_separate_title(ln, order, title_x, page_rows)):
                # 通番のない独立した作品（題名の行が、近くの通番の行から離れている／同じ行に員数・時代・所蔵がそろう）
                page_rows.append({"_words": ln, "_first": None, "_order": order, "_y": ln[0][1],
                                  "_has_desig": "designation" in hdr, "_has_period": bool({"front", "back", "period"} & set(hdr))})
            else:
                pending.append(ln)
        for ln in pending:
            if page_rows:
                nearest = min(page_rows, key=lambda r: abs(r["_y"] - ln[0][1]))
                nearest["_words"] = nearest["_words"] + ln
        rows.extend(page_rows)
    out = []
    for r in rows:
        cells: dict[str, list] = {}
        for w in r["_words"]:
            if r["_first"] is not None and w is r["_first"]:
                cells.setdefault("no", []).append(w)
                continue
            cand = [k for k, x in r["_order"] if x <= w[0] + 12]
            col = cand[-1] if cand else "_pre"
            if col == "no":  # 通番の列に入った記号（◎ など）は題名側の前置きとして扱う
                col = "_pre"
            cells.setdefault(col, []).append(w)
        out.append({"_cells": cells, "_has_desig": r["_has_desig"], "_has_period": r["_has_period"]})
    return out, footnotes


def classify(era: str) -> str:
    t = re.sub(r"\s+", "", era)
    if not t:
        return "unknown"
    years = [int(y) for y in YEAR4_RE.findall(t)]
    if MODERN_RE.search(t) or any(y >= 1868 for y in years):
        return "post"
    if PRE_RE.search(t):
        return "pre"
    return "unknown"


def designation_of(text: str, has_column: bool) -> str | None:
    """指定の印（国宝・重要文化財など）から区分を決める。印が無くても指定欄があれば「なし」、
    指定欄も印も無ければ不明（None）。目録に指定欄が無い場合に「なし」と断定しないため。"""
    if "国宝" in text:
        return "national-treasure"
    if "重要文化財" in text or "重文" in text or "◎" in text:
        return "important-cultural-property"
    if "重要美術品" in text:
        return "important-art-object"
    return "none" if has_column else None


def period_dates(pages_text: str, start: str, end: str):
    def grab(label):
        m = re.search(label + r"[^\d]{0,4}" + DATE_RE + r"[^\d]{0,8}?[〜～~\-–]+[^\d]{0,2}" + DATE_RE, pages_text)
        if not m:
            return None
        y1 = int(m.group(1) or start[:4])
        d1 = dt.date(y1, int(m.group(2)), int(m.group(3)))
        y2 = int(m.group(4) or y1)
        d2 = dt.date(y2, int(m.group(5)), int(m.group(6)))
        if not m.group(4) and d2 < d1:
            d2 = dt.date(y2 + 1, d2.month, d2.day)
        return d1.isoformat(), d2.isoformat()

    return grab("前期展示"), grab("後期展示")


def md_iso(mo: int, d: int, start: str, end: str) -> str:
    """月日だけの表記に年を補う。会期の開始月以降は開始年、それより前は終了年。"""
    y = int(start[:4]) if mo >= int(start[5:7]) else int(end[:4])
    return dt.date(y, mo, d).isoformat()


def cell_dates(text: str, start: str, end: str):
    """期間の欄の個別会期（「10/3〜16」「10/17〜」「〜10/2」）を (開始, 終了) にする。読めなければ None。"""
    t = text.strip()
    if (m := re.fullmatch(r"(\d{1,2})/(\d{1,2})\s*[〜～~-]\s*(\d{1,2})", t)):
        return md_iso(int(m[1]), int(m[2]), start, end), md_iso(int(m[1]), int(m[3]), start, end)
    if (m := re.fullmatch(r"(\d{1,2})/(\d{1,2})\s*[〜～~-]", t)):
        return md_iso(int(m[1]), int(m[2]), start, end), end
    if (m := re.fullmatch(r"[〜～~-]\s*(\d{1,2})/(\d{1,2})", t)):
        return start, md_iso(int(m[1]), int(m[2]), start, end)
    return None


def build_items(rows, footnotes, pages_text, start, end, gallery, pdf_url, warnings):
    default_holder = None
    for f in footnotes + [pages_text]:
        m = re.search(r"所蔵はすべて([^。\n]+)。", f)
        if m:
            default_holder = m.group(1).strip()
            break
    front_dates, back_dates = period_dates(pages_text, start, end)
    items = []
    nums = []
    for r in rows:
        c = {k: join_cell(v) for k, v in r["_cells"].items()}
        no = c.get("no", "")
        nums.append(int(no) if no.isdigit() else None)
        title_raw = c.get("title", "")
        pre = c.get("_pre", "")
        title = fw(re.sub(r"^(国宝|重要文化財|重文|◎|重要美術品)\s*", "", title_raw).strip())
        desig = designation_of(" ".join([pre, c.get("designation", ""), title_raw]), r["_has_desig"])
        era = fw(re.sub(r"\s+", " ", c.get("era", "")).strip())
        artist = fw(re.sub(r"\s+", " ", c.get("artist", "")).strip() or None)
        holder_raw = c.get("holder", "").replace("★", "").strip()
        holder = fw(holder_raw or default_holder)
        count = c.get("count") or None
        if not title:
            warnings.append(f"題名なし（通番 {no}）")
            continue
        if title[:1] in "（(":
            warnings.append(f"題名が前の作品の続きに見えるため未収録（通番 {no}: {title}）")
            continue
        if not era:
            warnings.append(f"年代が読めないため未収録（通番 {no}: {title}）")
            continue
        kind = classify(era)
        if kind == "post" and not is_copy(title):
            continue
        if kind == "unknown" and not is_copy(title):
            warnings.append(f"年代が判定できないため未収録（通番 {no}: {title} / 年代: {era}）")
            continue
        front, back = c.get("front", "").strip(), c.get("back", "").strip()
        per = c.get("period", "").strip()  # 「展示期間」列: 前期 / 後期 / 通期
        if per and not (front or back):
            front = "○" if per in ("前期", "通期") else ""
            back = "○" if per in ("後期", "通期") else ""
        s_, e_ = start, end
        note = f"出品リスト通番{no}" if no else "出品リスト"
        scene = None
        dated = [d for d in (cell_dates(t, start, end) for t in (front, back) if t) if d]
        words_only = [t for t in (front, back) if t and not re.search(r"[○◯●]", t) and not cell_dates(t, start, end)]
        if len(dated) > 1:
            warnings.append(f"前期・後期の両方に日付があり判定できないため未収録（通番 {no}: {title}）")
            continue
        if words_only:
            if any(re.search(r"冊|巻き替|入れ替|半期|前後期", t) for t in words_only):
                scene = f"前期・後期で{' / '.join(words_only)}"
                note += f"。前期・後期欄「{' / '.join(words_only)}」"
            else:
                warnings.append(f"前期・後期欄の読めない記載のため未収録（通番 {no}: {title} / 欄: {' / '.join(words_only)}）")
                continue
        if dated:
            s_, e_ = dated[0]
            note += f"。個別会期の記載「{front or back}」"
        elif front or back:
            has_f = bool(re.search(r"[○◯●]", front))
            has_b = bool(re.search(r"[○◯●]", back))
            if has_f and not has_b:
                if not front_dates:
                    warnings.append(f"前期の期間が読めないため未収録（通番 {no}: {title}）")
                    continue
                s_, e_ = front_dates
                note += "。前期のみ出品"
            elif has_b and not has_f:
                if not back_dates:
                    warnings.append(f"後期の期間が読めないため未収録（通番 {no}: {title}）")
                    continue
                s_, e_ = back_dates
                note += "。後期のみ出品"
            elif has_f and has_b:
                note += "。前後期とも出品"
        elif r["_has_period"] and not scene:
            # 期間の欄があるのに印も日付も読めない: 全期間と決めつけず未収録
            warnings.append(f"前期・後期の印が読めないため未収録（通番 {no}: {title}）")
            continue
        s, e = s_, e_
        items.append({
            "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
            "volume_index": None,
            "entity_key": f"ext:{holder or '所蔵者不明'}:{title}:{artist or '作者不詳'}:0",
            "designation": desig, "title": title, "volume_or_part": count, "artist": artist,
            "era": era, "holder": holder, "gallery": gallery,
            "start_date": s, "end_date": e,
            "date_overridden_by_note": (s, e) != (start, end),
            "scene_note": scene, "raw_note": note,
            "list_number": int(no) if no.isdigit() else no or None,
        })
    # 番号の欠けは読み落としの可能性が高いので、目録ごと書き出さない
    got = sorted(n for n in nums if n is not None)
    if got and got != list(range(1, len(got) + 1)):
        missing = sorted(set(range(1, max(got) + 1)) - set(got))
        raise RuntimeError(f"通番に欠けがあるため目録全体を書き出しません（欠番: {missing[:20]}）: {pdf_url}")
    return items


def scrape_page(url: str, out_dir: Path, dry: bool = False) -> None:
    page = fetch(url)
    lines = page_lines(page)
    title = value_after(lines, "Title")
    start, end = parse_date_range(value_after(lines, "Date"))
    gallery = value_after(lines, "会場:")  # NFKC で「：」は「:」になる
    is_special = "exhi_special_post" in url
    if not is_special:
        title = f"総合展示 {title}"
    pdf = find_pdf(page, url)
    if not pdf:
        print(f"{url}: 出品目録 PDF なし（チラシのみ・準備中）。未収録", file=sys.stderr)
        return
    res = common_http.get(pdf, referer=url)
    res.raise_for_status()
    pages = pdf_pages(res.content)
    rows, footnotes = parse_table(pages)
    pages_text = nfkc("".join(w[3] for pg in pages for w in pg))
    pages_text_lines = "\n".join(" ".join(w[3] for w in ln) for pg in pages for ln in group_lines(pg))
    warnings: list[str] = []
    if not rows:
        if not any(pg for pg in pages):
            print(f"{url}: 出品リストに文字情報がありません（画像のみ）。自動では読めないため未収録", file=sys.stderr)
        else:
            print(f"{url}: 出品リストから作品を読めません（表の見出しなし）。未収録", file=sys.stderr)
        return
    items = build_items(rows, footnotes, pages_text + "\n" + pages_text_lines, start, end, gallery, pdf, warnings)
    for w in warnings:
        print(f"要確認（未収録）: {w}", file=sys.stderr)
    if not items:
        print(f"{url}: 明治以前の作品なし", file=sys.stderr)
        return
    slug = url.rstrip("/").rsplit("/", 1)[-1]
    record = {
        "schema_version": "1.0.0", "institution_code": INSTITUTION, "venue": VENUE,
        "exhibition_title": title, "is_special": is_special,
        "default_start_date": start, "default_end_date": end, "source_url": url,
        "archived_from_wayback": False,
        "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"), "items": items,
    }
    if dry:
        print(json.dumps(record, ensure_ascii=False, indent=1))
        return
    write_record(record, slug, out_dir)


def write_record(record: dict, slug: str, out_dir: Path) -> None:
    # 手作業で収録済み（同じ source_url のファイルが別名で存在）なら触らない
    for f in out_dir.glob("*.json"):
        old = json.loads(f.read_text(encoding="utf-8"))
        if old.get("source_url", "").rstrip("/") == record["source_url"].rstrip("/") and f.name != f"{slug}.json":
            print(f"{record['source_url']}: 収録済み（{f.name}）。変更なし", file=sys.stderr)
            return
    out = out_dir / f"{slug}.json"
    if out.exists():
        old = json.loads(out.read_text(encoding="utf-8"))
        key = lambda r: [(i["title"], i["artist"], i["era"], i["start_date"], i["end_date"], i["raw_note"]) for i in r["items"]]
        if key(old) == key(record):
            print(f"{out.name}: 変更なし", file=sys.stderr)
            return
        if record["default_end_date"] < dt.date.today().isoformat():
            print(f"{out.name}: 会期終了済みのため更新しません", file=sys.stderr)
            return
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out} ({len(record['items'])} items)", file=sys.stderr)


def discover() -> list[str]:
    urls: list[str] = []
    for sched in SCHEDULES:
        for m in POST_RE.finditer(fetch(sched)):
            if m.group(0) not in urls:
                urls.append(m.group(0))
    return urls


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", action="append", default=[])
    ap.add_argument("--out-dir", type=Path, default=OUT_DIR)
    ap.add_argument("--dry-run", action="store_true", help="書き出さず JSON を標準出力に出す")
    args = ap.parse_args()
    urls = args.url or discover()
    if not urls:
        raise RuntimeError("展覧会ページが見つかりません")
    for url in urls:
        scrape_page(url, args.out_dir, args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
