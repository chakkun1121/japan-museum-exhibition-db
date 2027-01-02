#!/usr/bin/env python3
"""神戸市立博物館「コレクション展示」の展示作品リストを data/kobecity/exhibitions/ に保存する。

使い方:
  python3 scripts/kobecity/scrape_kobecity_collection.py
  python3 scripts/kobecity/scrape_kobecity_collection.py --ids 48,49 --out DIR   # 検証用（DIR に書き出す）

「今後の展示」「これまでの展示」（gallery/collection/{upcoming,past}?type=1..4）の一覧から
展示 ID（gallery/collection/detail?id=N）を集め、data/ に無い展示だけ詳細ページを取得する。
既に data/ にある展示（source_url が同じ、または会期と展覧会名が同じ）は取得も上書きもしない。

- 作品リストは「展示作品リスト」の行（作品名・時代・材質・点数・所蔵）から読む。
  作者は取らない（作者不詳として扱う）。時代が明治以降を含む、または時代が確認できない行は
  収録せず警告する。
- 一覧は type=1..4 のみ読む（type=5 は詳細へのリンクが無く、type=6,7 は 500 を返すことを確認済み）。
- 403 / 429 / 5xx が返ったらそのサイトへのアクセスを中止し、回避せず終了コード 1 で終わる。
- 依存は標準ライブラリのみ。生の HTML は保存しない。
"""

from __future__ import annotations

import argparse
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

BASE = "https://www.kobecitymuseum.jp"
INSTITUTION = "kobecity"
VENUE = "神戸市立博物館"
OUT_DIR = ROOT / "data" / INSTITUTION / "exhibitions"
LIST_TYPES = (1, 2, 3, 4)
LIST_KINDS = ("upcoming", "past")
JST = dt.timezone(dt.timedelta(hours=9))

DETAIL_LINK = re.compile(
    r'<li[^>]*>\s*<a href="[^"]*/gallery/collection/detail\?id=(\d+)">(.*?)</a>\s*'
    r'(?:\s|&nbsp;)*<span class="date_c">(.*?)</span>',
    re.S,
)
DATE = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日")
MEIJI_PLUS = re.compile(r"明治|大正|昭和|平成|令和")
PRE_MEIJI_WORD = re.compile(
    r"縄文|弥生|古墳|飛鳥|奈良|平安|鎌倉|南北朝|室町|戦国|桃山|安土|江戸|近世|中世|古代|"
    r"元和|寛永|正保|慶安|承応|明暦|万治|寛文|延宝|天和|貞享|元禄|宝永|正徳|享保|元文|寛保|"
    r"延享|寛延|宝暦|明和|安永|天明|寛政|享和|文化|文政|天保|弘化|嘉永|安政|万延|文久|元治|慶長"
)
CENTURY = re.compile(r"(\d+)世紀")
YEAR = re.compile(r"(?<!\d)(\d{4})(?!\d)")
FIELD_SEP = re.compile(r"[\u3000 \t]+")


class SiteError(RuntimeError):
    """403 / 429 / 5xx などサイト側の拒否。アクセスを中止する。"""


def fetch(url: str) -> str | None:
    r = common_http.get(url)
    if r.status_code in (403, 429) or r.status_code >= 500:
        raise SiteError(f"HTTP {r.status_code}: {url}（このサイトへのアクセスを中止）")
    if r.status_code != 200:
        print(f"warn: HTTP {r.status_code}: {url}", file=sys.stderr)
        return None
    return r.text


def text_of(fragment: str) -> str:
    """HTML 断片からタグを除いた素のテキスト（<br> は空白、全角空白は残す）。"""
    s = re.sub(r"<br\s*/?>", " ", fragment)
    s = re.sub(r"<rt>.*?</rt>|<rp>.*?</rp>", "", s, flags=re.S)  # ルビの読みは捨てる
    s = re.sub(r"<[^>]+>", "", s)
    return H.unescape(s).replace("\r", " ").replace("\n", " ").strip()


def iso_dates(s: str) -> list[str]:
    return [f"{int(y):04d}-{int(m):02d}-{int(d):02d}" for y, m, d in DATE.findall(s)]


