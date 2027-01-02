#!/usr/bin/env python3
"""石山寺 豊浄殿の展示（「石山寺と紫式部展」の春季・秋季・夏季の展覧会）を data/ishiyamadera/exhibitions/ に保存する。

使い方: python3 scripts/ishiyamadera/scrape_ishiyamadera.py

- 公式サイトの page-sitemap.xml から「石山寺と紫式部展」の展覧会ページ（guide/event/shikibuten/...）を集める。
- 各ページの「会場」欄が 豊浄殿 のものだけを対象にする。「期間」欄から会期を読む。
- 「主な展示品」欄の箇条書き（ul.event-list-01）と図版キャプション（figcaption）を作品として読む。
  - title は作品名だけにする（「」『』は外す）。作者は artist、巻は volume_or_part と volume_index に分ける。
  - 複数巻（例「第一・三・四・六巻」）は巻ごとに 1 件へ展開する（AGENT.md 4.1 ケース C）。
  - 括弧内の版・注記（例「光起本」「校倉聖教のうち」）は title に入れず raw_note に残す。
  - 時代が読めない行、明治以降の行、括弧の対応が取れない行（《》や「」の不一致など）は収録せず警告する。
- 同じ展覧会内で同じ entity_key（作品名・作者・巻）の作品は 1 件にまとめる（箇条書きと図版キャプションの重複）。
- 「主な展示品」は全点の出品目録ではない（ページ上で「展示リストをご参照ください」とされる）。raw_note にその旨を残す。
- 会期（開始日・終了日）が既存ファイル（手作業の収録分を含む）と一致するもの、または source_url が一致するものには触らない。
- 所蔵者はページに書かれていないため holder は null とし、entity_key は ext 形式（所蔵者不明）にする。
- 豊浄殿の会場が読めない・期間が読めない・主な展示品が 1 点も読めないページは書き出さず警告する。
- 403 / 429 / 5xx が 1 回でも出たら、直ちに終了コード 1 で止める（リトライや回避はしない）。
- 解説文・画像・ページ本文は保存しない。取得した HTML は保存しない（メモリ上だけで処理する）。
依存: 標準ライブラリのみ。
"""

from __future__ import annotations

import datetime as dt
import html as H
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import common_http  # noqa: E402
from copies import is_copy  # noqa: E402

