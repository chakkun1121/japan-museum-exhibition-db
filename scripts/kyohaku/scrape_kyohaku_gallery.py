#!/usr/bin/env python3
"""京都国立博物館 名品ギャラリー（平常展示）の展示作品一覧を data/kyohaku/exhibitions/ に保存する。

使い方:
  python3 scripts/kyohaku/scrape_kyohaku_gallery.py                  # 今月から3か月先まで
  python3 scripts/kyohaku/scrape_kyohaku_gallery.py --from 2026-12 --to 2027-03

月別ページ（/jp/exhibitions/collection/YYYY/MM/）に、展示テーマごとの会期と作品表がまとまっている。
1テーマ＝1ファイル（gallery_{テーマ番号}.json）。テーマ解説文は保存しない。
依存: 標準ライブラリのみ。
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "holdings"))
from common import volume_number  # noqa: E402

OUT_DIR = ROOT / "data" / "kyohaku" / "exhibitions"
BASE = "https://www.kyohaku.go.jp/jp/exhibitions/collection"
USER_AGENT = ("Mozilla/5.0 (compatible; museum-exhibition-db/0.1; "
              "+https://github.com/chakkun1121/japan-museum-exhibition-db)")
REQUEST_INTERVAL_SEC = 5.0
JST = dt.timezone(dt.timedelta(hours=9))
VENUE = "京都国立博物館"
DESIG = {
    "国宝": "national-treasure",
    "重文": "important-cultural-property",
    "重美": "important-art-object",  # 月別ページの表記。特集展示（feature_*.json）と同じ分類
    "重要美術品": "important-art-object",
}


def fetch(url: str) -> str | None:
    time.sleep(REQUEST_INTERVAL_SEC)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            return res.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        if e.code == 404:  # まだ公開されていない月
            return None
        raise


def clean(fragment: str) -> str:
    s = re.sub(r"<br\s*/?>", "\n", fragment)
    s = html.unescape(re.sub(r"<[^>]+>", "", s))
    return "\n".join(line.strip() for line in s.split("\n") if line.strip())


def parse_period(text: str) -> tuple[str, str]:
    s = re.sub(r"\([^)]*\)", "", unicodedata.normalize("NFKC", text))
    m = re.search(r"(\d{4})年(\d+)月(\d+)日\s*[~〜]\s*(?:(\d{4})年)?(\d+)月(\d+)日", s)
    if not m:
        raise ValueError(f"会期が読めません: {text}")
    y1, m1, d1, y2, m2, d2 = m.groups()
    year2 = int(y2) if y2 else int(y1) + (int(m2) < int(m1))
    return (dt.date(int(y1), int(m1), int(d1)).isoformat(), dt.date(year2, int(m2), int(d2)).isoformat())


def themes(page: str) -> dict[str, str]:
    """テーマ番号 -> そのテーマの HTML（同じテーマが日ごとに繰り返されるので最初の1つ）。"""
    starts = [(m.start(), m[1]) for m in
              re.finditer(r'<div class="collectionArticle wallBelt[^"]*" id="Theme(\d+)-\d+"', page)]
    out: dict[str, str] = {}
    for i, (pos, number) in enumerate(starts):
        end = starts[i + 1][0] if i + 1 < len(starts) else len(page)
        block = page[pos:end].split('<div class="gallery__')[0]
        out.setdefault(number, block)
    return out


def load_colbase() -> dict[str, list[str]]:
    items = json.loads((ROOT / "data" / "kyohaku" / "metadata.json").read_text(encoding="utf-8"))["items"]
    index: dict[str, list[str]] = {}
    for key, v in items.items():
        title = re.sub(r"\s", "", unicodedata.normalize("NFKC", v["facts"].get("title") or ""))
        if (v["facts"].get("shozousha") or "").startswith(VENUE):
            index.setdefault(title, []).append(key)
    return index


def volumes(label: str | None) -> list[str | None]:
    """「三巻のうち巻中・巻下」→ ["巻中", "巻下"]（AGENT.md 4.1 ケースC）。"""
    if not label:
        return [None]
    part = label.split("のうち", 1)[1] if "のうち" in label else label
    found = re.findall(r"巻第?[0-9一二三四五六七八九十上中下]+|[上中下甲乙丙丁]巻", part)
    return found or [part]


def build_items(block: str, gallery: str | None, start: str, end: str, colbase: dict) -> list[dict]:
    items = []
    for table in re.findall(r"<table.*?</table>", block, re.S):
        head: list[str] = []
        for tr in re.findall(r"<tr.*?</tr>", table, re.S):
            cells = [clean(c) for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", tr, re.S)]
            if "作品名" in cells:
                head = cells
                continue
            row = dict(zip(head, cells))
            name = row.get("作品名")
            if not name:
                continue
            tokens = [t for t in re.split(r"[　\n]+", name) if t]
            title, artist, label = tokens[0], None, None
            rest = []
            for t in tokens[1:]:
                if re.search(r"(のうち|^巻|[上中下]巻$)", t):
                    label = t
                elif re.search(r"(作|筆)$", t):
                    artist = t
                else:
                    rest.append(t)
            title = " ".join([title, *rest])
            designation_label = (row.get("指定") or "").strip()
            if designation_label and designation_label not in DESIG:
                print(f"未知の指定表記: {designation_label}（{name}）", file=sys.stderr)
            holder = (row.get("所蔵") or "").split("\n")[0]
            holder = re.sub(r"[(（].*?寄贈[)）]", "", holder).strip() or None
            count = row.get("員数") or None
            matches = colbase.get(re.sub(r"\s", "", unicodedata.normalize("NFKC", title)), [])
            key = matches[0] if holder == VENUE and len(matches) == 1 else None
            for vol in volumes(label):
                number = volume_number(vol) if vol else None
                suffix = "" if number is None else f"-{number}"
                base = key.split(":", 1)[1] if key else None
                items.append({
                    "raw_catalog_id": None,
                    "base_catalog_id": base,
                    "normalized_catalog_id": base + suffix if base else None,
                    "volume_index": number,
                    "entity_key": key + suffix if key else
                                  f"ext:{holder or '所蔵者不明'}:{title}:{artist or '作者不詳'}:{number or 0}",
                    "designation": DESIG.get(designation_label, "none"),
                    "title": title,
                    "volume_or_part": vol or count,
                    "artist": artist,
                    "era": row.get("時代") or None,
                    "holder": holder,
                    "gallery": gallery,
                    "start_date": start,
                    "end_date": end,
                    "raw_note": label,
                })
    return items


def month_range(first: str, last: str) -> list[tuple[int, int]]:
    y, m = map(int, first.split("-"))
    end = tuple(map(int, last.split("-")))
    out = []
    while (y, m) <= end:
        out.append((y, m))
        y, m = y + m // 12, m % 12 + 1
    return out


def main() -> int:
    today = dt.datetime.now(JST).date()
    later = today.year * 12 + today.month - 1 + 3
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="first", default=f"{today.year}-{today.month:02d}")
    ap.add_argument("--to", dest="last", default=f"{later // 12}-{later % 12 + 1:02d}")
    args = ap.parse_args()
    colbase = load_colbase()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    seen: set[str] = set()
    pages = saved = 0
    for year, month in month_range(args.first, args.last):
        url = f"{BASE}/{year}/{month:02d}/"
        page = fetch(url)
        if page is None:
            continue
        pages += 1
        for number, block in themes(page).items():
            if number in seen:
                continue
            m = re.search(r'<h2 class="title">(.*?)</h2>\s*<p class="text">(.*?)</p>', block, re.S)
            if not m:
                continue
            seen.add(number)
            title = clean(m[1])
            lines = clean(m[2]).split("\n")
            start, end = parse_period(lines[0])
            gallery = lines[1].split("｜")[-1] if len(lines) > 1 else None
            items = build_items(block, gallery, start, end, colbase)
            if not items:
                print(f"作品表なし: {title}", file=sys.stderr)
                continue
            data = {
                "schema_version": "1.0.0", "institution_code": "kyohaku", "venue": VENUE,
                "exhibition_title": f"名品ギャラリー「{title}」", "is_special": False,
                "default_start_date": start, "default_end_date": end, "source_url": url,
                "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"), "items": items,
            }
            path = OUT_DIR / f"gallery_{number}.json"
            if path.exists():
                old = json.loads(path.read_text(encoding="utf-8"))
                # 仮IDの置き換え（apply_ids.py）で変わる項目を除いて比較する
                def facts(d):
                    return [(i["title"], i["volume_or_part"], i["holder"], i["start_date"], i["end_date"])
                            for i in d["items"]]
                if facts(old) == facts(data):
                    continue
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            saved += 1
    if not pages:
        print("ERROR: 月別ページが1つも取得できません", file=sys.stderr)
        return 1
    print(f"京博 名品ギャラリー: {pages} か月分、テーマ {len(seen)} 件、更新 {saved} 件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