def parse_list(page: str) -> list[dict]:
    out = []
    for pid, title, span in DETAIL_LINK.findall(page):
        dates = iso_dates(span)
        if len(dates) != 2:
            print(f"warn: 一覧の会期を読めません（id={pid}）: {span}", file=sys.stderr)
            continue
        out.append({"id": pid, "title": " ".join(text_of(title).split()), "start": dates[0], "end": dates[1]})
    return out


def classify(fields: list[str]) -> tuple[bool, str]:
    """作品行を収録するか判定し、収録する場合は時代の表記（作品名の後ろの欄）を返す。"""
    line = " ".join(fields)
    if fields[0].startswith("※"):
        return False, "注記行（作品ではない）"
    if is_copy(fields[0]) and not re.search(r"複製|レプリカ", line) and len(fields) > 1:
        return True, next((f for f in fields[1:] if PRE_MEIJI_WORD.search(f) or MEIJI_PLUS.search(f) or YEAR.search(f)), fields[1])
    if re.search(r"複製|レプリカ|模造|復元", line):
        return False, "複製・復元品（原品ではない）"
    if MEIJI_PLUS.search(line):
        return False, "明治以降の記載を含む"
    years = [int(y) for y in YEAR.findall(line)]
    if any(y >= 1868 for y in years):
        return False, "明治以降の年を含む"
    rest = fields[1:]  # 作品名（先頭欄）の中の年号・時代語は時代欄として数えない
    if years and max(years) < 1868:
        marker = next((f for f in rest if YEAR.search(f)), None)
        if marker:
            return True, marker
    marker = next((f for f in rest if PRE_MEIJI_WORD.search(f)), None)
    if marker:
        return True, marker
    if CENTURY.search(line):
        # 「19世紀」だけでは明治以降かどうか決められない
        return False, "世紀表記のみで時代を確定できない"
    return False, "時代欄を確認できない（制作年不詳、または時代が作品名の中にだけある）"


def parse_items(detail: str, start: str, end: str, theme: str) -> tuple[list[dict], list[str]]:
    warns: list[str] = []
    m = re.search(r"<h3>展示作品リスト</h3>\s*<ul class=\"art_list\">(.*?)</ul>", detail, re.S)
    if not m:
        return [], ["展示作品リストが無い"]
    gallery = f"コレクション展示室（{theme}）"
    items: list[dict] = []
    rows: list[list[str]] = []
    for li in re.findall(r"<li>(.*?)</li>", m.group(1), re.S):
        text = text_of(li)
        if not text:
            continue
        fields = [f for f in FIELD_SEP.split(text) if f]
        fields = [f for part in fields for f in part.split("、")]  # 旧形式の「、」区切り
        ok, era_or_reason = classify(fields)
        if not ok:
            warns.append(f"除外（{era_or_reason}）: {text}")
            continue
        title = fields[0]
        if len(title) < 2:
            warns.append(f"作品名が怪しい（要確認）: {text}")
        rows.append(fields)
        items.append({
            "raw_catalog_id": None,
            "base_catalog_id": None,
            "normalized_catalog_id": None,
            "volume_index": None,
            "entity_key": f"ext:{VENUE}:{title}:作者不詳:0",
            "designation": None,
            "title": title,
            "volume_or_part": None,
            "artist": None,
            "era": era_or_reason if len(era_or_reason) <= 60 else era_or_reason[:60],
            "holder": VENUE,
            "gallery": gallery,
            "start_date": start,
            "end_date": end,
            "date_overridden_by_note": False,
            "scene_note": None,
            "raw_note": f"公式「展示作品リスト」の記載: {text}",
            "list_number": None,
        })
    # 「作者 作品名」の順の行が混ざると、同じ作者名が別の作品名として並ぶ。
    # その場合は作品名を取り違えているので、この展示は書き出さない。
    seen: dict[str, set[str]] = {}
    for it, row in zip(items, rows):
        seen.setdefault(it["title"], set()).add(row[1] if len(row) > 1 else "")
    clash = [t for t, seconds in seen.items() if len(seconds) > 1 and len(seen) and any(seconds)]
    if clash:
        return [], [f"作品名の並びが不確か（作者先頭の可能性）: {', '.join(clash[:3])}"]
    return items, warns


