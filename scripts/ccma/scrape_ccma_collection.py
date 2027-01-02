#!/usr/bin/env python3
"""千葉市美術館「コレクション選」（常設展示室）の出品リスト PDF を data/ccma/exhibitions/ に保存する。

使い方: python3 scripts/ccma/scrape_ccma_collection.py

トップページにリンクされた開催中のコレクション選を読む。制作年代が明治以降、または
明治以前と確認できない行は収録しない（件数と該当行を標準エラーに出す）。
出品リストから 1 行も読めないときは何も書かずにエラー終了する。
依存: 標準ライブラリと pdftotext（poppler-utils）。
"""

from __future__ import annotations

import datetime as dt
import html as H
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import common_http  # noqa: E402
from copies import is_copy  # noqa: E402

TOP_URL = "https://www.ccma-net.jp/"
OUT_DIR = ROOT / "data" / "ccma" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
HOLDER = "千葉市美術館"

PAT = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>')
LABELS = ("作家名", "作品名", "技法等", "制作年代", "備考")
COLS = {"作家名": "artist", "作品名": "title", "技法等": "tech", "制作年代": "date", "備考": "note"}
DATE_TOKEN = re.compile(r'(明治|大正|昭和|平成|令和|江戸|室町|鎌倉|桃山|安土|奈良|平安|元禄|享保|元文|寛保|延享|寛延|宝暦|明和|安永|天明|寛政|享和|文化|文政|天保|弘化|嘉永|安政|万延|文久|元治|慶応|慶應|慶長|元和|寛永|正保|慶安|承応|明暦|万治|寛文|延宝|天和|貞享|宝永|正徳|\d{4}|\d+年|\d+世紀|\d+〜|\d+～)')

def pages_of(pdf: bytes):
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        s = subprocess.run(["pdftotext", "-bbox", str(path), "-"], check=True,
                           capture_output=True, text=True).stdout
    out = []
    for pg in s.split("<page ")[1:]:
        words = [(float(a), float(b), float(c), H.unescape(t).strip()) for a, b, c, _, t in PAT.findall(pg)]
        out.append([w for w in words if w[3]])
    return out


def parse_pdf(pdf: bytes):
    hdr = None
    hdr_y = -1
    entries, undated, skipped_pages = [], [], 0
    for pi, words in enumerate(pages_of(pdf)):
        # find header
        labs = [w for w in words if w[3] in LABELS]
        if labs:
            ys = sorted(set(round(w[1]) for w in labs))
            # header line = the y with most labels
            best = max(ys, key=lambda y: sum(1 for w in labs if round(w[1]) == y))
            hl = [w for w in labs if abs(round(w[1]) - best) <= 3]
            if len({w[3] for w in hl}) >= 4:
                hdr = {COLS[w[3]]: w[0] for w in hl}
                hdr_y = min(w[1] for w in hl)
            body = [w for w in words if w[1] > hdr_y + 6]
        else:
            if hdr is None:
                skipped_pages += 1; continue
            body = words
            hdr_y = -1
        body = [w for w in body if w[1] > (hdr_y + 6)]
        # group into lines
        body.sort(key=lambda w: (w[1], w[0]))
        lines, cur, cy = [], [], None
        for w in body:
            if cy is None or abs(w[1] - cy) > 3.5:
                if cur: lines.append(cur)
                cur, cy = [w], w[1]
            else:
                cur.append(w)
        if cur: lines.append(cur)
        order = sorted(hdr.items(), key=lambda kv: kv[1])
        for ln in lines:
            cells = {k: [] for k in COLS.values()}
            for w in sorted(ln, key=lambda w: w[0]):
                # choose column: rightmost header whose x <= word.x + 12
                cand = [k for k, x in order if x <= w[0] + 12]
                col = cand[-1] if cand else order[0][0]
                cells[col].append(w[3])
            cells = {k: "".join(v) for k, v in cells.items()}
            cells["y"] = round(ln[0][1], 1)
            cells["page"] = pi
            cells["rawline"] = " | ".join(f"{k}:{v}" for k, v in cells.items() if k not in ("y","page","rawline") and v)
            has_date = bool(DATE_TOKEN.search(cells["date"]))
            has_name = bool(cells["artist"] or cells["title"])
            if has_date and has_name:
                entries.append(cells)
            elif has_date and not has_name and entries:
                entries[-1]["date"] += cells["date"]
            elif has_name and not has_date:
                undated.append(cells)
            elif entries and cells["note"]:
                entries[-1]["note"] += cells["note"]
    return entries, undated, skipped_pages

