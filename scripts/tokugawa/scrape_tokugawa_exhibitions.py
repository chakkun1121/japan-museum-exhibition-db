#!/usr/bin/env python3
"""徳川美術館の展覧会ページから「展示作品リスト」PDF を読み、data/tokugawa/exhibitions/ に保存する。

使い方:
  python3 scripts/tokugawa/scrape_tokugawa_exhibitions.py
      展覧会ページ（exhibitions-sitemap.xml）を見て、まだ収録していない展覧会だけを追加する。
      自分が作った既存ファイルのうち、会期が終わっていないものは目録の変更を反映する。
  python3 scripts/tokugawa/scrape_tokugawa_exhibitions.py --url PAGE --out DIR --no-skip
      検証用。指定ページだけを見て DIR に書き出す（収録済み・共催の判定をしない）。

収録判定: 展覧会ページの URL、または会期（開始日・終了日）が一致する既存ファイルがあれば飛ばす
（手作業で収録済みのファイルは上書きしない）。data/hosa/exhibitions/ に同じ会期の展覧会がある
場合は、名古屋市蓬左文庫との共催として飛ばす（蓬左側で収録済み）。

読み取りに自信が持てない目録（番号が 1 から連番にならない、作品名・時代が読めない、所蔵者欄が
読めない等）は書き出さず、理由を標準出力に出す。明治以降の作品は除外し、時代が確認できない作品は
入れない。解説文・画像は保存しない。PDF は一時ディレクトリで読み、リポジトリには置かない。
依存: 標準ライブラリと pdftotext（poppler-utils）。
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import re
import statistics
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

SITEMAP_URL = "https://www.tokugawa-art-museum.jp/exhibitions-sitemap.xml"
EXHIBITIONS_URL = "https://www.tokugawa-art-museum.jp/exhibitions/"
OUT_DIR = ROOT / "data" / "tokugawa" / "exhibitions"
HOSA_DIR = ROOT / "data" / "hosa" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
HOLDER = "徳川美術館"
HOLDER_MAP = {"蓬左": "名古屋市蓬左文庫", "蓬左文庫": "名古屋市蓬左文庫", "個人": "個人蔵",
              "林政": "徳川林政史研究所", "黎明会": "徳川黎明会"}
DESIG = {"◉": "national-treasure", "⦿": "national-treasure", "◎": "important-cultural-property",
         "〇": "important-art-object", "○": "important-art-object", "◯": "important-art-object"}
MARKS = {"◉", "⦿", "◎", "〇", "○", "◯", "＊", "*", "＊＊"}
MODERN = re.compile(r"明治|大正|昭和|平成|令和|近代|現代|20世紀")
ARTIST_RE = re.compile(r"^(.{1,30}?(?:筆|画|作|著|撰|製|写|書|刻|編|訳|述))(?=\s|$)")
OWN_NAME = re.compile(r"^\d{6}_[0-9a-f]{8}\.json$")  # このスクリプトが付ける名前（手作業のファイルは slug 名）
WORD = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>')


class Skip(Exception):
    """読み取りに自信が持てない。書き出さず、理由を出して次へ進む。"""


# ---------- 展覧会ページ ----------

def exhibition_urls() -> list[str]:
    res = common_http.get(SITEMAP_URL)
    res.raise_for_status()
    locs = re.findall(r"<loc>(.*?)</loc>", res.text)
    return [u for u in locs if u.startswith(EXHIBITIONS_URL) and u != EXHIBITIONS_URL]


def page_info(page: str) -> tuple[str, str, str, str]:
    """<title> から (作品ページの見出し, 区分, 開始日, 終了日) を読む。
    <title> は「展覧会名 - 企画展 (2024.11.09-2024.12.15) - 名古屋・徳川美術館 | ...」の形。"""
    m = re.search(r"<title>(.*?)</title>", page, re.S)
    t = unicodedata.normalize("NFC", html.unescape(m[1])) if m else ""
    segs = [s.strip() for s in t.split(" - ")]
    title = segs[0] if segs else ""
    cat = re.sub(r"\s*[(（].*$", "", segs[1]).strip() if len(segs) > 1 else ""
    d = re.search(r"(20\d\d)\.(\d{2})\.(\d{2})\s*-\s*(20\d\d)\.(\d{2})\.(\d{2})",
                  unicodedata.normalize("NFKC", t))
    if not d or not title:
        raise Skip("<title> から会期が読めません")
    start = f"{d[1]}-{d[2]}-{d[3]}"
    end = f"{d[4]}-{d[5]}-{d[6]}"
    return title, cat, start, end


def list_pdf_urls(page: str, page_url: str) -> list[str]:
    found: list[str] = []
    for href, txt in re.findall(r'<a [^>]*href="([^"]+\.pdf)"[^>]*>(.*?)</a>', page, re.S):
        label = html.unescape(re.sub(r"<[^>]+>", "", txt)).strip()
        if "展示作品リスト" in label and "チラシ" not in label:
            url = urllib.parse.urljoin(page_url, html.unescape(href))
            url = urllib.parse.quote(url, safe=":/?=&%#")  # 非 ASCII の URL を urllib で扱うため
            if url not in found:
                found.append(url)
    return found


# ---------- 出品リスト PDF（語の座標で列を分ける） ----------

def bbox_pages(pdf: Path) -> list[list[tuple[float, float, float, float, str]]]:
    out = subprocess.run(["pdftotext", "-bbox", str(pdf), "-"], check=True,
                         capture_output=True, text=True).stdout
    return [[(float(a), float(b), float(c), float(d), html.unescape(t).strip())
             for a, b, c, d, t in WORD.findall(p)] for p in out.split("<page ")[1:]]


def classify(t: str) -> str | None:
    if re.match(r"^(No|№|番号)", t):
        return "num"
    if t.startswith("指定"):
        return "mark"
    if t.startswith(("作品名", "作家名")):
        return "title"
    if "期間" in t or "展示替" in t:
        return "period"
    if "所蔵" in t:
        return "holder"
    if t.startswith("時代"):
        return "era"
    if t.startswith(("世紀", "年代", "年号")):
        return "century"
    if any(k in t for k in ("所用", "伝来", "作者", "作家", "寄贈", "所有")):
        return "owner"
    return None


def header_of(words):
    for _, y0, _, _, t in words:
        if t.startswith(("作品名", "作家名")):
            cols: dict[str, float] = {}
            for bx, by, _, _, bt in sorted(w for w in words if abs(w[1] - y0) < 8):
                k = classify(bt)
                if k and k not in cols:
                    cols[k] = bx
            if "title" in cols and ("num" in cols or "mark" in cols):
                return y0, cols
    return None


def join(parts: list[tuple[float, float, str]]) -> str:
    """(y, x, 文字) を読む順に連結する。同じ行で離れた語の間には空白を入れる。"""
    parts = sorted(parts, key=lambda p: (round(p[0]), p[1]))
    out, last = "", None
    for y, x, t in parts:
        if last is None:
            out = t
        elif abs(y - last[0]) < 2.5:
            out += (" " if x - last[2] > 2.0 else "") + t
        else:
            out += " " + t
        last = (y, x, x + 9 * len(t))  # 文字幅は 9pt と見て語末を推定
    return unicodedata.normalize("NFKC", out).strip()


def parse_rows(pdf: Path) -> list[dict]:
    rows: list[dict] = []
    hdr = None
    for words in bbox_pages(pdf):
        h = header_of(words)
        if h:
            hdr = h
        if not hdr:
            continue
        hy, cols = hdr
        cols = dict(cols)
        cols.setdefault("num", 0.0)
        title_x = cols["title"]
        mark_x = cols.get("mark")
        num_limit = (mark_x if mark_x is not None else title_x) - 2
        keys = sorted(cols.items(), key=lambda kv: kv[1])
        data = sorted([w for w in words if w[1] > hy + 6 and w[4]], key=lambda w: (round(w[1]), w[0]))
        lines: list[dict] = []
        for w in data:
            if lines and abs(lines[-1]["y"] - w[1]) < 2.5:
                lines[-1]["w"].append(w)
            else:
                lines.append({"y": w[1], "w": [w]})
        for ln in lines:
            ln["w"].sort(key=lambda w: w[0])
            ln["first"] = ln["w"][0]
        anchors = [ln for ln in lines if ln["first"][4].isdigit() and ln["first"][0] < num_limit
                   and len(ln["first"][4]) <= 3]
        if not anchors:
            continue
        gaps = [b["y"] - a["y"] for a, b in zip(anchors, anchors[1:])]
        med = statistics.median(gaps) if gaps else 30.0
        max_d = max(0.9 * med, 35.0)
        target = {id(a): {"num": a["first"][4], "cells": []} for a in anchors}
        for ln in lines:
            if any(ln is a for a in anchors):
                tgt, cell_words, y_for = ln, ln["w"][1:], None
            else:
                f = ln["first"]
                if f[4].startswith(("＃", "#")):
                    continue  # 「＃クセがすごい」などの分類タグ
                if f[0] < title_x - 8 and f[4] not in MARKS and not f[4].isdigit():
                    continue  # 章見出し・注記
                near = min(anchors, key=lambda a: abs(a["y"] - ln["y"]))
                if abs(near["y"] - ln["y"]) > max_d:
                    continue
                tgt, cell_words, y_for = near, ln["w"], True
            for w in cell_words:
                x, y, t = w[0], w[1], w[4]
                if mark_x is not None and x < title_x - 10 and t in MARKS:
                    col = "mark"
                else:
                    col = "title"
                    for k, kx in keys:
                        if k != "num" and x + 10 >= kx:
                            col = k
                target[id(tgt)]["cells"].append((col, ln["y"] if y_for else y, x, t))
        for a in anchors:
            tr = target[id(a)]
            byc: dict[str, list[tuple[float, float, str]]] = {}
            for col, y, x, t in tr["cells"]:
                byc.setdefault(col, []).append((y, x, t))
            rows.append({"num": tr["num"], "cells": {k: join(v) for k, v in byc.items()}})
    return rows


# ---------- 作品行の組み立て（QA を通ったものだけ返す） ----------

def build_items(rows: list[dict], start: str, end: str) -> tuple[list[dict], dict]:
    if not rows:
        raise Skip("出品リストから作品行を読めません（列見出しが見つからない）")
    nums = [int(r["num"]) for r in rows]
    if nums != list(range(1, len(nums) + 1)):
        raise Skip(f"番号が 1 から連番になりません（{nums[:5]}…{nums[-3:]}、{len(nums)} 行）")
    items: list[dict] = []
    seen: dict[str, int] = {}
    modern = 0
    for r in rows:
        c = r["cells"]
        num = r["num"]
        title = c.get("title", "").strip()
        if not title:
            raise Skip(f"作品名が読めません（No.{num}）")
        period = c.get("period", "").strip()
        era = unicodedata.normalize("NFKC", " ".join(x for x in (c.get("era", ""), c.get("century", "")) if x)).strip()
        if not era:
            raise Skip(f"時代が読めません（No.{num} {title}）")
        years = [int(y) for y in re.findall(r"(?<!\d)(\d{4})(?!\d)", era)]
        if (MODERN.search(era) or any(y >= 1868 for y in years)) and not is_copy(title):
            modern += 1
            continue
        owner = c.get("owner", "").strip() or None
        holder_raw = c.get("holder", "").replace("＊", "").replace("以上", "").strip()
        if not holder_raw and "※" in period:
            holder_raw = "蓬左"  # 所蔵欄が空で期間欄に「※」があるものは蓬左文庫（凡例）
        holder = HOLDER_MAP.get(holder_raw, holder_raw) or HOLDER  # 所蔵欄が空なら徳川美術館（PDF の注記）
        for pre in (HOLDER, "名古屋市蓬左文庫"):
            if holder.startswith(pre):
                holder = pre
        holder = holder.replace(" ", "")
        if len(holder) <= 2:
            raise Skip(f"所蔵者欄が読めません（No.{num}: {holder_raw}）")
        st, en, overridden = start, end, False
        m = re.search(r"(\d{1,2})[/.](\d{1,2})\s*[～~〜-]\s*(\d{1,2})[/.](\d{1,2})",
                      unicodedata.normalize("NFKC", period))
        if m:
            sm = int(start[5:7])
            d1 = dt.date(int(start[:4]) + (int(m[1]) < sm), int(m[1]), int(m[2]))
            d2 = dt.date(d1.year + (int(m[3]) < int(m[1])), int(m[3]), int(m[4]))
            if not (dt.date.fromisoformat(start) <= d1 <= d2 <= dt.date.fromisoformat(end)):
                raise Skip(f"個別の展示期間が会期の外です（No.{num}: {period}）")
            st, en, overridden = d1.isoformat(), d2.isoformat(), True
        artist = None
        if owner:
            am = ARTIST_RE.match(owner)
            if am:
                artist = am.group(1)
        key = f"ext:{holder}:{title}:{artist or '作者不詳'}:0"
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 1:
            key = f"{key}#{seen[key] - 1}"
        items.append({
            "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
            "volume_index": None, "entity_key": key,
            "designation": next((v for k, v in DESIG.items() if k in c.get("mark", "")), "none"),
            "title": title, "volume_or_part": None, "artist": artist, "era": era, "holder": holder,
            "gallery": None, "start_date": st, "end_date": en, "date_overridden_by_note": overridden,
            "scene_note": None, "raw_note": " ".join(x for x in (owner, period) if x) or None,
            "list_number": num,
        })
    return items, {"rows": len(rows), "modern_excluded": modern}


# ---------- 収録済みの判定 ----------

def scan_records(out_dir: Path) -> tuple[dict[str, dict], dict[tuple[str, str], str]]:
    by_url: dict[str, dict] = {}
    by_dates: dict[tuple[str, str], str] = {}
    today = dt.datetime.now(JST).date().isoformat()
    for f in sorted(out_dir.glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        url = unicodedata.normalize("NFC", urllib.parse.unquote(d.get("source_url", "")))
        own = bool(OWN_NAME.match(f.name)) and d.get("default_end_date", "") >= today
        by_url[url] = {"file": f, "own": own}
        by_dates[(d.get("default_start_date"), d.get("default_end_date"))] = url
    return by_url, by_dates


def hosa_dates(hosa_dir: Path) -> set[tuple[str, str]]:
    out = set()
    for f in hosa_dir.glob("*.json"):
        d = json.loads(f.read_text(encoding="utf-8"))
        out.add((d.get("default_start_date"), d.get("default_end_date")))
    return out


# ---------- 本体 ----------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", action="append", help="見る展覧会ページ（省略時はサイトマップの全展覧会）")
    ap.add_argument("--out", default=str(OUT_DIR), help="出力先ディレクトリ")
    ap.add_argument("--no-skip", action="store_true", help="収録済み・蓬左共催の判定をしない（検証用）")
    args = ap.parse_args()
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    pages = args.url or exhibition_urls()
    by_url, by_dates = ({}, {}) if args.no_skip else scan_records(OUT_DIR)
    hosa = set() if args.no_skip else hosa_dates(HOSA_DIR)
    written = 0
    for page_url in pages:
        key = unicodedata.normalize("NFC", urllib.parse.unquote(page_url))
        rec = by_url.get(key)
        if rec and not rec["own"]:
            print(f"収録済み（手作業など）: {key}")
            continue
        page_url = urllib.parse.quote(page_url, safe=":/?=&%#")  # 非 ASCII は urllib（ヘッダ含む）で送れない
        res = common_http.get(page_url)
        if res.status_code == 404:
            print(f"404 のため飛ばす: {key}")
            continue
        res.raise_for_status()  # 403・5xx などはここで止める（回避しない）
        text = res.text
        try:
            title, cat, start, end = page_info(text)
        except Skip as e:
            print(f"要確認（未収録）: {key}: {e}")
            continue
        if not args.no_skip:
            if (start, end) in hosa:
                print(f"蓬左文庫との共催（data/hosa に収録済み）: {title} ({start}〜{end})")
                continue
            dup = by_dates.get((start, end))
            if dup and dup != key:
                print(f"同じ会期の収録済みファイルあり: {title} ({start}〜{end})")
                continue
        pdfs = list_pdf_urls(text, page_url)
        if not pdfs:
            print(f"出品リストなし（未収録）: {title} ({start}〜{end})")
            continue
        if len(pdfs) > 1:
            print(f"展示作品リストが複数あるため未収録（要確認）: {title} ({start}〜{end}): {pdfs}")
            continue
        pres = common_http.get(pdfs[0], referer=page_url)
        if pres.status_code == 404:
            print(f"出品リストが 404（未収録）: {title}")
            continue
        pres.raise_for_status()
        if pres.content[:4] != b"%PDF":
            print(f"PDF ではありません（未収録）: {title}")
            continue
        with tempfile.TemporaryDirectory() as d:
            pdf = Path(d, "list.pdf")
            pdf.write_bytes(pres.content)
            try:
                items, info = build_items(parse_rows(pdf), start, end)
            except Skip as e:
                print(f"要確認（未収録）: {title} ({start}〜{end}): {e}")
                continue
        if not items:
            print(f"明治以前の作品なし: {title} ({start}〜{end})")
            continue
        record = {
            "schema_version": "1.0.0", "institution_code": "tokugawa", "venue": HOLDER,
            "exhibition_title": f"{cat} {title}".strip(), "is_special": True,
            "default_start_date": start, "default_end_date": end,
            "source_url": key, "list_source_url": urllib.parse.unquote(pdfs[0]),
            "archived_from_wayback": False,
            "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"), "items": items,
        }
        if rec:
            out = rec["file"]
        else:
            out = out_dir / f"{start[:4]}{start[5:7]}_{hashlib.sha1(key.encode()).hexdigest()[:8]}.json"
        if out.exists():
            old = json.loads(out.read_text(encoding="utf-8"))
            sig = lambda r: [(i["title"], i["holder"], i["start_date"], i["end_date"], i["list_number"])
                             for i in r["items"]]
            if sig(old) == sig(record):
                print(f"変更なし: {out.name}")
                continue
        out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        written += 1
        print(f"wrote {out} ({len(items)} items; 読んだ行 {info['rows']}、明治以降 {info['modern_excluded']} 件除外)")
    print(f"追加・更新 {written} 件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
