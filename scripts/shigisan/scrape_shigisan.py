#!/usr/bin/env python3
"""朝護孫子寺 霊宝館の信貴山縁起絵巻 特別公開を data/shigisan/exhibitions/ に保存する。

使い方: python3 scripts/shigisan/scrape_shigisan.py [--out DIR]

奈良県の秘宝・秘仏特別開帳サイト(祈りの回廊)の朝護孫子寺の行事一覧から、信貴山縁起絵巻の
公開の会期と巻名だけを読む(解説文は保存しない)。同じ開始日のファイルがある公開は書き換えない。
"""
import argparse
import datetime as dt
import html
import json
import re
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common_http import fetch_text  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
BASE = "https://inori.nara-kankou.or.jp"
LIST = BASE + "/inori/hihou/?q=" + urllib.parse.quote("信貴山朝護孫子寺")
# 巻名の表記 → (作品ID, 題名の巻名, 巻の番号)。ID は data/holdings/shigisan.json
VOLUMES = [
    (r"飛倉|山崎長者", "000439-001-000", "山崎長者巻", 1),
    (r"延喜加持", "000439-002-000", "延喜加持巻", 2),
    (r"尼公|尼君|あまぎみ", "000439-003-000", "尼公巻", 3),
]


def page_text(source):
    body = re.sub(r"(?s)<(script|style).*?</\1>", "", source)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", body)))


def parse(source):
    """行事ページから (開始日, 終了日, 巻の一覧)。信貴山縁起絵巻の公開でなければ None。"""
    title = html.unescape(re.search(r"(?s)<title>(.*?)</title>", source).group(1)).split("｜")[0]
    if "信貴山縁起" not in title:
        return None
    period = re.search(r"開催期間 ?(\d{4})年(\d+)月(\d+)日 ?[～〜] ?(?:(\d{4})年)?(\d+)月(\d+)日", page_text(source))
    if not period:
        raise ValueError(f"会期を読めない: {title}")
    y1, m1, d1, y2, m2, d2 = period.groups()
    start = dt.date(int(y1), int(m1), int(d1))
    end = dt.date(int(y2 or y1), int(m2), int(d2))
    volumes = VOLUMES if "全巻" in title or "三巻一挙" in title else [v for v in VOLUMES if re.search(v[0], title)]
    if not volumes:
        raise ValueError(f"巻を特定できない: {title}")
    return start.isoformat(), end.isoformat(), volumes


def build(url, start, end, volumes):
    items = [{
        "raw_catalog_id": None, "base_catalog_id": "000439", "normalized_catalog_id": work_id,
        "volume_index": None, "entity_key": f"shigisan:{work_id}", "designation": "national-treasure",
        "title": f"信貴山縁起絵巻 {name}", "volume_or_part": f"{number}巻", "artist": None, "era": None,
        "holder": "奈良・朝護孫子寺", "gallery": None, "start_date": start, "end_date": end, "raw_note": None,
    } for _, work_id, name, number in volumes]
    return {
        "schema_version": "1.0.0", "institution_code": "shigisan", "venue": "朝護孫子寺 霊宝館",
        "exhibition_title": "国宝 信貴山縁起絵巻 特別公開（里帰り）", "is_special": True,
        "default_start_date": start, "default_end_date": end, "source_url": url,
        "archived_from_wayback": False,
        "scraped_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).isoformat(timespec="seconds"),
        "items": items,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=ROOT / "data/shigisan/exhibitions")
    out = ap.parse_args().out
    out.mkdir(parents=True, exist_ok=True)
    known = [json.loads(p.read_text(encoding="utf-8")) for p in (ROOT / "data/shigisan/exhibitions").glob("*.json")]
    urls = {d["source_url"].split("://", 1)[1] for d in known}
    starts = {d["default_start_date"] for d in known}
    links = sorted(set(re.findall(r'href="(/inori/hihou/shigisanchogosonshiji/event/[^"/]+/)"', fetch_text(LIST))))
    if not links:
        sys.exit("行事一覧にリンクが無い(ページの構成が変わった可能性)")
    failed = 0
    for link in links:
        url = BASE + link
        if url.split("://", 1)[1] in urls:
            continue
        try:
            found = parse(fetch_text(url))
        except ValueError as e:
            print(f"{url}: {e}", file=sys.stderr)
            failed += 1
            continue
        if not found or found[0] in starts:
            continue
        start, end, volumes = found
        path = out / f"{start[:4]}_shigisan_satogaeri.json"
        if path.exists():
            path = out / f"{start.replace('-', '')}_shigisan_satogaeri.json"
        path.write_text(json.dumps(build(url, start, end, volumes), ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
        starts.add(start)
        print(f"{path.name}: {start}〜{end} {len(volumes)}巻")
    if failed:
        sys.exit(f"{failed} 件を読めなかった")


if __name__ == "__main__":
    main()
