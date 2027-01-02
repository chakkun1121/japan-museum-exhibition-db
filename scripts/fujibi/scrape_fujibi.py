#!/usr/bin/env python3
"""東京富士美術館の展覧会の出品目録 PDF を data/fujibi/exhibitions/ に保存する。

使い方: python3 scripts/fujibi/scrape_fujibi.py

「開催中」「開催予定」「終了した展覧会」の一覧から展覧会の詳細ページを読み、会場が東京富士美術館で
出品目録（pdf_worklist）があるものを対象にする。既に data/ にある展覧会（source_url の展覧会 ID で判定）は
取得しない。ただし本スクリプトが作ったファイルで、会期がまだ終わっていないものは更新する。

目録は 1 行に 1 作品が並ぶ表だけを読む（番号が 1 から連番、作品名・制作年が取れる、途中に折り返しの
日本語行がない）。読み取りに自信が持てない目録は書き出さず、標準出力に理由を出す。
明治以降の作品、時代が確認できない作品、前期・後期だけの作品、所蔵先が読めない行は収録しない。
解説文・画像は保存しない。依存: 標準ライブラリと pdftotext（poppler-utils）。
"""

from __future__ import annotations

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

SITE = "https://fujibi.or.jp"
LISTINGS = ("current-exhibitions", "upcoming-exhibitions", "concluded-exhibitions")
OUT_DIR = ROOT / "data" / "fujibi" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
VENUE = "東京富士美術館"
HOLDER = "東京富士美術館"
MARK = "自動取得（scripts/fujibi/scrape_fujibi.py）"

ID_RE = re.compile(r"/exhibitions/(\d{10})/")
WORKLIST_RE = re.compile(r'href="([^"]*pdf_worklist/\d{10}_\d+\.pdf)"')
PERIOD_RE = re.compile(
    r"(\d{4})年(\d{1,2})月(\d{1,2})日[^～〜~\-–]*[～〜~\-–]\s*(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日")
CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")
ROW_NO = re.compile(r"\d{1,4}")
HEADING = re.compile(r"^\s*(第\s*[0-9０-９一二三四五六七八九十]+\s*章|CHAPTER|[IVXⅠ-Ⅻ]+\s*[-‐.．]|[IVXⅠ-Ⅻ]+\.)")
HEADER_WORDS = ("作品名", "作家名", "制作年", "所蔵番号", "形質", "Artist", "Title", "Date", "Inv.")
IGNORE_LINE = re.compile(r"^\s*(会期|主催|後援|協賛|助成|企画|協力|出品作品|Descriptions|\[Exhibit|凡例|※)")
POST_ERA = re.compile(r"明治|大正|昭和|平成|令和|近代|現代|20世紀")
PRE_ERA = re.compile(
    r"縄文|弥生|古墳|飛鳥|奈良|平安|鎌倉|室町|南北朝|桃山|安土|江戸|元禄|享保|天保|寛政|文化|文政|"
    r"慶長|元和|寛永|正保|慶安|承応|明暦|万治|寛文|延宝|天和|貞享|宝永|正徳|元文|寛保|延享|寛延|"
    r"宝暦|明和|安永|天明|享和|弘化|嘉永|安政|万延|文久|元治")