SITEMAP_URL = "https://www.ishiyamadera.or.jp/page-sitemap.xml"
OUT_DIR = ROOT / "data" / "ishiyamadera" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
HOLDER_UNKNOWN = "所蔵者不明"
VENUE = "石山寺 豊浄殿"
VENUE_KEY = "豊浄殿"
EXHIBITION_PAT = re.compile(
    r"https://www\.ishiyamadera\.or\.jp/guide/event/shikibuten/shikibuten-(\d{4})(?:-(spring|summer|autumn))?$"
)
SEASON_TAG = {"spring": "spring", "summer": "summer", "autumn": "autumn", None: None}
MEIJI_LATER = re.compile(r"明治|大正|昭和|平成|令和|近代")
ERA_PAT = re.compile(r"時代|世紀|紀$")
DATE_PAT = re.compile(
    r"(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日.*?[～〜~\-－–]\s*(?:(\d{4})年\s*)?(?:(\d{1,2})月\s*)?(\d{1,2})日"
)
ROW_PAT = re.compile(r"<th[^>]*>(.*?)</th>\s*<td[^>]*>(.*?)</td>", re.S)
LI_PAT = re.compile(r"<li([^>]*)>(.*?)</li>", re.S)
NUM = r"[〇一二三四五六七八九十百\d]+"
NUMS = rf"{NUM}(?:\s*[、・,，]\s*{NUM})*"
VOL_A = re.compile(rf"巻第?\s*({NUMS})")          # 巻第五 / 巻一、四、五、七
VOL_B = re.compile(rf"第?\s*({NUMS})\s*巻")        # 第一・三・四・六巻 / 五巻
VOL_C = re.compile(rf"第\s*({NUMS})\s*$")          # （光起本）第三・四（末尾のみ）
KANJI = {"〇": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
UNBALANCED = re.compile(r"[「」『』《》（）()]")


class Stop(RuntimeError):
    """403/429/5xx。以降のアクセスをやめる。"""


def clean(s: str) -> str:
    s = re.sub(r"<[^>]+>", "", s)
    return re.sub(r"\s+", " ", H.unescape(s)).strip()


def get(url: str) -> str | None:
    """取得して本文を返す。403/429/5xx は Stop で全体を止める。"""
    res = common_http.get(url)
    if res.status_code in (403, 429) or res.status_code >= 500:
        raise Stop(f"HTTP {res.status_code}: {url}")
    if res.status_code >= 400:
        print(f"warn: HTTP {res.status_code}（スキップ）: {url}", file=sys.stderr)
        return None
    return res.text


def date_range(period: str) -> tuple[str, str] | None:
    m = DATE_PAT.search(period)
    if not m:
        return None
    y1, mo1, d1, y2, mo2, d2 = m.groups()
    y2 = y2 or y1
    mo2 = mo2 or mo1
    try:
        start = dt.date(int(y1), int(mo1), int(d1))
        end = dt.date(int(y2), int(mo2), int(d2))
    except ValueError:
        return None
    if end < start:
        return None
    return start.isoformat(), end.isoformat()


def venue_and_period(page: str) -> tuple[str, str]:
    rows = {clean(k): clean(v) for k, v in ROW_PAT.findall(page)}
    return rows.get("会場", ""), rows.get("期間", "")


def exhibits(page: str) -> list[tuple[str | None, str, str]]:
    """「主な展示品」の行を (指定, 行テキスト, 出所) で返す。

    出所は「箇条書き」（ul.event-list-01、重文は li の class="property"）か「図版キャプション」（figcaption）。
    キャプション末尾の「重文」「国宝」は指定として外す。
    """
    m = re.search(r"主な展示品(.*?)</section>", page, re.S)
    if not m:
        return []
    body = m.group(1)
    out: list[tuple[str | None, str, str]] = []
    for attrs, li in LI_PAT.findall(body):
        text = clean(li)
        if text:
            out.append(("important-cultural-property" if "property" in attrs else None, text, "箇条書き"))
    for cap in re.findall(r"<figcaption[^>]*>(.*?)</figcaption>", body, re.S):
        text = clean(cap)
        if not text:
            continue
        designation = None
        if text.endswith("重文"):
            designation, text = "important-cultural-property", text[:-2].strip()
        elif text.endswith("国宝"):
            designation, text = "national-treasure", text[:-2].strip()
        out.append((designation, text, "図版キャプション"))
    return out


def kanji_to_int(s: str) -> int:
    if s.isdigit():
        return int(s)
    if s in KANJI:
        return KANJI[s]
    if s == "十":
        return 10
    if len(s) == 2 and s[0] == "十" and s[1] in KANJI:
        return 10 + KANJI[s[1]]
    if len(s) == 2 and s[1] == "十" and s[0] in KANJI:
        return KANJI[s[0]] * 10
    if len(s) == 3 and s[1] == "十" and s[0] in KANJI and s[2] in KANJI:
        return KANJI[s[0]] * 10 + KANJI[s[2]]
    raise ValueError(s)


def volumes_of(nums: str) -> list[int]:
    return [kanji_to_int(x) for x in re.split(r"\s*[、・,，]\s*", nums.strip())]


def is_name(s: str) -> bool:
    """作者名らしい語か（数字・区切り・指定名などを除く）。"""
    return len(s) <= 12 and not re.search(r"[、，,\d]|指定|文化財|展示|期間|紙背|時代", s)


class Reject(Exception):
    """収録しない理由。"""


def parse_line(text: str) -> dict:
    """行を作品に分ける。title は作品名だけ、作者・時代・巻・注記（括弧内）を分けて返す。

    分けられない行は Reject を投げる。
    """
    t = re.sub(r"^[★◎\s]+", "", text)
    t = re.sub(r"[＜<].*?[＞>]", "", t)
    t = re.sub(r"[［\[].*?[］\]]", "", t)
    t = re.sub(r"※.*$", "", t).strip()
    if re.search(r"都合により|変更いたし|ご了承|展示期間", t):
        raise Reject("注記文")
    # 時代: 末尾の（時代）。明治以降・時代語なしは収録しない
    m = re.search(r"[（(]([^（）()]*)[）)]\s*$", t)
    if not m:
        raise Reject("時代が読めない")
    era = m.group(1).strip()
    t = t[: m.start()].strip()
    # 括弧の中に注記が続く形（例「薫聖教のうち、平安時代」）は最後の語だけを時代にする
    quals: list[str] = []
    if "、" in era:
        parts = era.split("、")
        era = parts[-1].strip()
        quals.append("、".join(parts[:-1]).strip())
    if (MEIJI_LATER.search(era) and not is_copy(t)) or not ERA_PAT.search(era):
        raise Reject(f"時代の対象外（{era}）")
    # 残りの括弧は注記（版・所蔵の注）として raw_note に回す

    def take(mm: re.Match) -> str:
        q = mm.group(1).strip()
        if q and "展示" not in q:
            quals.append(q)
        return " "

    t = re.sub(r"[（(]([^（）()]*)[）)]", take, t).strip()
    # 巻: 「巻第五」「第一・三・四・六巻」「第三・四」（末尾）
    volumes = None
    for pat in (VOL_A, VOL_B, VOL_C):
        mm = pat.search(t)
        if mm:
            try:
                volumes = volumes_of(mm.group(1))
            except ValueError as e:
                raise Reject(f"巻の数字を読めない（{e}）")
            t = (t[: mm.start()] + t[mm.end():]).strip()
            break
    if UNBALANCED.search(t.replace("「", "").replace("」", "").replace("『", "").replace("』", "")):
        raise Reject("括弧の対応が取れない")
    if "《" in t or "》" in t:
        raise Reject("括弧の対応が取れない（《》）")
    if t.count("「") != t.count("」") or t.count("『") != t.count("』"):
        raise Reject("括弧の対応が取れない")
    artist = None
    if "「" in t or "『" in t:
        pair = re.search(r"^(.*?)[「『]([^「」『』]+)[」』](.*)$", t)
        if not pair:
            raise Reject("括弧の対応が取れない")
        before, title, after = pair.group(1).strip(), pair.group(2).strip(), pair.group(3).strip()
        mv = re.match(rf"^第\s*({NUMS})\s*", after)  # 「…」（版）第三・四 作者筆
        if mv and volumes is None:
            try:
                volumes = volumes_of(mv.group(1))
            except ValueError as e:
                raise Reject(f"巻の数字を読めない（{e}）")
            after = after[mv.end():].strip()
        if after:
            after_artist = after[:-1].strip() if after.endswith("筆") else after
            after_artist = after_artist.lstrip("、 ").strip()
            if not after_artist or not is_name(after_artist):
                raise Reject(f"括弧の後に語が続く（{after}）")
            artist = after_artist
            after = ""
        if before.endswith("本"):  # 例「谷文晁本「石山寺縁起絵巻」」→ 版の注
            quals.append(before)
        elif before:
            artist = before.rstrip("筆").strip() or None
    elif "筆" in t:
        head, _, tail = t.partition("筆")
        if head.strip() and " " in head.strip():  # 「作品名 作者筆」
            title, _, artist = head.strip().rpartition(" ")
            artist, title = artist.strip(), title.strip()
            if tail.strip():
                raise Reject("作者の後に語が続く")
        else:  # 「作者筆 作品名」
            artist, title = head.strip() or None, tail.strip()
    else:
        title = t.strip()
    title = title.strip(" 　、")
    if not title or UNBALANCED.search(title):
        raise Reject("作品名を分けられない")
    return {"title": title, "artist": artist, "era": era, "volumes": volumes, "quals": quals}


def build_items(entries: list[tuple[str | None, str, str]], start: str, end: str) -> tuple[list[dict], list[str]]:
    """展覧会内の作品レコードを作る。同じ entity_key は 1 件にまとめる。"""
    items: dict[str, dict] = {}
    rejected: list[str] = []
    for designation, text, source in entries:
        try:
            p = parse_line(text)
        except Reject as r:
            rejected.append(f"{text}（{r}）")
            continue
        vols = p["volumes"] or [None]
        for n in vols:
            artist_key = p["artist"] or "作者不詳"
            key = f"ext:{HOLDER_UNKNOWN}:{p['title']}:{artist_key}:{n if n is not None else 0}"
            note = f"公式サイト「主な展示品」欄（{source}）の記載: {text}（全点の出品目録ではない）"
            if p["quals"]:
                note += "。注記: " + "、".join(p["quals"])
            if key in items:
                prev = items[key]
                if designation and not prev["designation"]:
                    prev["designation"] = designation
                if p["quals"] and (prev["_quals"] != p["quals"]):
                    rejected.append(f"{text}（同じ作品・巻が注記違いで重複。先の行を残す）")
                continue
            items[key] = {
                "raw_catalog_id": None,
                "base_catalog_id": None,
                "normalized_catalog_id": None,
                "volume_index": n,
                "entity_key": key,
                "designation": designation,
                "title": p["title"],
                "volume_or_part": f"第{n}巻" if n else None,
                "artist": p["artist"],
                "era": p["era"],
                "holder": None,
                "gallery": None,
                "start_date": start,
                "end_date": end,
                "raw_note": note,
                "_quals": p["quals"],
            }
    out = []
    for it in items.values():
        it.pop("_quals", None)
        out.append(it)
    return out, rejected


def existing_keys() -> tuple[set[tuple[str, str]], set[str]]:
    dates, urls = set(), set()
    for f in OUT_DIR.glob("*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        dates.add((d.get("default_start_date"), d.get("default_end_date")))
        urls.add(d.get("source_url", ""))
    return dates, urls


def target_name(year: str, season: str | None) -> str:
    tag = SEASON_TAG[season]
    return f"{year}_{tag}_shikibuten.json" if tag else f"{year}_shikibuten.json"


def main() -> int:
    try:
        sitemap = get(SITEMAP_URL)
    except Stop as s:
        print(f"停止: {s}", file=sys.stderr)
        return 1
    if not sitemap:
        print("サイトマップを読めませんでした", file=sys.stderr)
        return 1
    pages = []
    for loc in re.findall(r"<loc>([^<]+)</loc>", sitemap):
        m = EXHIBITION_PAT.match(loc.strip())
        if m:
            pages.append((loc.strip(), m.group(1), m.group(2)))
    pages.sort(key=lambda p: (p[1], p[2] or ""))
    print(f"石山寺と紫式部展の候補ページ {len(pages)} 件")

    known_dates, known_urls = existing_keys()
    scraped_at = dt.datetime.now(JST).isoformat(timespec="seconds")
    wrote = 0
    try:
        for url, year, season in pages:
            if url in known_urls:
                continue
            page = get(url)
            if page is None:
                continue
            venue, period = venue_and_period(page)
            if VENUE_KEY not in venue:
                print(f"{url}: 会場が豊浄殿ではない（{venue or '読めず'}）。対象外")
                continue
            rng = date_range(period)
            if rng is None:
                print(f"警告・書き出しません: {url}: 期間を読めません（{period}）")
                continue
            if rng in known_dates:
                print(f"{url}: 会期が既存ファイルと一致するため触りません")
                continue
            title_m = re.search(r"<h1[^>]*>(.*?)</h1>", page, re.S)
            title = clean(title_m.group(1)) if title_m else url
            entries = exhibits(page)
            items, rejected = build_items(entries, rng[0], rng[1])
            if not items:
                print(f"警告・書き出しません: {url}: 主な展示品を 1 点も収録できません（読んだ行 {len(entries)}）")
                continue
            for r in rejected:
                print(f"注意（収録しない）: {url}: {r}", file=sys.stderr)
            out = OUT_DIR / target_name(year, season)
            if out.exists():
                print(f"{out.name}: 既にあるため触りません")
                continue
            record = {
                "schema_version": "1.0.0",
                "institution_code": "ishiyamadera",
                "venue": VENUE,
                "exhibition_title": title,
                "is_special": True,
                "default_start_date": rng[0],
                "default_end_date": rng[1],
                "source_url": url,
                "archived_from_wayback": False,
                "scraped_at": scraped_at,
                "items": items,
            }
            OUT_DIR.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"wrote {out} ({len(items)} items)")
            known_dates.add(rng)
            wrote += 1
    except Stop as s:
        print(f"停止: {s}", file=sys.stderr)
        return 1
    print(f"新規 {wrote} 件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