def existing_index() -> tuple[set[str], set[tuple[str, str, str]]]:
    urls: set[str] = set()
    periods: set[tuple[str, str, str]] = set()
    for p in OUT_DIR.glob("*.json"):
        d = json.loads(p.read_text(encoding="utf-8"))
        urls.add(d.get("source_url", ""))
        periods.add((d.get("default_start_date", ""), d.get("default_end_date", ""), d.get("exhibition_title", "")))
    return urls, periods


def build(detail_id: str, entry: dict, out_dir: Path, scraped: str, known_urls: set[str],
          known_periods: set[tuple[str, str, str]]) -> str:
    url = f"{BASE}/gallery/collection/detail?id={detail_id}"
    if url in known_urls:
        return "既存（source_url 一致）"
    start, end = entry["start"], entry["end"]
    page = fetch(url)
    if page is None:
        return "詳細ページを取得できない"
    body = page[page.find('class="detail_head"'):] if 'class="detail_head"' in page else page
    h2 = re.search(r"<h2>((?:(?!</h2>).)*?)<span class=\"date\">", body, re.S)
    title = " ".join(text_of(h2.group(1)).split()) if h2 else entry["title"]
    theme_m = re.search(r'<h1 class="detail_head">(.*?)</h1>', page, re.S)
    theme = text_of(theme_m.group(1)).split(" これ")[0].strip() if theme_m else "不明"
    if (start, end, title) in known_periods:
        return "既存（会期と展覧会名が一致）"
    items, warns = parse_items(page, start, end, theme)
    for w in warns:
        print(f"warn: id={detail_id} {title}: {w}", file=sys.stderr)
    if not items:
        return "収録できる作品なし"
    record = {
        "schema_version": "1.0.0",
        "institution_code": INSTITUTION,
        "venue": VENUE,
        "exhibition_title": title,
        "is_special": False,
        "default_start_date": start,
        "default_end_date": end,
        "source_url": url,
        "archived_from_wayback": False,
        "scraped_at": scraped,
        "items": items,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{start[:7]}_collection_{detail_id}.json"
    if path.exists():
        return "既存ファイル（上書きしない）"
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return f"追加 {len(items)} 件 -> {path.name}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ids", help="検証用: 展示 ID をカンマ区切りで指定（一覧を読まない）")
    ap.add_argument("--out", type=Path, default=OUT_DIR, help="出力先（既定: data/kobecity/exhibitions）")
    args = ap.parse_args()
    scraped = dt.datetime.now(JST).isoformat(timespec="seconds")
    known_urls, known_periods = existing_index()
    try:
        if args.ids:
            entries = [{"id": i.strip(), "title": "", "start": "", "end": ""} for i in args.ids.split(",") if i.strip()]
            # 検証用は会期を詳細ページから読む（一覧に無いため）
            for e in entries:
                page = fetch(f"{BASE}/gallery/collection/detail?id={e['id']}")
                if page is None:
                    continue
                h2 = re.search(r"<h2>(?:(?!</h2>).)*?<span class=\"date\">(.*?)</span>", page, re.S)
                dates = iso_dates(h2.group(1)) if h2 else []
                if len(dates) == 2:
                    e["start"], e["end"] = dates
                print(f"id={e['id']} {e['start']}..{e['end']}", file=sys.stderr)
            results = [(e["id"], build(e["id"], e, args.out, scraped, set(), set())) for e in entries if e["start"]]
        else:
            entries = []
            for kind in LIST_KINDS:
                for t in LIST_TYPES:
                    page = fetch(f"{BASE}/gallery/collection/{kind}?type={t}")
                    if page is None:
                        continue
                    found = parse_list(page)
                    print(f"一覧 {kind}?type={t}: {len(found)} 件", file=sys.stderr)
                    entries.extend(found)
            seen: set[str] = set()
            results = []
            for e in entries:
                if e["id"] in seen:
                    continue
                seen.add(e["id"])
                results.append((e["id"], build(e["id"], e, args.out, scraped, known_urls, known_periods)))
    except SiteError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    added = [r for r in results if r[1].startswith("追加")]
    for rid, msg in results:
        print(f"id={rid}: {msg}", file=sys.stderr)
    print(f"追加 {len(added)} 件 / 対象 {len(results)} 件", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