YEAR4 = re.compile(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(?!\d)")
CENTURY = re.compile(r"(\d{1,2})世紀")
LIFESPAN = re.compile(r"[（(]\d{4}\s*[-－–]\s*\d{4}[)）]\s*$")
PAREN = re.compile(r"[（(][^）)]*[）)]")
PARTIAL = re.compile(r"[○●]|前期|後期")
OWNER_HINT = re.compile(r"個人蔵|寄託|Private|Courtesy|Collection|コレクション")


def fetch_text(url: str) -> str:
    res = common_http.get(url)
    res.raise_for_status()
    return res.text


def clean(s: str) -> str:
    return re.sub(r"\s+", " ", H.unescape(s)).strip()


def classify(era: str) -> str:
    """'pre'（明治以前と確認できた）、'post'（明治以降）、'unknown'（確認できない）。"""
    t = unicodedata.normalize("NFKC", era or "")
    if POST_ERA.search(t):
        return "post"
    years = [int(y) for y in YEAR4.findall(t)]
    if years:
        if re.search(r"\d{4}\s*年代", t):
            return "pre" if max(years) < 1800 else "unknown"
        return "pre" if max(years) < 1868 else "post"
    centuries = [int(c) for c in CENTURY.findall(t)]
    if centuries:
        if max(centuries) <= 18:
            return "pre"
        return "post" if min(centuries) >= 20 else "unknown"
    if PRE_ERA.search(t):
        return "pre"
    return "unknown"


def parse_detail(page: str, url: str) -> dict | None:
    """詳細ページから題名・会期・会場・目録 URL を読む。東京富士美術館の会場でなければ None。"""
    m = re.search(r"<title>([^<]*)</title>", page)
    title = clean(m.group(1).split(" | ")[0]) if m else ""
    text = unicodedata.normalize("NFKC", page)
    p = re.search(r"開催期間</span>\s*([^<]*)<", text)
    if not p:
        raise RuntimeError(f"開催期間が読めません: {url}")
    d = PERIOD_RE.search(unicodedata.normalize("NFKC", p.group(1)))
    if not d:
        raise RuntimeError(f"開催期間が読めません: {url}: {p.group(1)}")
    y1, mo1, d1 = int(d.group(1)), int(d.group(2)), int(d.group(3))
    y2 = int(d.group(4)) if d.group(4) else y1
    mo2, d2 = int(d.group(5)), int(d.group(6))
    start = dt.date(y1, mo1, d1)
    end = dt.date(y2, mo2, d2)
    if end < start and not d.group(4):
        end = dt.date(y2 + 1, mo2, d2)
    v = re.search(r"会場[:：]</span>\s*([^<]*)<", text)
    venue = clean(v.group(1)) if v else ""
    worklists = sorted({urljoin(url, u) for u in WORKLIST_RE.findall(page)})
    return {"title": title, "start": start, "end": end, "venue": venue, "worklists": worklists}


def fix_kangxi(s: str) -> str:
    """康熙部首（⼗ など。PDF の文字層に出る）を通常の漢字にする。"""
    return "".join(unicodedata.normalize("NFKC", ch) if "\u2f00" <= ch <= "\u2fdf" else ch for ch in s)


def row_fields(cells: list[str]) -> tuple[str, str | None, str] | None:
    """セル列から (作品名, 作家名, 時代) を取る。時代が確認できなければ None。
    形式は「作品名 … 作家名 制作年 …」。作品名が空白で2セルに割れることがある（東海道五拾三次之内 … など）
    ので、時代の直前のセルを作家名、それより前を作品名とする。"""
    for k in range(1, len(cells)):
        c = cells[k]
        if LIFESPAN.search(c) or classify(c) == "unknown":  # 作家の生没年は時代ではない
            continue
        if k == 1:
            return clean(cells[0]), None, c
        artist = clean(PAREN.sub("", cells[k - 1])) or None
        return clean(" ".join(cells[:k - 1])), artist, c
    return None


def parse_worklist(pdf: bytes) -> tuple[list[dict] | None, str, dict]:
    """目録 PDF を読む。(収録行, 理由, 統計)。読み取れない場合は収録行が None で理由を返す。"""
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        text = subprocess.run(["pdftotext", "-layout", str(path), "-"], check=True,
                              capture_output=True, text=True).stdout
    rows: list[dict] = []
    stats = {"rows": 0, "post": 0, "partial": 0, "unknown": 0, "owner": 0}
    for raw in text.splitlines():
        line = fix_kangxi(raw.strip())
        if not line:
            continue
        cells = [c.strip() for c in re.split(r" {2,}", line) if c.strip()]
        first = unicodedata.normalize("NFKC", cells[0]) if cells else ""
        is_row = (ROW_NO.fullmatch(first) and len(cells) >= 2
                  and not any(w in line for w in HEADER_WORDS))
        if is_row:
            rows.append({"no": int(first), "cells": cells[1:], "line": line})
            continue
        if not rows:  # 表の前の前書き・凡例
            continue
        if any(w in line for w in HEADER_WORDS) or HEADING.match(line) or IGNORE_LINE.match(line):
            continue
        if not CJK.search(line):  # 英語の補足行・ページ番号
            continue
        return None, f"折り返し・想定外の日本語行があります: {line[:50]}", stats
    if not rows:
        return None, "作品行が見つかりません", stats
    nums = [r["no"] for r in rows]
    if nums != list(range(1, len(nums) + 1)):
        return None, f"出品番号が 1 から連番になりません（{nums[:3]}…{nums[-3:]}、{len(nums)} 行）", stats
    stats["rows"] = len(rows)
    out = []
    for r in rows:
        cells = r["cells"]
        if any(ROW_NO.fullmatch(unicodedata.normalize("NFKC", c)) for c in cells[1:]):
            return None, f"1 行に複数の作品がある可能性があります（出品番号 {r['no']}）", stats
        fields = row_fields(cells)
        if fields is None:
            stats["unknown"] += 1
            print(f"  時代が確認できないため未収録: No.{r['no']} {cells[0]}", file=sys.stderr)
            continue
        title, artist, era = fields
        kind = classify(era)
        if kind == "post" and not is_copy(title):
            stats["post"] += 1
            continue
        if kind == "unknown" and not is_copy(title):  # row_fields が pre/post 以外を返さないため通常は到達しない
            stats["unknown"] += 1
            continue
        if PARTIAL.search(r["line"]):
            stats["partial"] += 1
            continue
        if OWNER_HINT.search(r["line"]):
            stats["owner"] += 1
            print(f"  所蔵先が読めないため未収録: No.{r['no']} {title}", file=sys.stderr)
            continue
        out.append({"no": r["no"], "title": title, "artist": artist, "era": clean(era)})
    return out, "", stats


def item_of(r: dict, start: dt.date, end: dt.date) -> dict:
    holder = HOLDER
    return {
        "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
        "volume_index": None,
        "entity_key": f"ext:{holder}:{r['title']}:{r['artist'] or '作者不詳'}:0",
        "designation": None, "title": r["title"], "volume_or_part": None, "artist": r["artist"],
        "era": r["era"], "holder": holder, "gallery": None,
        "start_date": start.isoformat(), "end_date": end.isoformat(),
        "date_overridden_by_note": False, "scene_note": None, "raw_note": None,
        "list_number": r["no"],
    }


def exhibition_id(url: str) -> str | None:
    m = ID_RE.search(url or "")
    return m.group(1) if m else None


def existing_index() -> dict[str, tuple[Path, dict]]:
    idx = {}
    for p in sorted(OUT_DIR.glob("*.json")):
        data = json.loads(p.read_text(encoding="utf-8"))
        for key in ("source_url", "list_source_url"):
            eid = exhibition_id(data.get(key) or "")
            if eid:
                idx[eid] = (p, data)
    return idx


def process(eid: str, url: str, today: dt.date, idx: dict) -> None:
    prev = idx.get(eid)
    if prev:
        path, old = prev
        ours = (old.get("list_status") or "").startswith(MARK)
        if not (ours and dt.date.fromisoformat(old["default_end_date"]) >= today):
            print(f"{eid}: 収録済み（{path.name}）")
            return
    page = fetch_text(url)
    det = parse_detail(page, url)
    if VENUE not in det["venue"]:
        print(f"{eid}: 会場が東京富士美術館ではないため対象外（{det['venue']}）")
        return
    if not det["worklists"]:
        print(f"{eid}: 出品目録（PDF）なし（{det['title']}）")
        return
    items, reasons, partial_total = [], [], 0
    for wl in det["worklists"]:
        res = common_http.get(wl, referer=url)
        res.raise_for_status()
        rows, reason, st = parse_worklist(res.content)
        partial_total += st["partial"]
        if rows is None:
            reasons.append(reason)
            continue
        items.extend(item_of(r, det["start"], det["end"]) for r in rows)
    if reasons:
        print(f"{eid}: 目録を読み取れないため未収録（{det['title']}）: {'; '.join(reasons)}", file=sys.stderr)
        return
    if not items:
        print(f"{eid}: 明治以前の作品なし（{det['title']}）")
        return
    note = "出品目録（PDF）から、明治以前の作品のみ収録"
    if partial_total:
        note += f"。前期・後期だけの作品 {partial_total} 件は未収録"
    record = {
        "schema_version": "1.0.0", "institution_code": "fujibi", "venue": VENUE,
        "exhibition_title": det["title"], "is_special": False,
        "default_start_date": det["start"].isoformat(), "default_end_date": det["end"].isoformat(),
        "source_url": url, "archived_from_wayback": False,
        "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"),
        "list_source_url": det["worklists"][0], "list_status": f"{MARK}。{note}",
        "items": items,
    }
    out = OUT_DIR / f"{eid}.json"
    if prev:
        out = prev[0]
        old = prev[1]
        if [(i["title"], i["artist"], i["era"]) for i in old["items"]] == \
                [(i["title"], i["artist"], i["era"]) for i in items] and old["list_status"] == record["list_status"]:
            print(f"{out.name}: 変更なし")
            return
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out} ({len(items)} items, {det['title']})")


def main() -> int:
    today = dt.datetime.now(JST).date()
    ids: dict[str, str] = {}
    for name in LISTINGS:
        page = fetch_text(f"{SITE}/exhibitions/{name}/")
        for m in ID_RE.finditer(page):
            ids.setdefault(m.group(1), f"{SITE}/exhibitions/{m.group(1)}/")
    if not ids:
        raise RuntimeError("展覧会の一覧から ID を読めません")
    idx = existing_index()
    for eid, url in ids.items():
        process(eid, url, today, idx)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
