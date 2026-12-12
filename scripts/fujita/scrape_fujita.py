#!/usr/bin/env python3
"""藤田美術館の展示一覧（/exhibition/）を data/fujita/exhibitions/ に保存する。週1回の実行を想定。

使い方: python3 scripts/fujita/scrape_fujita.py

展示一覧には展示室ごとのテーマ展示（3か月、順に入れ替わる）と次回予告が、年の無い会期（例: 11.1 - 1.31）と
作品名・作者で載る。テーマ名は画像なので、WordPress の REST API（作品ごとの投稿のカテゴリー）と
特別展示の固定ページから補う。1テーマ展示＝1ファイル（{開始年月}.json、同じ月に複数なら _2 …）。
掲載が終わった作品も会期中に展示されたものとして残し、新しい作品は追記する。作品解説文は保存しない。
依存: 標準ライブラリのみ。
"""

from __future__ import annotations

import collections
import datetime as dt
import html
import json
import re
import sys
import time
import unicodedata
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "holdings"))
from common import volume_number  # noqa: E402

OUT_DIR = ROOT / "data" / "fujita" / "exhibitions"
SITE = "https://fujita-museum.or.jp"
PAGE_URL = f"{SITE}/exhibition/"
API = f"{SITE}/wp-json/wp/v2"
EXHIBITION_CATEGORY = 87
USER_AGENT = ("Mozilla/5.0 (compatible; museum-exhibition-db/0.1; "
              "+https://github.com/chakkun1121/japan-museum-exhibition-db)")
REQUEST_INTERVAL_SEC = 5.0
JST = dt.timezone(dt.timedelta(hours=9))
VENUE = "藤田美術館"
ANNOUNCED = "開催前に予告された展示作品"

DESIGNATIONS = {"国宝": "national-treasure", "重要文化財": "important-cultural-property",
                "重文": "important-cultural-property", "重要美術品": "important-art-object",
                "重美": "important-art-object"}
_DESIG = re.compile(r"^[◉◎○]?\s*[\[［(（【]?(国宝|重要文化財|重文|重要美術品|重美)[\]］)）】]?\s*")
# 作品名の前後に付く注記。【特別展示：～6/30】［初公開］（1月限定展示）※5/1-5/31 など
_NOTE = re.compile(r"【([^】]*)】|[\[［](初公開|特別展示)[\]］]|[（(]([^（()）]*(?:\d+/\d+|限定展示)[^（()）]*)[）)]"
                  r"|※([^※【】]*\d+/\d+[^※【】]*)")
_HOLDER = re.compile(r"\s+([^\s]+蔵)$")  # 「利休斗々屋手茶碗 個人蔵」
# 所蔵者を書かずに展示されるゲスト作家の作品（藤田美術館蔵とは限らない）
_GUEST_ARTISTS = {"中塚翠涛"}
_VOLUME = re.compile(r"(?:\s*(第[0-9一二三四五六七八九十]+巻(?:第[^\s]+段)?)|\s+([上中下甲乙]巻|巻[上中下]))$")


def fetch(url: str) -> str:
    time.sleep(REQUEST_INTERVAL_SEC)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as res:
        return res.read().decode("utf-8", errors="replace")


def text(fragment: str) -> str:
    s = html.unescape(re.sub(r"<[^>]+>", "", fragment))
    return re.sub(r"\s+", " ", s).strip()


def parse_page(page: str) -> list[dict]:
    """展示室ごとの {room, period, items: [(作品名, 2行目)]}。次回予告の room は None。"""
    sections = []
    for sec in re.split(r'(?=<p class="ex-anchor")', page)[1:]:
        num = re.search(r'class="ex-num">(.*?)</p>', sec, re.S)
        date = re.search(r'class="ex-date">(.*?)</p>', sec, re.S)
        if not (num and date):
            continue
        items = []
        for li in re.findall(r"<li[ >].*?</li>", sec, re.S):
            name = re.search(r"<h2[^>]*>(.*?)</h2>", li, re.S)
            if not name or not text(name[1]) or text(name[1]).endswith(("？", "?")):  # 解説パネル
                continue
            sub = re.search(r'class="ex-kana">(.*?)</p>', li, re.S)
            items.append((text(name[1]), text(sub[1]) if sub else ""))
        room = re.search(r"Exhibition\s*(\d)", text(num[1]))
        sections.append({"room": int(room[1]) if room else None,
                         "period": text(date[1]).replace("展示期間", "").strip(), "items": items})
    return sections


