#!/usr/bin/env python3
"""徳川美術館「名品コレクション展示室」（常設）の出品リスト PDF を data/tokugawa/exhibitions/ に保存する。

使い方: python3 scripts/tokugawa/scrape_tokugawa_collection.py

展覧会ページにリンクされた list_of_works_on_display.pdf（会期ごとに差し替わる）を読む。
表の列は語の座標で分ける。番号が 1 から連番にならない・列見出しが無いなど、読み取りに
自信が持てないときは何も書かずにエラー終了する（週次処理では失敗として気づける）。
依存: 標準ライブラリと pdftotext（poppler-utils）。
"""

from __future__ import annotations

import datetime as dt
import html
import json
import re
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "holdings"))
sys.path.insert(0, str(ROOT / "scripts"))
from common import volume_number  # noqa: E402
import common_http  # noqa: E402

PAGE_URL = "https://www.tokugawa-art-museum.jp/exhibitions/"
OUT_DIR = ROOT / "data" / "tokugawa" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
HOLDER = "徳川美術館"
DESIG = {"⦿": "national-treasure", "◎": "important-cultural-property",
         "〇": "important-art-object", "○": "important-art-object"}
ROW_REACH = 17.0  # 番号の行から上下この範囲の語を同じ作品とみなす
_WORD = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="[\d.]+" yMax="[\d.]+">(.*?)</word>')


def pages_of(pdf: bytes) -> list[list[tuple[float, float, str]]]:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        out = subprocess.run(["pdftotext", "-bbox", str(path), "-"], check=True,
                             capture_output=True, text=True).stdout
    return [[(float(x), float(y), html.unescape(w)) for x, y, w in _WORD.findall(p)]
            for p in out.split("<page ")[1:]]


def columns_of(words) -> dict[str, float] | None:
    """列見出しの左端。見出しの無いページ（解説だけのページ）は None。"""
    at = {w: x for x, _, w in words if w in ("No.", "名", "時代", "期間")}
    owner = [x for x, _, w in words if w.startswith("作者")]
    if len(at) != 4 or not owner:
        return None
    return {"mark": at["No."] + 39, "title": at["名"] - 7, "owner": owner[0] - 8,
            "era": at["時代"] - 9, "century": at["時代"] + 100, "period": at["期間"] - 10}


def rows_of(pdf: bytes) -> list[dict]:
    rows: list[dict] = []
    cols = None
    for words in pages_of(pdf):
        cols = columns_of(words) or cols
        if not cols:
            continue
        anchors = [(y, int(w)) for x, y, w in words if x < cols["mark"] and w.isdigit()]
        for ay, number in anchors:
            cells = {k: [] for k in ("mark", "title", "owner", "era", "century", "period")}
            for x, y, w in sorted(words, key=lambda t: (round(t[1] / 4), t[0])):
                if abs(y - ay) > ROW_REACH or x < cols["mark"]:
                    continue
                if min(anchors, key=lambda a: abs(a[0] - y))[0] != ay:
                    continue
                name = next(k for k in reversed(list(cells)) if x >= cols[k] or k == "mark")
                cells[name].append(w)
            rows.append({"no": number, **{k: " ".join(v) for k, v in cells.items()}})
    numbers = [r["no"] for r in rows]
    # 番号は展示の章ごとに 1 から振り直される
    if not rows or numbers[0] != 1 or any(b not in (a + 1, 1) for a, b in zip(numbers, numbers[1:])):
        raise ValueError(f"番号が連番になりません: {numbers[:200]}")
    empty = [r["no"] for r in rows if not r["title"]]
    if empty:
        raise ValueError(f"作品名が読めない行があります: {empty}")
    return rows


def periods_of(text: str) -> tuple[str, str, dict[str, tuple[str, str]]]:
    """PDF 冒頭の会期と、A/B/C の展示期間。"""
    s = unicodedata.normalize("NFKC", text)
    # 「令和９年(2027)」の西暦。冒頭の「2026年12月15日現在」は作成日なので使わない
    year = re.search(r"令和\s*\d+年\s*\((20\d\d)\)", s)
    head = re.search(r"(\d{1,2})月(\d{1,2})日\([^)]*\)\s*~\s*(\d{1,2})月(\d{1,2})日", s)
    if not year or not head:
        raise ValueError("会期が読めません")
    y = int(year[1])

    def day(m: str, d: str) -> str:
        return dt.date(y + (int(m) < int(head[1])), int(m), int(d)).isoformat()

    parts = {k: (day(m1, d1), day(m2, d2)) for k, m1, d1, m2, d2 in re.findall(
        r"([A-F]):(\d{1,2})/(\d{1,2})\([^)]*\)~(\d{1,2})/(\d{1,2})", s)}
    return day(head[1], head[2]), day(head[3], head[4]), parts


