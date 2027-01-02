#!/usr/bin/env python3
"""石川県立美術館の展覧会（コレクション展・前田育徳会尊經閣文庫分館の展示など）の作品リスト（PDF）を
data/ishikawa/exhibitions/ に保存する。

使い方:
  python3 scripts/ishikawa/scrape_ishikawa.py
  python3 scripts/ishikawa/scrape_ishikawa.py --out-dir DIR --no-manual-check   （検証用。一時ディレクトリに出す）

展覧会一覧（/exhibition/）にリンクされた、会期が終わっていない展覧会の詳細ページを読み、そこに
リンクされた作品リスト PDF（pdftotext -layout で読む）から明治以前と確認できた作品を収録する。

- 制作年代が明治以降、または年代を確認できない作品は収録しない（件数と該当行を標準エラーに出す）。
- 制作年代が「19世紀」だけのものは明治の可能性があるため収録せず警告する（既存の手作業データと同じ扱い）。
- 作品リストから 1 行も読めないページは書かず、警告して次へ進む。
- 同じ会期・同じ URL で手作業の収録済みファイルがあれば書き出さない（重複防止）。
- 会期中・会期前のファイルは再取得して上書きする。会期終了後は取得しない。
- 作品解説文・画像は保存しない。PDF と HTML はリポジトリに置かない（一時ディレクトリで処理する）。

依存: 標準ライブラリと pdftotext（poppler-utils）。OCR・LLM は使わない。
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

TOP_URL = "https://www.ishibi.pref.ishikawa.jp/exhibition/"
OUT_DIR = ROOT / "data" / "ishikawa" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
VENUE = "石川県立美術館"
HOLDER = "石川県立美術館"
# 会場が別の施設の展示は、館蔵扱いにせず所蔵者を施設の法人名にする（既存の手作業データと同じ）
HOLDER_BY_SITE = {"前田育徳会尊經閣文庫分館": "公益財団法人前田育徳会"}

DETAIL_RE = re.compile(r'href="(https://www\.ishibi\.pref\.ishikawa\.jp/exhibition/exhibition-[^"]+?/)"')
PDF_RE = re.compile(r'href="([^"]+\.pdf)"')
ROW_RE = re.compile(r"^ {0,4}(\d{1,3}) +(\S.*)$")  # 行頭の目録番号で始まる作品行
GALLERY_HEAD_RE = re.compile(r"^第(\d+)展示室(?![・、と])")
SPLIT_RE = re.compile(r"\s{2,}")
BUNYA = {"油彩画", "水彩画", "日本画", "版画", "彫塑", "書", "陶磁", "漆工", "染織", "金工", "木竹工", "人形", "截金", "工芸"}
DESIG_RE = re.compile(r"^(国宝|重要文化財|重要美術品|[^\s]{1,3}指定文化財)$")
DESIG_MAP = {"国宝": "national-treasure", "重要文化財": "important-cultural-property", "重要美術品": "important-art-object"}
# 制作年代の欄かどうか判定する語（年・時代・世紀・元号・西暦など）
ERA_TOKEN_RE = re.compile(r"(世紀|時代|年|c\.|明治|大正|昭和|平成|令和|江戸|室町|鎌倉|桃山|安土|平安|奈良|飛鳥|縄文|弥生|古墳|^\d{4}$)")
MODERN_RE = re.compile(r"(明治|大正|昭和|平成|令和|近代|現代)")
PRE_NAME_RE = re.compile(r"(江戸|室町|鎌倉|桃山|安土|平安|奈良|飛鳥|縄文|弥生|古墳)")


class Unreadable(RuntimeError):
    """ページや PDF の構造が読めない（そのページは書かず、次へ進む）。"""


def norm(s: str | None) -> str | None:
    if s is None:
        return None
    s = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", s)).strip()
    return s or None


def classify(era: str) -> str:
    """制作年代の文字列を 'pre'（明治以前と確認できた）/ 'post' / 'unknown' に分ける。"""
    t = re.sub(r"\s+", "", unicodedata.normalize("NFKC", era))
    if MODERN_RE.search(t):
        return "post"
    years = [int(y) for y in re.findall(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(?!\d)", t)]
    if years:
        return "post" if max(years) >= 1868 else "pre"
    if PRE_NAME_RE.search(t):
        return "pre"
    nums = [int(n) for grp in re.findall(r"(\d{1,2})(?:～(\d{1,2}))?世紀", t) for n in grp if n]
    if not nums:
        return "unknown"
    if max(nums) >= 20:
        return "post"
    if max(nums) == 19:
        return "unknown"  # 19世紀だけでは江戸か明治か決まらない
    return "pre"


def designation_of(desig: str | None) -> str | None:
    if not desig:
        return None
    return DESIG_MAP.get(desig, "none")


def pdf_text(pdf: bytes) -> str:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        s = subprocess.run(["pdftotext", "-layout", str(path), "-"], check=True,
                           capture_output=True, text=True).stdout
    return s.replace("\f", "\n")


def parse_list(text: str, page_gallery: str | None, default_holder: str, start: str, end: str,
               warn) -> tuple[list[dict], int]:
    """作品リスト PDF のテキストから、明治以前の作品を items にする。戻り値: (items, 明治以降の件数)。"""
    rows: list[dict] = []
    gallery = None
    artist_first = False
    section_head = None  # 表の直前の見出し（例: 「古九谷」）。作者等の欄が無い表では作者名になる
    section_artist = None
    for line in text.split("\n"):
        if not line.strip():
            continue
        s = norm(line)
        if "作品名" in s and ("No" in s or "作者" in s or "分野" in s):  # 表の見出し行
            artist_first = "作者" in s and s.index("作者") < s.index("作品名")
            section_artist = None if "作者" in s else section_head
            continue
        if "発行日" in s or s.startswith("※"):
            continue
        indented = line.startswith(" " * 5)
        if not indented:  # 行頭の見出し（展示室名・分野名など）
            g = GALLERY_HEAD_RE.match(s)
            if g:
                gallery = f"第{g.group(1)}展示室"
                section_head = None
                continue
            m = ROW_RE.match(line)
            if m:
                rows.append({"no": m.group(1), "cells": [m.group(2)], "gallery": gallery,
                             "artist_first": artist_first, "section_artist": section_artist,
                             "raw": line.strip()})
            else:
                section_head = s
            continue
        # 字下げされた行: 直前の作品の続き（作品名の2行目・年代など）。指定だけの行は無視する
        if not rows or DESIG_RE.match(s):
            continue
        rows[-1]["cells"].append(s)
        rows[-1]["raw"] += " / " + s

    items: list[dict] = []
    post = 0
    for r in rows:
        raw = r["raw"]
        toks = [t for t in SPLIT_RE.split(r["cells"][0].strip()) if t]
        cont_titles: list[str] = []
        for c in r["cells"][1:]:
            for p in [t for t in SPLIT_RE.split(c.strip()) if t]:
                (toks if ERA_TOKEN_RE.search(p) or DESIG_RE.match(p) else cont_titles).append(p)
        desig = None
        body: list[str] = []
        for t in toks:
            if DESIG_RE.match(t):
                desig = desig or t
            else:
                body.append(t)
        if body and body[0] in BUNYA:  # 分野の欄
            body = body[1:]
        merged: list[str] = []
        for t in body:  # 「銘 ○○」は直前の作品名の一部
            if merged and t.startswith("銘") and not ERA_TOKEN_RE.search(t):
                merged[-1] += " " + t
            else:
                merged.append(t)
        ei = next((i for i, t in enumerate(merged) if ERA_TOKEN_RE.search(t)), None)
        if ei is None:
            warn(f"制作年代を読めず（未収録）: {raw}")
            continue
        pre, era, after = merged[:ei], merged[ei], merged[ei + 1:]
        cls = classify(era)
        if cls == "post" and not is_copy(*pre):
            post += 1
            continue
        if cls == "unknown" and not is_copy(*pre):
            warn(f"制作年代を確認できず（未収録）: {raw}")
            continue
        sa = r.get("section_artist")
        if len(pre) == 1 and sa and pre[0].endswith(" " + sa):
            # 作者等の欄が無い表（例:「古九谷」）。作品名と作者名が1つの区切りになっている
            pre = [pre[0][: -len(sa) - 1], sa]
        if len(pre) == 1:
            ti, artist = 0, None
        elif len(pre) == 2:
            ti = 1 if r["artist_first"] else 0
            artist = pre[1 - ti]
        else:
            warn(f"作品名・作者の欄を判別できず（未収録）: {raw}")
            continue
        title = norm(" ".join([pre[ti]] + cont_titles))
        holder: str | None = default_holder
        for t in after:  # 所蔵の欄（「○○蔵」）
            if "個人蔵" in t or "寄託" in t:
                holder = None
            elif re.fullmatch(r".+蔵", t):
                holder = norm(t[:-1])
        designation = norm(desig)
        items.append({
            "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
            "volume_index": None,
            "entity_key": f"ext:{holder or '所蔵者不明'}:{title}:{norm(artist) or '作者不詳'}:0",
            "designation": designation_of(designation),
            "title": title, "volume_or_part": None, "artist": norm(artist),
            "era": norm(era), "holder": holder, "gallery": r["gallery"] or page_gallery,
            "start_date": start, "end_date": end,
            "date_overridden_by_note": False, "scene_note": None,
            "raw_note": designation, "list_number": int(r["no"]),
        })
    return items, post


def page_info(page_html: str) -> dict:
    body = re.sub(r"(?s)<(script|style).*?</\1>", "", page_html)
    lines = [l.strip() for l in H.unescape(re.sub(r"<[^>]+>", "\n", body)).split("\n") if l.strip()]
    crumbs = [k for k, l in enumerate(lines) if l == "展覧会"]
    if len(crumbs) < 2 or crumbs[1] + 1 >= len(lines):
        raise Unreadable("展覧会名を読めません")
    name = lines[crumbs[1] + 1]
    try:
        j = lines.index("会期")
        k = lines.index("会場")
    except ValueError as e:
        raise Unreadable("会期・会場の欄が見つかりません") from e
    m = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日[^～]*～\s*(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日",
                  " ".join(lines[j + 1:j + 4]))
    if not m:
        raise Unreadable(f"会期を読めません: {' '.join(lines[j + 1:j + 4])}")
    y1, mo1, d1, mo2, d2 = (int(m.group(n)) for n in (1, 2, 3, 5, 6))
    y2 = int(m.group(4)) if m.group(4) else y1 + ((mo2, d2) < (mo1, d1))
    site = lines[k + 1]
    return {
        "name": name,
        "start": dt.date(y1, mo1, d1).isoformat(),
        "end": dt.date(y2, mo2, d2).isoformat(),
        "site": site,
        "is_special": "特別展" in name,
    }


def covered_by_manual(out_dir: Path, target: Path, start: str, end: str, urls: set[str]) -> str | None:
    """同じ会期で、同じ URL を出典にした別ファイル（手作業で収録したもの）があれば、そのファイル名を返す。"""
    for f in sorted(out_dir.glob("*.json")):
        if f == target:
            continue
        d = json.loads(f.read_text(encoding="utf-8"))
        if d.get("default_start_date") != start or d.get("default_end_date") != end:
            continue
        if {d.get("source_url"), d.get("list_source_url")} & urls:
            return f.name
    return None


def scrape_page(url: str, today: dt.date, out_dir: Path, manual_check: bool, now: str) -> None:
    page = common_http.get(url)
    page.raise_for_status()
    info = page_info(page.text)
    if dt.date.fromisoformat(info["end"]) < today:
        print(f"{url}: 会期終了（取得しない）")
        return
    pdfs = [u for u in dict.fromkeys(PDF_RE.findall(page.text)) if "nenkan" not in u]
    if not pdfs:
        print(f"{url}: 出品リストなし")
        return
    target = out_dir / f"{info['start'].replace('-', '')}_{info['end'].replace('-', '')}_{url.rstrip('/').rsplit('/', 1)[-1]}.json"
    if manual_check:
        covered = covered_by_manual(out_dir, target, info["start"], info["end"], {url, *pdfs})
        if covered:
            print(f"{url}: 手作業で収録済み（{covered}）のため書き出さない")
            return
    default_holder = HOLDER_BY_SITE.get(info["site"], HOLDER)
    items: list[dict] = []
    post_total = 0
    warnings: list[str] = []

    def warn(msg: str) -> None:
        warnings.append(msg)
        print(msg, file=sys.stderr)

    for pdf in pdfs:
        res = common_http.get(pdf, referer=url)
        res.raise_for_status()
        text = pdf_text(res.content)
        if "作品名" not in text:
            print(f"{pdf}: 作品リストではないため飛ばす", file=sys.stderr)
            continue
        got, post = parse_list(text, info["site"], default_holder, info["start"], info["end"], warn)
        items += got
        post_total += post
        print(f"{pdf}: 明治以降 {post} 件を除外、明治以前 {len(got)} 件")
    if not items:
        print(f"{url}: 明治以前の作品なし")
        return
    record = {
        "schema_version": "1.0.0", "institution_code": "ishikawa", "venue": VENUE,
        "exhibition_title": info["name"], "is_special": info["is_special"],
        "default_start_date": info["start"], "default_end_date": info["end"],
        "source_url": url, "archived_from_wayback": False, "scraped_at": now,
        "list_source_url": pdfs[0] if len(pdfs) == 1 else None,
        "list_status": ("公式サイトの作品リスト PDF から明治以前と確認できた作品を収録。"
                        "明治以降・年代不明・19世紀のみの作品は対象外。"
                        f"PDF は {len(pdfs)} 件"),
        "items": items,
    }
    if target.exists():
        old = json.loads(target.read_text(encoding="utf-8"))
        key = lambda r: [(i["title"], i["artist"], i["era"], i["gallery"], i["holder"]) for i in r["items"]]
        if key(old) == key(record):
            print(f"{target.name}: 変更なし")
            return
    out_dir.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {target} ({len(items)} items, 警告 {len(warnings)} 件)")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", type=Path, default=OUT_DIR)
    ap.add_argument("--no-manual-check", action="store_true", help="手作業データとの重複判定をしない（検証用）")
    args = ap.parse_args()
    today = dt.datetime.now(JST).date()
    now = dt.datetime.now(JST).isoformat(timespec="seconds")
    index = common_http.get(TOP_URL)
    index.raise_for_status()
    urls = list(dict.fromkeys(DETAIL_RE.findall(index.text)))
    if not urls:
        raise RuntimeError("展覧会一覧に展覧会の詳細ページへのリンクがありません")
    failed = 0
    for url in urls:
        try:
            scrape_page(url, today, args.out_dir, not args.no_manual_check, now)
        except common_http.Forbidden:
            raise
        except (Unreadable, subprocess.CalledProcessError, RuntimeError) as e:
            failed += 1
            print(f"{url}: 読めませんでした（書き出さない）: {e}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