def resolve_period(period: str, today: dt.date) -> tuple[str, str]:
    """年の無い会期「11.1 -1.31」を、今日を含む（無ければ今日に最も近い）年にする。"""
    m = re.fullmatch(r"(\d+)\.(\d+)\s*[-~〜]\s*(\d+)\.(\d+)", unicodedata.normalize("NFKC", period).strip())
    if not m:
        raise ValueError(f"会期が読めません: {period}")
    m1, d1, m2, d2 = map(int, m.groups())
    candidates = []
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            start, end = dt.date(year, m1, d1), dt.date(year + ((m2, d2) < (m1, d1)), m2, d2)
        except ValueError:  # うるう年でない年の 2.29
            continue
        distance = 0 if start <= today <= end else min(abs((start - today).days), abs((end - today).days))
        candidates.append((distance, start, end))
    _, start, end = min(candidates)
    return start.isoformat(), end.isoformat()


def note_date(note: str, start: str, end: str) -> tuple[str, str, bool]:
    """「～12/28まで」「1/6～」「5/1-5/31」で作品ごとの会期を上書きする。"""
    s = unicodedata.normalize("NFKC", note)

    def date(md: tuple[str, str]) -> str:
        month, day = map(int, md)
        first = dt.date.fromisoformat(start)
        return dt.date(first.year + (month < first.month), month, day).isoformat()

    found = re.findall(r"(\d{1,2})[/月](\d{1,2})", s)
    if len(found) >= 2:
        return date(found[0]), date(found[1]), True
    if found:
        if re.search(r"まで|[~〜-]\s*\d", s):
            return start, date(found[0]), True
        if re.search(r"から|[~〜-]|より", s):
            return date(found[0]), end, True
    return start, end, False


def build_items(raw: list[tuple[str, str]], room: int | None, start: str, end: str,
                holders: dict[str, str | None] | None = None) -> list[dict]:
    items = []
    split = []
    for name, sub in raw:  # 「第十巻第三段 / 第十一巻」は巻ごとに分ける
        m = re.fullmatch(r"(.*?)(第\S+?巻\S*)\s*/\s*(第\S+?巻\S*)", name)
        split += [(m[1] + m[2], sub), (m[1] + m[3], sub)] if m else [(name, sub)]
    for name, sub in split:
        notes = ["".join(groups) for groups in _NOTE.findall(name)]
        title = _NOTE.sub("", name).strip()
        designation = None
        if m := _DESIG.match(title):
            designation, title = DESIGNATIONS[m[1]], title[m.end():]
        # 2行目は作者名。開館当初はここに作品名の読み（ひらがな）があるので除く。
        artist = None if re.fullmatch(r"[ぁ-んー\s・（）()/／、]*", sub) else sub
        holder = None if artist in _GUEST_ARTISTS else VENUE
        if m := _HOLDER.search(title):
            holder, title = m[1].removesuffix("蔵") if m[1] != "個人蔵" else m[1], title[:m.start()]
        if holders and name in holders:
            holder = holders[name]
        label = None
        if m := _VOLUME.search(title):
            label, title = m[1] or m[2], title[:m.start()]
        number = volume_number(label.split("巻第")[0] + "巻" if label and "段" in label else label) if label else None
        note = "、".join(notes) or None
        item_start, item_end, overridden = note_date(note, start, end) if note else (start, end, False)
        items.append({
            "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
            "volume_index": number,
            "entity_key": f"ext:{holder or '所蔵者不明'}:{title}:{artist or '作者不詳'}:{number or 0}",
            "designation": designation, "title": title, "volume_or_part": label,
            "artist": artist, "era": None, "holder": holder,
            "gallery": f"展示室{room}" if room else None,
            "start_date": item_start, "end_date": item_end,
            "date_overridden_by_note": overridden, "scene_note": None, "raw_note": note,
        })
    return items


def match_key(title: str) -> str:
    return re.sub(r"[\s・、「」『』()（）\[\]［］]", "", unicodedata.normalize("NFKC", title))