def items_of(row: dict, start: str, end: str, parts: dict) -> list[dict]:
    title = unicodedata.normalize("NFC", row["title"]).strip()
    owner = row["owner"].strip() or None
    # 長い作品名が所蔵者の列にはみ出したときは、閉じ括弧までを作品名に戻す
    if (title.count("(") > title.count(")")) and owner and ")" in owner:
        head, _, rest = owner.partition(")")
        title, owner = f"{title} {head})", rest.strip() or None
    artist = None
    m = re.match(r"(.+?[筆作])(?:\s|$)", owner or "")
    if m:
        artist = m[1]
    holder = HOLDER
    m = re.search(r"(\S+?)蔵$", owner or "")
    if m:
        holder = m[1]
    # 展示期間の記号（A, ＡＢ など）。無ければ会期を通して展示
    marks = unicodedata.normalize("NFKC", row["period"]).replace(" ", "")
    unknown = [k for k in marks if k not in parts]
    if unknown:
        raise ValueError(f"展示期間の記号が読めません: No.{row['no']} {row['period']}")
    spans: list[list[str]] = []
    for k in sorted(marks):
        s, e = parts[k]
        if spans and dt.date.fromisoformat(s) - dt.date.fromisoformat(spans[-1][1]) <= dt.timedelta(days=1):
            spans[-1][1] = e
        else:
            spans.append([s, e])
    volumes: list[str | None] = [None]
    m = re.search(r"\s*\d+巻の内\s*([上中下](?:[･・][上中下])*)巻", title)
    if m:
        title = title[:m.start()].strip()
        volumes = [f"{v}巻" for v in re.split("[･・]", m[1])]
    era = " ".join(x for x in (row["era"], row["century"]) if x) or None
    out = []
    for label in volumes:
        index = volume_number(label) if label else None
        for s, e in spans or [[start, end]]:
            out.append({
                "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
                "volume_index": index,
                "entity_key": f"ext:{holder}:{title}:{artist or '作者不詳'}:{index or 0}",
                "designation": DESIG.get(row["mark"].strip()), "title": title, "volume_or_part": label,
                "artist": artist, "era": era, "holder": holder, "gallery": "名品コレクション展示室",
                "start_date": s, "end_date": e, "date_overridden_by_note": (s, e) != (start, end),
                "scene_note": None,
                "raw_note": " ".join(x for x in (owner, row["period"]) if x) or None,
            })
    return out


def main() -> int:
    page = common_http.get(PAGE_URL)
    page.raise_for_status()
    link = re.search(r'href="([^"]*list_of_works_on_display\.pdf)"', page.text)
    if not link:
        print("出品リストへのリンクがありません", file=sys.stderr)
        return 1
    res = common_http.get(link[1])
    res.raise_for_status()
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(res.content)
        text = subprocess.run(["pdftotext", "-layout", str(path), "-"], check=True,
                              capture_output=True, text=True).stdout
    start, end, parts = periods_of(text)
    items = [i for row in rows_of(res.content) for i in items_of(row, start, end, parts)]
    out = OUT_DIR / f"collection_{start}.json"
    record = {
        "schema_version": "1.0.0", "institution_code": "tokugawa", "venue": "徳川美術館",
        "exhibition_title": "名品コレクション展示室", "is_special": False,
        "default_start_date": start, "default_end_date": end, "source_url": link[1],
        "archived_from_wayback": False,
        "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"), "items": items,
    }
    if out.exists():
        old = json.loads(out.read_text(encoding="utf-8"))
        key = lambda r: [(i["title"], i["volume_or_part"], i["start_date"], i["end_date"]) for i in r["items"]]
        if key(old) == key(record):  # apply_ids.py が ID を置き換えるので、ID は比べない
            print(f"{out.name}: 変更なし")
            return 0
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out} ({len(items)} items)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
