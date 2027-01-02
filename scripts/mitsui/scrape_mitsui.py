#!/usr/bin/env python3
"""三井記念美術館の開催中の展覧会の出品目録 PDF から、明治より前の作品を data/mitsui/exhibitions/ に保存する。

使い方:
  python3 scripts/mitsui/scrape_mitsui.py
      「開催中の展覧会」ページの出品目録を読む。同じ会期の収録済みデータ（list_status が「部分」で
      始まるものを除く）があれば何もしない。公式サイトの目録リンクは開催中にしか出ない。
  python3 scripts/mitsui/scrape_mitsui.py --pdf FILE --start YYYY-MM-DD --end YYYY-MM-DD --title 展覧会名
      手元の目録を読み、標準出力に JSON を出す（手作業データとの照合用）。

読み方: 目録は表なので、pdftotext -bbox-layout の座標で、作品番号の行に近い文字を 1 作品にまとめる。
作品名か時代が読めない行が 1 つでもあれば書き出さずに失敗する。依存は標準ライブラリと pdftotext。
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import html
import json
import re
import subprocess
import sys
import tempfile
import unicodedata
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "special"))
import common_http  # noqa: E402
from copies import is_copy  # noqa: E402
from listers import _periods  # noqa: E402

PAGE = "https://www.mitsui-museum.jp/exhibition/index.html"
DATA_DIR = ROOT / "data" / "mitsui" / "exhibitions"
VENUE = "三井記念美術館"
JST = dt.timezone(dt.timedelta(hours=9))

LINE = re.compile(r'<line xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</line>', re.S)
WORD = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>')
PREFIX = re.compile(r"(国宝|重要文化財|重文|重要美術品|重美) (.+)")
NUMBER = re.compile(r"\d{1,2}(?:-\d{1,3}){1,2}")
COUNT = re.compile(r"(?:\d+\s*[幅巻冊隻口具合面領枚通軀躯基本点組双曲腰振頭対紙帖鉢客揃双艘羽頚顆個]|各)")
ERA = re.compile(r"時代|世紀|近代|現代|(?:明治|大正|昭和|平成|令和)\s*\d+")
POST = re.compile(r"明治|大正|昭和|平成|令和|近代|現代")
PHOTO = re.compile(r"写真|説明用")  # 参考展示の写真パネルは作品ではない
DESIGNATION = {"国宝": "national-treasure", "重要文化財": "important-cultural-property",
               "重文": "important-cultural-property", "重要美術品": "important-art-object",
               "重美": "important-art-object"}


def nfkc(text: str) -> str:
    # 丸括弧と波ダッシュは手作業データの表記（全角・〜）にそろえる
    s = unicodedata.normalize("NFKC", text).replace("(", "（").replace(")", "）").replace("~", "〜")
    s = re.sub(r"\s*〜\s*", "〜", s)
    s = re.sub(r"(?<=[^\x00-\x7f]) (?=\d)|(?<=\d) (?=[^\x00-\x7f])", "", s)
    return re.sub(r"\s+", " ", s).strip()


def pdf_lines(path: str) -> list[list[tuple[float, float, float, float, str]]]:
    xml = subprocess.run(["pdftotext", "-bbox-layout", path, "-"], check=True,
                         capture_output=True, text=True).stdout
    pages = []
    for page in xml.split("<page ")[1:]:
        lines = []
        for *_, body in LINE.findall(page):
            # 1 行に列がまたがることがあるので、間の空いた単語は別の区切りにする
            segments: list[list] = []
            for x0, y0, x1, y1, word in WORD.findall(body):
                box = [float(x0), float(y0), float(x1), float(y1), html.unescape(word)]
                if segments and box[0] - segments[-1][2] < 5:
                    segments[-1][2] = box[2]
                    segments[-1][4] += " " + box[4]
                else:
                    segments.append(box)
            for x0, y0, x1, y1, text in segments:
                text = nfkc(text)
                m = PREFIX.fullmatch(text)
                if m:  # 指定と作品名が 1 区切り
                    lines.append((x0 - 1000, y0, x1, y1, m[1]))
                    text, x0 = m[2], x0 + 41
                if text:
                    lines.append((x0, y0, x1, y1, text))
        pages.append(lines)
    return pages


def parse(path: str) -> list[dict]:
    items, errors, gallery, owner_label = [], [], None, None
    for page_no, lines in enumerate(pdf_lines(path), 1):
        # 番号や作品をまとめた行（「5-14〜5-15」「①…②…」）は内訳を読めないので、書き出さない
        grouped = [l[4] for l in lines if 0 <= l[0] < 60 and re.match(r"\d+-\d+.*〜", l[4])]
        grouped += [l[4] for l in lines if re.search(r"^[①-⑳].{3,}", l[4]) and l[0] > 100]
        if grouped:
            errors.append(f"p{page_no} まとめ書きの行: {grouped}")
        anchors = sorted((l for l in lines if 0 <= l[0] < 60 and NUMBER.fullmatch(l[4])), key=lambda l: l[1])
        if not anchors:
            continue
        heads = {l[4].replace(" ", ""): l for l in lines}
        name_head = heads.get("名称") or heads.get("作品名")
        owner_head = heads.get("旧蔵") or heads.get("所蔵") or heads.get("所蔵先") or heads.get("所蔵者")
        if owner_head:
            owner_label = owner_head[4].replace(" ", "")
        period_x = heads["展示期間"][0] - 30 if "展示期間" in heads else 10_000
        rooms = sorted((l[1], "展示室" + m[1]) for l in lines
                       if (m := re.match(r"展示室\s*(\d+)", l[4])) and l[0] < 60)
        header_ys = [l[1] for l in lines if l[4] in ("番号", "名称", "作品名", "員数", "時代")]
        # 表の見出し行・章見出し（大きい文字）は作品の行に含めない
        body = [l for l in lines if l not in anchors and l[3] - l[1] < 14.5
                and not any(abs(l[1] - y) <= 11 for y in header_ys)
                and not re.match(r"展示室\s*\d", l[4])]
        cells = collections.defaultdict(list)
        for l in body:
            mid = (l[1] + l[3]) / 2
            near = min(anchors, key=lambda a: abs((a[1] + a[3]) / 2 - mid))
            if abs((near[1] + near[3]) / 2 - mid) <= 20:
                cells[near].append(l)
        count_x = (name_head and heads.get("員数", (0,))[0] - 20) or 280
        author_head = heads.get("作者") or heads.get("作者等")
        author_x = 10_000
        if author_head and "員数" in heads and author_head[0] < heads["員数"][0]:
            xs = collections.Counter(round(l[0]) for ls in cells.values() for l in ls
                                     if author_head[0] - 45 <= l[0] < count_x - 12)
            author_x = xs.most_common(1)[0][0] - 2 if xs else author_head[0] - 30
        era_xs = [l[0] for ls in cells.values() for l in ls if ERA.search(l[4]) and l[0] > count_x]
        era_x = collections.Counter(round(x) for x in era_xs).most_common(1)[0][0] - 2 if era_xs else 400
        name_xs = collections.Counter(
            round(l[0]) for ls in cells.values() for l in ls
            if 60 <= l[0] < count_x - 60 and len(l[4]) > 3 and l[4] not in DESIGNATION)
        name_x = name_xs.most_common(1)[0][0] - 12 if name_xs else 90

        for a in anchors:
            row = sorted(cells[a], key=lambda l: (round(l[1] / 4), l[0]))
            designation, side, name, count, artist, rest = None, [], [], [], [], []
            for x0, _, x1, _, text in row:
                if x0 < name_x and not (x0 >= 60 and text not in DESIGNATION and len(text) > 5):
                    if text in DESIGNATION:
                        designation = DESIGNATION[text]
                    elif not re.fullmatch(r"[\d ]+", text):
                        side.append(text)
                elif x0 >= author_x and x0 < count_x - 12:
                    artist.append(text)
                elif x0 < count_x - 12:
                    name.append(text)
                elif x0 >= period_x:
                    side.append(text)
                elif x0 >= era_x:
                    rest.append((x0, text))
                elif COUNT.match(text) and x0 < count_x + 25:
                    count.append(text)
                else:
                    artist.append(text)
            owner_x = owner_head[0] - 35 if owner_head else 505
            era_parts, owner = [], []
            for x0, text in rest:
                m = re.match(r"(.*(?:世紀|[）]|時代))\s+(\S.*)", text)  # 時代と所蔵が 1 行
                if x0 >= owner_x and not ERA.search(text):
                    owner.append(text)
                elif m and not ERA.search(m[2]):
                    era_parts.append(m[1])
                    owner.append(m[2])
                else:
                    era_parts.append(text)
            title = " ".join(name)
            if m := re.fullmatch(r"(.+?) (\d+\s*[幅巻冊隻口具合面領枚通軀躯基本組双曲腰振頭対紙帖鉢客揃艘羽顆個])", title):
                title = m[1]
                count.append(m[2])
            era = re.sub(r"(?<=[・〜]) | (?=[・〜])|(?<=\d) (?=世紀)", "", " ".join(era_parts))
            if PHOTO.search(title):
                continue
            if not title or not ERA.search(era):
                errors.append(f"p{page_no} {a[4]}: 名称={title!r} 時代={era!r}")
                continue
            if POST.search(era) and not is_copy(title):
                continue
            room = [r for y, r in rooms if y <= a[1] + 5]
            holder = VENUE
            owner_text = " ".join(owner).replace("真正極楽寺 真如堂", "真如堂")
            if owner_label != "旧蔵" and owner_label:
                holder = owner_text or None
            elif owner_text in ("個人蔵", "寄託品"):
                holder = "個人蔵" if owner_text == "個人蔵" else None
            note = [f"出品目録番号 {a[4]}"]
            if count:
                note.append("員数 " + " ".join(count))
            if owner_label == "旧蔵" and owner_text:
                note.append("旧蔵 " + owner_text)
            note += side
            artist_text = " ".join(artist) or None
            items.append({
                "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
                "volume_index": None,
                "entity_key": f"ext:{holder or '所蔵者不明'}:{title}:{artist_text or '作者不詳'}:0",
                "designation": designation, "title": title, "volume_or_part": None, "artist": artist_text,
                "era": era, "holder": holder, "gallery": room[-1] if room else gallery,
                "scene_note": None, "raw_note": "／".join(note), "list_number": a[4],
            })
        if rooms:
            gallery = rooms[-1][1]
    if errors:
        raise SystemExit("出品目録を読み切れません:\n" + "\n".join(errors))
    if not items:
        raise SystemExit("出品目録から作品が読めません（PDF の形式を確認してください）")
    return items


def record(items: list[dict], title: str, start: str, end: str, pdf_url: str | None) -> dict:
    for it in items:
        it.update(start_date=start, end_date=end, date_overridden_by_note=False)
    return {
        "schema_version": "1.0.0", "institution_code": "mitsui", "venue": VENUE,
        "exhibition_title": title, "is_special": True,
        "default_start_date": start, "default_end_date": end, "source_url": PAGE,
        "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"),
        "archived_from_wayback": False, "list_source_url": pdf_url,
        "list_status": "出品目録（PDF）取得・全件収録（明治以降を除く。前期・後期の期間は未反映）",
        "items": items,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--pdf")
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--title")
    args = ap.parse_args()
    if args.pdf:
        json.dump(record(parse(args.pdf), args.title, args.start, args.end, None),
                  sys.stdout, ensure_ascii=False, indent=2)
        return 0

    res = common_http.get(PAGE)
    res.raise_for_status()
    page = re.sub(r"(?s)<!--.*?-->", "", res.content.decode("utf-8", "replace"))
    link = re.search(r'href="([^"]*catalog[^"]*\.pdf)"', page)
    title = re.search(r'<p class="title">(.*?)</p>', page, re.S)
    if not link or not title:
        print("開催中の展覧会の出品目録はありません")
        return 0
    head = page[:title.start()]
    periods = _periods(head[-1500:])
    if not periods:
        raise SystemExit("会期が読めません（ページ構成の変更を確認してください）")
    start, end = periods[-1]
    title_text = nfkc(html.unescape(re.sub(r"<[^>]+>", " ", title[1])))

    target = None
    for path in sorted(DATA_DIR.glob("*.json")):
        old = json.loads(path.read_text(encoding="utf-8"))
        if (old["default_start_date"], old["default_end_date"]) == (start, end):
            if not str(old.get("list_status", "")).startswith("部分"):
                print(f"収録済み: {path.name}")
                return 0
            target = path

    pdf_url = urllib.parse.urljoin(PAGE, link[1])
    res = common_http.get(pdf_url, headers={"Accept": common_http.PDF_ACCEPT})
    res.raise_for_status()
    with tempfile.TemporaryDirectory() as d:
        pdf = Path(d, "catalog.pdf")
        pdf.write_bytes(res.content)
        items = parse(str(pdf))
    target = target or DATA_DIR / f"{start.replace('-', '')}.json"
    target.write_text(json.dumps(record(items, title_text, start, end, pdf_url),
                                 ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{target.name}: {len(items)} 件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