def merge(old: list[dict], new: list[dict]) -> list[dict]:
    """既存の作品は（置き換え済みの ID を含めて）そのまま残し、新しい作品だけを足す。予告だけなら入れ替える。"""
    if (old and all((i.get("raw_note") or "").startswith(ANNOUNCED) for i in old)
            and any(i.get("gallery") for i in new)):
        return new
    known = {match_key(i["title"]) + (i.get("volume_or_part") or "") for i in old}
    return old + [i for i in new if match_key(i["title"]) + (i.get("volume_or_part") or "") not in known]


def find_file(start: str, end: str, items: list[dict]) -> Path:
    """同じ開始月で作品が重なるファイル。無ければ新しい名前。"""
    month = start[:7].replace("-", "")
    titles = {match_key(i["title"]) for i in items}
    for path in sorted(OUT_DIR.glob(f"{month}*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["default_end_date"] == end and titles & {match_key(i["title"]) for i in data["items"]}:
            return path
    n, path = 1, OUT_DIR / f"{month}.json"
    while path.exists():
        n += 1
        path = OUT_DIR / f"{month}_{n}.json"
    return path


def theme_of(raw: list[tuple[str, str]], posts: list[dict], categories: dict[int, str]) -> str | None:
    by_title = {match_key(text(p["title"]["rendered"])): p for p in reversed(posts)}
    votes: collections.Counter[str] = collections.Counter()
    for name, _ in raw:
        post = by_title.get(match_key(name))
        for c in post["categories"] if post else []:
            label = categories.get(c, "")
            if len(label) == 1:
                votes[label] += 1
    best = votes.most_common(1)
    return best[0][0] if best and best[0][1] * 2 > len(raw) else None


def special_pages(pages: list[dict]) -> dict[str, tuple[str, str]]:
    """テーマの1文字 -> (特別展示の題名, ページURL)。"""
    out = {}
    for p in sorted(pages, key=lambda p: p["date"]):
        title = text(p["title"]["rendered"])
        m = re.search(r"[『「](.)\s*[~～〜\-－ ]", title)
        if m and re.search(r"会\s*期", text(p["content"]["rendered"])):
            out[m[1]] = (title, p["link"])
    return out


def main() -> int:
    today = dt.datetime.now(JST).date()
    sections = [s for s in parse_page(fetch(PAGE_URL)) if s["items"]]
    if not sections:
        print("ERROR: 展示一覧から作品が読めません", file=sys.stderr)
        return 1
    posts = json.loads(fetch(f"{API}/posts?categories={EXHIBITION_CATEGORY}&per_page=100&_fields=title,categories"))
    categories = {c["id"]: c["name"] for c in
                  json.loads(fetch(f"{API}/categories?per_page=100&_fields=id,name"))}
    specials = special_pages(json.loads(fetch(f"{API}/pages?per_page=100&_fields=date,link,title,content")))
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    saved = 0
    for section in sections:
        try:
            start, end = resolve_period(section["period"], today)
        except ValueError as e:
            print(f"WARNING: {e}", file=sys.stderr)
            continue
        items = build_items(section["items"], section["room"], start, end)
        announced = section["room"] is None
        if announced:
            for i in items:
                i["raw_note"] = f"{ANNOUNCED}。{i['raw_note']}" if i["raw_note"] else ANNOUNCED
        theme = theme_of(section["items"], posts, categories)
        special = specials.get(theme) if theme else None
        path = find_file(start, end, items)
        old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        data = {
            "schema_version": "1.0.0", "institution_code": "fujita", "venue": VENUE,
            "exhibition_title": special[0] if special else f"テーマ展示「{theme}」" if theme else "テーマ展示",
            "is_special": bool(special), "default_start_date": start, "default_end_date": end,
            "source_url": PAGE_URL, "archived_from_wayback": False,
            "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"), "items": items,
        }
        if old:
            data["items"] = merge(old["items"], items)
            if data["items"] == old["items"]:
                continue
            # 既に分かっている題名などは上書きしない（予告を一覧に入れ替えたときの出典は一覧ページ）
            if old["exhibition_title"] != "テーマ展示":
                data["exhibition_title"], data["is_special"] = old["exhibition_title"], old["is_special"]
            if data["items"] != items:
                data["source_url"], data["archived_from_wayback"] = old["source_url"], old["archived_from_wayback"]
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        saved += 1
    print(f"藤田美術館: 展示 {len(sections)} 件、更新 {saved} 件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