MODERN = re.compile(r"(明治|大正|昭和|平成|令和|近代|現代)")
PRE = re.compile(r"(江戸|室町|鎌倉|桃山|安土|平安|奈良|慶長|元和|寛永|正保|慶安|承応|明暦|万治|寛文|延宝|天和|貞享|元禄|宝永|正徳|享保|元文|寛保|延享|寛延|宝暦|明和|安永|天明|寛政|享和|文化|文政|天保|弘化|嘉永|安政|万延|文久|元治|慶応|慶應|\d{1,2}世紀)")
YEAR4 = re.compile(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(?!\d)")

def classify(date_text):
    t = re.sub(r"\s+", "", date_text)
    years = [int(y) for y in YEAR4.findall(t)]
    if any(y >= 1868 for y in years):
        return "post"
    if MODERN.search(t):
        return "post"
    if years:
        return "pre"
    if re.search(r"(江戸|室町|鎌倉|桃山|安土|平安|奈良|1[78]世紀)", t):
        return "pre"
    if PRE.search(t):
        return "pre"
    return "unknown"

def clean(s):
    s = re.sub(r"\s+", " ", (s or "")).strip()
    return s or None


def clean(s):
    s = re.sub(r"\s+", " ", (s or "")).strip()
    return s or None


def fetch_text(url: str) -> str:
    res = common_http.get(url)
    res.raise_for_status()
    return res.text


def page_info(page: str) -> tuple[str, str, str, str]:
    body = re.sub(r"(?s)<(script|style).*?</\1>", "", page)
    lines = [l.strip() for l in H.unescape(re.sub(r"<[^>]+>", "\n", body)).split("\n") if l.strip()]
    i = lines.index("常設展")
    title, extra = lines[i + 2], lines[i + 3]
    if extra.startswith(("特集", "開館")):
        title = f"{title} {extra}"
    dline = lines[lines.index("会期") + 1]
    m = re.match(r"(\d{4})年(\d{1,2})月(\d{1,2})日.*?[–-]\s*(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日", dline)
    if not m:
        raise RuntimeError(f"会期が読めません: {dline}")
    y1, mo1, d1, mo2, d2 = (int(m.group(n)) for n in (1, 2, 3, 5, 6))
    y2 = int(m.group(4)) if m.group(4) else y1 + ((mo2, d2) < (mo1, d1))
    return title, dt.date(y1, mo1, d1).isoformat(), dt.date(y2, mo2, d2).isoformat(), lines[lines.index("会場") + 1]


def item_of(e: dict, room: str, start: str, end: str) -> dict:
    artist, note = clean(e["artist"]), clean(e["note"])
    title = clean(e["title"])
    # 寄託・個人蔵などの注記がない作品は、コレクション選（館蔵品展）なので千葉市美術館蔵とする
    holder = None if any(w in (note or "") for w in ("寄託", "個人蔵", "所蔵")) else HOLDER
    return {
        "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None, "volume_index": None,
        "entity_key": f"ext:{holder or '所蔵者不明'}:{title}:{artist or '作者不詳'}:0",
        "designation": None, "title": title, "volume_or_part": None, "artist": artist,
        "era": clean(e["date"]), "holder": holder, "gallery": room, "start_date": start, "end_date": end,
        "date_overridden_by_note": False, "scene_note": None, "raw_note": note,
    }


def scrape(url: str) -> None:
    page = fetch_text(url)
    title, start, end, room = page_info(page)
    pdfs = [u for u in dict.fromkeys(re.findall(r'href="([^"]+\.pdf)"', page)) if "sumiwakiro" not in u]
    if not pdfs:
        print(f"{url}: 出品リストなし")
        return
    items, count = [], 0
    for pdf in pdfs:
        res = common_http.get(pdf, referer=url)
        res.raise_for_status()
        entries, undated, _ = parse_pdf(res.content)
        count += len(entries)
        for e in undated:
            print(f"年代なし（未収録）: {e['rawline']}", file=sys.stderr)
        for e in entries:
            kind = classify(e["date"])
            if (kind == "pre" or is_copy(e["title"])) and clean(e["title"]):
                items.append(item_of(e, room, start, end))
            elif kind != "post":
                print(f"要確認（未収録）: {e['rawline']}", file=sys.stderr)
    if not count:
        raise RuntimeError(f"出品リストから作品を読めません: {url}")
    if not items:
        print(f"{url}: 明治以前の作品なし")
        return
    record = {
        "schema_version": "1.0.0", "institution_code": "ccma", "venue": HOLDER,
        "exhibition_title": title, "is_special": False,
        "default_start_date": start, "default_end_date": end, "source_url": url,
        "archived_from_wayback": False,
        "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"), "items": items,
    }
    out = OUT_DIR / f"{start.replace('-', '')}_{end.replace('-', '')}_collection.json"
    if out.exists():
        old = json.loads(out.read_text(encoding="utf-8"))
        # apply_ids.py が ID を置き換えるので、ID は比べない
        key = lambda r: [(i["title"], i["artist"], i["era"], i["raw_note"]) for i in r["items"]]
        if key(old) == key(record):
            print(f"{out.name}: 変更なし")
            return
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out} ({len(items)} items)")


def main() -> int:
    links = sorted(set(re.findall(r'href="(https://www\.ccma-net\.jp/exhibitions/permanent/[^"/]+/)"',
                                  fetch_text(TOP_URL))))
    if not links:
        raise RuntimeError("トップページにコレクション選へのリンクがありません")
    for url in links:
        scrape(url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
