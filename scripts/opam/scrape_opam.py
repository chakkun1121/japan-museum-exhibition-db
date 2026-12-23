#!/usr/bin/env python3
"""大分県立美術館（opam）のコレクション展の出品目録を data/opam/exhibitions/ に保存する。

使い方: python3 scripts/opam/scrape_opam.py

- 展覧会一覧（開催中・開催予定・開催終了）から展覧会ページを集め、タイトルに「コレクション展」を含むものだけを対象にする。
- 展覧会ページに載っている「出品目録」PDF を読む。PDF は一時ディレクトリで処理し、保存しない。
- 既存ファイルの source_url / list_source_url と一致するものには触らない（手作業の収録分を守る）。
- 読み取りが怪しい（番号が飛ぶ、表の列が揃わない、会期が読めない）場合は書き出さず警告だけ出す。
- 明治以降の作品は除外。制作年が読めない（制作年不詳など）作品は時代が確認できないので入れない。
- 目録に所蔵欄はない。*印（寄託品）は所蔵者不明、それ以外は大分県立美術館の作品とみなし、raw_note に明記する。
- 解説文・画像・PDF 本体は保存しない。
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
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import common_http  # noqa: E402

BASE = "https://www.opam.jp"
LIST_URLS = [f"{BASE}/exhibitions", f"{BASE}/exhibitions?held_status=past"]
DETAIL_RE = re.compile(r"/exhibitions/detail/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")
PDF_LINK = re.compile(r'<a[^>]*href="([^"]+\.pdf)"[^>]*>(.*?)</a>', re.S)
PERIOD = re.compile(r"(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日[^～〜~]*[～〜~]\s*(?:(\d{4})年\s*)?(?:(\d{1,2})月\s*)?(\d{1,2})日")
OUT_DIR = ROOT / "data" / "opam" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
VENUE = "大分県立美術館（OPAM）"
HOLDER = "大分県立美術館"
UNKNOWN_HOLDER = "所蔵者不明"
ROW = re.compile(r"^\s{0,3}(\d{1,3})\s{2,}(\S.*?)\s*$")
YEAR = re.compile(r"(\d{4})\s*\[|(\d{4})(?!\d)")
MODERN_WORD = re.compile(r"(明治|大正|昭和|平成|令和)")
EDO = (1603, 1867)


class Skip(Exception):
    """この展覧会（目録）は書き出さない。理由は警告に出す。"""


def clean(s: str) -> str:
    s = html.unescape(re.sub(r"<[^>]+>", "", s))
    return re.sub(r"[ \u3000\s]+", " ", s).strip()


def ascii_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.quote(urllib.parse.unquote(parts.path), safe="/%")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def get_text(url: str) -> str:
    res = common_http.get(url)
    res.raise_for_status()
    return res.text


def detail_ids() -> dict[str, str]:
    """一覧ページから展覧会ページの UUID を集める（UUID → 展覧会ページの URL）。"""
    found: dict[str, str] = {}
    for url in LIST_URLS:
        for uid in DETAIL_RE.findall(get_text(url)):
            found.setdefault(uid, f"{BASE}/exhibitions/detail/{uid}")
    return found


def detail_of(page_url: str) -> dict:
    text = get_text(page_url)
    m = re.search(r"<title>(.*?)</title>", text, re.S)  # 見出し(h1)は「展覧会」と汎用的なので <title> を使う
    if not m:
        raise Skip("展覧会の見出しが読めません")
    title = clean(m[1]).split(" | ")[0].strip()
    body = unicodedata_nfkc(clean(text))
    p = PERIOD.search(body)
    if not p:
        raise Skip("会期が読めません")
    y1, m1, d1, y2, m2, d2 = p.groups()
    start = dt.date(int(y1), int(m1), int(d1))
    end = dt.date(int(y2 or y1), int(m2 or m1), int(d2))
    lists = []
    for href, label in PDF_LINK.findall(text):
        lab = clean(label)
        if re.search(r"目録|作品リスト|出品", lab) and not re.search(r"チラシ", lab):
            lists.append(urllib.parse.urljoin(page_url, html.unescape(href)))
    return {"title": title, "start": start.isoformat(), "end": end.isoformat(), "lists": lists}


def unicodedata_nfkc(s: str) -> str:
    import unicodedata
    return unicodedata.normalize("NFKC", s)


def list_text(pdf: bytes) -> str:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        return subprocess.run(["pdftotext", "-layout", str(path), "-"], check=True,
                              capture_output=True, text=True).stdout


UNKNOWN_WORD = re.compile(r"不詳|不明")
YEAR_BRACKET = re.compile(r"(\d{4})\s*\[")  # 「1832[天保3]」のように西暦＋元号の表記があるものだけ年とみなす


def era_of(line: str) -> tuple[int | None, str]:
    """行の中の制作年から (西暦の年, 状態) を決める。状態は 'ok' / 'unknown'（制作年不詳）/ 'unclear'（読めない）。"""
    y = YEAR_BRACKET.search(line)
    if y:
        return int(y.group(1)), "ok"
    if UNKNOWN_WORD.search(line):
        return None, "unknown"
    return None, "unclear"


def rows_of(text: str) -> list[dict]:
    rows: list[dict] = []
    for line in text.splitlines():
        m = ROW.match(line)
        if not m:
            continue
        n = int(m[1])
        parts = [p for p in re.split(r"\s{2,}", m[2]) if p]
        rows.append({"n": n, "parts": parts, "line": line})
    if not rows:
        raise Skip("作品の行が見つかりません")
    numbers = [r["n"] for r in rows]
    if numbers[0] != 1:
        raise Skip(f"番号が 1 から始まりません: {numbers[:5]}")
    for prev, cur in zip(numbers, numbers[1:]):
        if not (cur == prev or cur == prev + 1):  # 同じ番号の重複（79A/79B など）は許す
            raise Skip(f"番号が飛んでいます: {prev} → {cur}")
    return rows


def items_of(rows: list[dict], list_label: str, start: str, end: str, exh_id: str) -> tuple[list[dict], int, list[str]]:
    items, excluded, warnings = [], 0, []
    unclear = 0
    for r in rows:
        n, parts = r["n"], r["parts"]
        year, state = era_of(r["line"])
        if state == "unclear":
            unclear += 1
            warnings.append(f"No.{n}: 制作年が読めません")
            continue
        if state == "unknown":
            warnings.append(f"No.{n}: 制作年不詳のため除外（時代が確認できない）")
            continue
        if year >= 1868:
            excluded += 1
            continue
        if not (EDO[0] <= year <= EDO[1]):
            raise Skip(f"No.{n}: 江戸時代以外の古い年（{year}）。時代の判定を人が確認するまで書き出しません")
        if len(parts) < 4 or " " in (parts[2] or ""):
            raise Skip(f"No.{n}: 表の列が揃っていません: {parts}")
        title_raw = parts[0]
        deposit = "*" in title_raw
        title = title_raw.replace("*", "").strip()
        artist = parts[2].strip() or None
        if not title:
            raise Skip(f"No.{n}: 作品名が読めません")
        holder = UNKNOWN_HOLDER if deposit else HOLDER
        note = [f"{list_label}No.{n}", "寄託品（所蔵者不明）" if deposit else "所蔵欄なし・*印なしを美術館蔵とみなす"]
        note.append(f"制作年：{year}")
        items.append({
            "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
            "volume_index": None,
            "entity_key": f"ext:{holder}:{title}:{artist or '作者不詳'}:0#{exh_id[:8]}-{list_label}-{n}",
            "designation": None, "title": title, "volume_or_part": None, "artist": artist,
            "era": "江戸時代", "holder": holder, "gallery": "コレクション展示室",
            "start_date": start, "end_date": end, "date_overridden_by_note": False,
            "scene_note": None, "raw_note": "／".join(note), "list_number": n,
        })
    if unclear * 10 > len(rows):  # 1割を超えて年が読めないなら、読み取りが怪しいので書き出さない
        raise Skip(f"制作年が読めない作品が多すぎます（{unclear}/{len(rows)}）")
    return items, excluded, warnings


def known_sources() -> set[str]:
    known: set[str] = set()
    for f in OUT_DIR.glob("*.json"):
        d = json.loads(f.read_text(encoding="utf-8"))
        known.add(d.get("source_url") or "")
        known.add(d.get("list_source_url") or "")
    return known


def main() -> int:
    known = known_sources()
    wrote = 0
    for uid, page in sorted(detail_ids().items()):
        if page in known:
            continue
        try:
            d = detail_of(page)
            if "コレクション展" not in d["title"]:
                continue
            if not d["lists"]:
                print(f"{uid}: 出品目録 PDF がありません（{d['title']}）。スキップ")
                continue
            items, excluded, warnings = [], 0, []
            for i, lst in enumerate(d["lists"]):
                if lst in known:
                    continue
                label = "後期" if "後期" in urllib.parse.unquote(lst) else ("前期" if "前期" in urllib.parse.unquote(lst) else f"目録{i + 1}")
                pdf = common_http.fetch_bytes(ascii_url(lst), accept=common_http.PDF_ACCEPT)
                rows = rows_of(list_text(pdf))
                its, exc, warn = items_of(rows, label, d["start"], d["end"], uid)
                items += its
                excluded += exc
                warnings += warn
                d.setdefault("used_lists", []).append(lst)
            if not items:
                print(f"{d['title']}: 収録できる作品がありません（明治以降 {excluded} 件）")
                continue
        except Skip as s:
            print(f"{uid}: 警告・書き出しません: {s}")
            continue
        for w in warnings:
            print(f"  warn: {w}")
        ymd = d["start"].replace("-", "")[:6]
        out = OUT_DIR / f"{ymd}_collection-{uid}.json"
        if out.exists():
            print(f"{out.name}: 既にあるため触りません")
            continue
        record = {
            "schema_version": "1.0.0", "institution_code": "opam", "venue": VENUE,
            "exhibition_title": d["title"], "is_special": False,
            "default_start_date": d["start"], "default_end_date": d["end"],
            "source_url": page, "list_source_url": d["used_lists"][0],
            "archived_from_wayback": False,
            "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"),
            "status_note": "出品目録（後期）の作品のみ収録。会期は展覧会全体の期間で、目録ごとの展示期間は未確認。" if len(d["used_lists"]) == 1 else "複数の出品目録を収録（list_source_url は先頭のみ）。会期は展覧会全体の期間で、目録ごとの展示期間は未確認。",
            "items": items,
        }
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {out} ({len(items)} items, 明治以降で除外 {excluded})")
        wrote += 1
    print(f"新規 {wrote} 件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
