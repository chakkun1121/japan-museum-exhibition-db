#!/usr/bin/env python3
"""名古屋市蓬左文庫（hosa）の展示案内から、出品リスト PDF を読んで data/hosa/exhibitions/ に保存する。

使い方:
  python3 scripts/hosa/scrape_hosa.py
      展示案内（exhibition/index.html）にリンクされた「今年度の展示」「今後の展示」ページを見て、
      出品リストがあり、まだ data/hosa/exhibitions/ に無い展覧会だけを追加する。
  python3 scripts/hosa/scrape_hosa.py --page URL --out DIR --no-skip
      検証用。指定ページだけを見て、既存データに関係なく DIR に書き出す。

既存ファイルは上書きしない（会期の開始日・終了日と source_url が一致するものは収録済みとして飛ばす）。
読み取りに自信が持てない展覧会（番号の欠け・時代が読めない作品・所蔵の凡例が読めない等）は
書き出さず、標準出力に理由を出す。明治以降の作品は除外し、時代が確認できない作品は入れない。
解説文・画像は保存しない。PDF は一時ディレクトリで読み、リポジトリには置かない。
依存: 標準ライブラリと pdftotext（poppler-utils）。
"""

from __future__ import annotations

import argparse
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

INDEX_URL = "https://housa.city.nagoya.jp/exhibition/"
OUT_DIR = ROOT / "data" / "hosa" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
VENUE = "名古屋市蓬左文庫"
ERA_BASE = {"平成": 1988, "令和": 2018, "昭和": 1925}

ROW = re.compile(r"^(\d{1,3}) (.+)$")
MODERN = re.compile(r"明治|大正|昭和|平成|令和|近代|現代|20世紀")


class Skip(Exception):
    """この展覧会は書き出さない（理由を表示して次へ進む）。"""


def fetch_text(url: str) -> str:
    res = common_http.get(url)
    res.raise_for_status()  # 403/429/5xx は例外で止める（回避しない）
    return res.text


def fetch_bytes(url: str, referer: str) -> bytes:
    res = common_http.get(url, referer=referer)
    res.raise_for_status()
    return res.content


def clean(s: str | None) -> str | None:
    s = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", s or "")).strip()
    return s or None


def strip_tags(s: str) -> str:
    return H.unescape(re.sub(r"<[^>]+>", "", s))


# ---------- 会期 ----------

def to_date(era: str | None, y: str, mo: str, d: str) -> dt.date:
    year = 1 if y == "元" else int(y)
    if era:
        year = ERA_BASE[era] + year
    return dt.date(year, int(mo), int(d))


def parse_range(text: str) -> tuple[dt.date, dt.date] | None:
    """「2026年7月25日（土曜日）から9月27日（日曜日）」形式の会期を読む。読めなければ None。"""
    t = re.sub(r"[\s　]", "", unicodedata.normalize("NFKC", text))
    t = re.sub(r"[（(][^）)]*[）)]", "", t)
    m = re.search(
        r"(?:(平成|令和|昭和)(\d+|元)年|(\d{4})年)?(\d{1,2})月(\d{1,2})日から"
        r"(?:(?:(平成|令和|昭和)(\d+|元)年|(\d{4})年))?(\d{1,2})月(\d{1,2})日",
        t,
    )
    if not m:
        return None
    e1, y1, ny1, mo1, d1, e2, y2, ny2, mo2, d2 = m.groups()
    if y1:
        s = to_date(e1, y1, mo1, d1)
    elif ny1:
        s = dt.date(int(ny1), int(mo1), int(d1))
    else:
        return None
    if y2:
        e = to_date(e2, y2, mo2, d2)
    elif ny2:
        e = dt.date(int(ny2), int(mo2), int(d2))
    else:
        e = dt.date(s.year, int(mo2), int(d2))
        if e < s:
            e = dt.date(e.year + 1, e.month, e.day)
    return s, e


# ---------- 展覧会ページ ----------

LIST_LINK = re.compile(r'href="((?:back|next)[^"#?]*\.html)(?:\?[^"#]*)?"')


def page_links(page_html: str, base: str) -> list[str]:
    """展示案内のページから、展覧会一覧ページへのリンクを読む（back_r08.html?ccv… のようなクエリ付きも可）。"""
    return [urljoin(base, h) for h in dict.fromkeys(LIST_LINK.findall(page_html))]


def all_list_pages() -> dict[str, str]:
    """展示案内から出発し、一覧ページ（back_*.html・next*.html）を辿って全部集める。
    「これまでの展示案内」（back_r08）からは平成年度の back_h*.html と令和の back_r*.html に行ける。
    戻り値は URL → HTML。取得は common_http 経由（間隔と robots.txt はそちらで守る）。"""
    index_html = fetch_text(INDEX_URL)
    queue = page_links(index_html, INDEX_URL)
    pages: dict[str, str] = {}
    while queue:
        url = queue.pop(0)
        if url in pages:
            continue
        html = fetch_text(url)
        pages[url] = html
        queue += [u for u in page_links(html, url) if u not in pages and u not in queue]
    return pages


def blocks(page_html: str):
    """コメントを外してから、展覧会ごとのブロック（type01ArticleStyle から次のブロックまで）に分ける。
    平成年度のページは class="type01ArticleStyle"（clear なし）、令和は "type01ArticleStyle clear" の両方がある。"""
    body = re.sub(r"(?s)<!--.*?-->", "", page_html)
    return [s for s in re.split(r'(?=<div class="type01ArticleStyle)', body)
            if s.startswith('<div class="type01ArticleStyle')]


def parse_block(seg: str, page_url: str) -> dict | None:
    h2 = re.search(r"<h2>(.*?)</h2>", seg, re.S)
    if not h2:
        return None
    h2_text = strip_tags(h2.group(1))
    if len(re.findall(r"\d{4}年|(?:令和|平成|昭和)\S{1,3}年", h2_text)) > 1:
        print(f"要確認（複数期間の展覧会は未対応）: {clean(h2_text)}")
        return None
    h3 = re.search(r'<h3 class="event01Find">(.*?)</h3>', seg, re.S)
    title = clean(" ".join(strip_tags(x) for x in re.split(r"<br\s*/?>", h3.group(1)))) if h3 else None
    dd = re.search(r"<dt>(?:(?!</dt>).)*会場</dt>\s*<dd>(.*?)</dd>", seg, re.S)
    room = clean(strip_tags(dd.group(1))) if dd else None
    pdf = re.search(r'<a href="([^"]+\.pdf)[^"]*"[^>]*>\s*(?:出品リスト|展示の資料リスト|資料リスト)', seg)
    return {
        "period_text": clean(h2_text),
        "title": title,
        "room": room,
        "pdf_url": urljoin(page_url, pdf.group(1)) if pdf else None,
        "page_url": page_url,
    }


def recorded_keys(out_dir: Path) -> set[tuple[str, str, str]]:
    keys = set()
    for f in out_dir.glob("*.json"):
        d = json.loads(f.read_text(encoding="utf-8"))
        keys.add((d.get("default_start_date"), d.get("default_end_date"), d.get("source_url")))
    return keys


# ---------- 出品リスト PDF ----------

def pdf_text(data: bytes) -> str:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(data)
        return subprocess.run(["pdftotext", "-layout", str(path), "-"], check=True,
                              capture_output=True, text=True).stdout


HOLDER_MAP = {
    "名古屋市蓬左文庫": "名古屋市蓬左文庫", "蓬左文庫": "名古屋市蓬左文庫",
    "徳川美術館": "徳川美術館",
    "徳川林政史研究所": "徳川林政史研究所", "林政史": "徳川林政史研究所",
    "個人": "個人蔵", "個人蔵": "個人蔵",
}
HOLDER_SUFFIX = ("館", "蔵", "文庫", "研究所", "寺", "神社", "美術館", "博物館")
ERA_START = re.compile(
    r"^(?:安土桃山|桃山|江戸|室町|鎌倉|南北朝|平安|奈良|飛鳥|縄文|弥生|古墳|戦国|明治|大正|昭和|平成|令和|"
    r"近世|中世|近代|古代|中国|朝鮮|李朝|高麗|南宋|北宋|宋|元|明|清|唐|漢|オランダ|阿蘭陀|ヨーロッパ|西洋|"
    r"文永|建治|弘安|正応|永仁|正安|嘉元|徳治|延慶|応長|正和|文保|元応|元亨|正中|嘉暦|元徳|元弘|建武|延元|"
    r"暦応|康永|貞和|観応|文和|延文|康安|貞治|応安|永和|康暦|永徳|至徳|嘉慶|康応|明徳|応永|正長|永享|嘉吉|文安|"
    r"宝徳|享徳|康正|長禄|寛正|文正|応仁|文明|長享|延徳|明応|文亀|永正|大永|享禄|天文|弘治|永禄|元亀|天正|文禄|"
    r"慶長|元和|寛永|正保|慶安|承応|明暦|万治|寛文|延宝|天和|貞享|元禄|宝永|正徳|享保|元文|寛保|延享|寛延|宝暦|"
    r"明和|安永|天明|寛政|享和|文化|文政|天保|弘化|嘉永|安政|万延|文久|元治|慶応|慶應|"
    r"インド|ペルシャ|琉球|日本|\d{1,2}世紀)(?=$|[\s\d<＜(（\-〜~時世年])"
)
ERA_TAIL = re.compile(r"^(?:\d{1,2}(?:[-〜~]\d{1,2})?(?:世紀)?|.*(?:\d+|元)年.*)$")
MODERN_CELL = re.compile(r"20世紀|昭和|大正|明治|平成|令和|近代|現代|(?<!\d)19[0-9]{2}年|(?<!\d)2[0-9]{3}年")


def holder_blank_default(text: str) -> str | None:
    """凡例から、所蔵者欄が空欄の作品の所蔵者を読む（「空欄は徳川美術館」「そのほか…徳川美術館所蔵」）。"""
    t = unicodedata.normalize("NFKC", text)
    m = re.search(r"空欄[^。\n]{0,20}?(徳川美術館|名古屋市蓬左文庫|徳川林政史研究所)", t)
    if m:
        return m.group(1)
    m = re.search(r"そのほか[はの]?(?:すべて|全て)?(\S+?)所蔵", t)
    return HOLDER_MAP.get(m.group(1), m.group(1)) if m else None


def holder_exceptions(text: str) -> dict[str, str]:
    """「No.53は名古屋市蓬左文庫所蔵」のような番号ごとの所蔵者を読む。"""
    t = unicodedata.normalize("NFKC", text)
    exc: dict[str, str] = {}
    for m in re.finditer(r"No\.\s*([\d、,\s和と]+?)は(\S+?)所蔵", t):
        for n in re.findall(r"\d+", m.group(1)):
            exc[n] = HOLDER_MAP.get(m.group(2), m.group(2))
    return exc


def era_is_modern(era: str) -> bool:
    if MODERN.search(era):
        return True
    years = [int(y) for y in re.findall(r"(?<!\d)(\d{4})(?!\d)", era)]
    return any(y >= 1868 for y in years)


VOL_TAIL = re.compile(
    r"((?:第?[一二三四五六七八九十百千〇\d]+[冊巻]\s*)*[一二三四五六七八九十百千〇\d]+[冊巻]の内"
    r"|第?[一二三四五六七八九十百千〇\d]+[冊巻]"
    r"|巻第?[一二三四五六七八九十百千〇\d]+"
    r"|[一二三四五六七八九十百千〇\d]+(?:点|旒|双|隻|面|枚|幅|通|組)"
    r"|[一二三四五六七八九十百千〇\d]+冊のうち[一二三四五六七八九十百千〇\d]+冊)$"
)


def split_volume(owner: str | None) -> tuple[str | None, str | None]:
    """作者・所用者欄の末尾にある巻数・点数（「七冊の内」「二点」など）を分ける。"""
    if not owner:
        return None, None
    m = VOL_TAIL.search(owner)
    if not m:
        return owner, None
    head = owner[:m.start()].strip()
    return (head or None), m.group(1)


def split_holder(cells: list[str]) -> list[str]:
    """最後の列の末尾に所蔵者名だけが空白で続いていれば（「天保15年<1844> 名古屋市蓬左文庫」）、分ける。"""
    if len(cells) < 2:
        return cells
    head, sep, tail = cells[-1].rpartition(" ")
    if sep and head and (tail in HOLDER_MAP or tail.endswith(HOLDER_SUFFIX)):
        return cells[:-1] + [head, tail]
    return cells


def parse_cells(rest: str):
    """番号の後ろを 2 文字以上の空白で列に分け、(作品名, 作者・伝来, 時代, 所蔵者欄) を返す。時代が無ければ None。"""
    cells = split_holder([c.strip() for c in re.split(r"\s{2,}", rest.strip()) if c.strip()])
    if len(cells) < 2:
        return None
    idx = next((i for i in range(1, len(cells)) if ERA_START.match(cells[i])), None)
    if idx is None:
        idx = next((i for i in range(1, len(cells)) if MODERN_CELL.search(cells[i])), None)
        if idx is None:
            return None
        return cells[0], " ".join(cells[1:idx]) or None, cells[idx], "MODERN", cells[idx + 1:]
    era = [cells[idx]]
    j = idx + 1
    if j < len(cells) and ERA_TAIL.match(cells[j]):
        era.append(cells[j])
        j += 1
    return cells[0], " ".join(cells[1:idx]) or None, " ".join(era), None, cells[j:]


def build_items(text: str, room: str | None, start: str, end: str) -> tuple[list[dict], dict]:
    """出品リストのテキストから明治以前の作品を取り出す。読めない・怪しい場合は Skip。"""
    text = unicodedata.normalize("NFKC", text)
    if not text.strip():
        raise Skip("PDF から文字を取り出せません（画像の PDF の可能性）")
    exc = holder_exceptions(text)
    blank = holder_blank_default(text)
    entries = []
    for line in text.splitlines():
        m = ROW.match(line.strip())
        if m:
            cells = [c.strip() for c in re.split(r"\s{2,}", m.group(2)) if c.strip()]
            entries.append({"no": int(m.group(1)), "raw": line.strip(), "parsed": parse_cells(m.group(2)),
                            "heading": len(cells) >= 2 and bool(re.fullmatch(r"-.+-", cells[-1]))})
    rows = []
    for i, e in enumerate(entries):
        if e["parsed"] is not None:
            rows.append(e)
            continue
        # 見出しは外す: 末尾が「-…-」の行、番号が次に来るはずの番号と違う行（「2 尾張徳川家の武芸」）、
        # 同じ番号の行が続く行（「1 天照大神 …」）
        expected = rows[-1]["no"] + 1 if rows else 1
        if e["heading"] or e["no"] != expected:
            continue
        if i + 1 < len(entries) and entries[i + 1]["no"] == e["no"] and entries[i + 1]["parsed"] is not None:
            continue
        raise Skip(f"時代が読めない行があります: {e['raw'][:60]}")
    if not rows:
        raise Skip("出品リストから作品行を読めません")
    nums = [r["no"] for r in rows]
    if nums != list(range(1, len(nums) + 1)):
        raise Skip(f"番号が 1 から連番になりません（{nums[:5]}…{nums[-3:]}、{len(nums)} 行）")
    items, modern = [], 0
    for r in rows:
        title, owner, era, flag, tail = r["parsed"]
        if flag == "MODERN" or era_is_modern(era):
            modern += 1
            continue
        if len(tail) > 1:
            raise Skip(f"列が想定外です（No.{r['no']}）: {r['raw'][:60]}")
        raw_holder = tail[0] if tail else None
        if raw_holder is None:
            holder = exc.get(str(r["no"]), blank)
            if holder is None:
                raise Skip(f"所蔵者が決められません（No.{r['no']}）")
        elif raw_holder in HOLDER_MAP:
            holder = HOLDER_MAP[raw_holder]
        elif raw_holder.endswith(HOLDER_SUFFIX):
            holder = raw_holder
        else:
            raise Skip(f"所蔵者欄が読めません（No.{r['no']}）: {raw_holder}")
        holder_out = None if holder == "個人蔵" else holder
        title_c = clean(title)
        artist, volume = split_volume(clean(owner))
        key_title = re.sub(r"\s+", "", title_c)
        items.append({
            "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
            "volume_index": None,
            "entity_key": f"ext:{holder_out or '所蔵者不明'}:{key_title}:{artist or '作者不詳'}:0",
            "designation": None, "title": title_c, "volume_or_part": volume, "artist": artist,
            "era": clean(era), "holder": holder_out, "gallery": room,
            "start_date": start, "end_date": end, "date_overridden_by_note": False,
            "scene_note": None, "raw_note": None, "list_number": str(r["no"]),
        })
    refs = [l.strip() for l in text.splitlines() if l.strip().startswith("参考")]
    info = {"rows": len(rows), "modern_excluded": modern, "refs": refs}
    return items, info


# ---------- 本体 ----------

def joint_with_tokugawa(start: str, end: str, items: list[dict]) -> bool:
    """徳川美術館との共催展（同じ会期で作品名の半分以上が一致）は徳川側に収録する。"""
    def key(t: str) -> str:
        return re.sub(r"[\W_]", "", unicodedata.normalize("NFKC", t))
    names: list[str] = []
    for f in (ROOT / "data" / "tokugawa" / "exhibitions").glob("*.json"):
        d = json.loads(f.read_text(encoding="utf-8"))
        if (d.get("default_start_date"), d.get("default_end_date")) == (start, end):
            names += [key(i["title"]) for i in d["items"]]
    hit = sum(1 for i in items if any(key(i["title"]) in n for n in names))
    return bool(items) and hit * 2 >= len(items)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--page", action="append", help="見るページ URL（省略時は展示案内から探す）")
    ap.add_argument("--out", default=str(OUT_DIR), help="出力先ディレクトリ")
    ap.add_argument("--no-skip", action="store_true", help="収録済みの判定をしない（検証用）")
    args = ap.parse_args()
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.page:
        pages = {u: fetch_text(u) for u in args.page}
    else:
        pages = all_list_pages()
    if not pages:
        raise RuntimeError("展示案内に展覧会一覧ページへのリンクがありません")
    done = set() if args.no_skip else recorded_keys(OUT_DIR)
    written = 0
    for page, page_html in pages.items():
        blist = [b for b in (parse_block(s, page) for s in blocks(page_html)) if b]
        print(f"{page}: {len(blist)} 展覧会")
        for b in blist:
            if not b["pdf_url"]:
                print(f"出品リストなし（未収録）: {b['title']} / {b['period_text']}")
                continue
            period = parse_range(b["period_text"])
            if not period:
                print(f"会期が読めません（未収録）: {b['title']} / {b['period_text']}")
                continue
            start, end = period[0].isoformat(), period[1].isoformat()
            if (start, end, page) in done:
                print(f"収録済み: {b['title']} ({start}〜{end})")
                continue
            try:
                info_items, info = build_items(
                    pdf_text(fetch_bytes(b["pdf_url"], referer=page)), b["room"], start, end)
            except Skip as e:
                print(f"要確認（未収録）: {b['title']} ({start}〜{end}): {e}")
                continue
            for ref in info["refs"]:
                print(f"参考品は未収録: {b['title']}: {ref}")
            if not info_items:
                print(f"明治以前の作品なし: {b['title']} ({start}〜{end})")
                continue
            if not args.no_skip and joint_with_tokugawa(start, end, info_items):
                print(f"徳川美術館との共催（徳川側に収録）: {b['title']} ({start}〜{end})")
                continue
            code = re.search(r"/(r\d+)/", b["pdf_url"])
            stem = f"{start.replace('-', '')}_{code.group(1) if code else 'hosa'}"
            out = out_dir / f"{stem}.json"
            n = 2
            while out.exists():
                out = out_dir / f"{stem}_{n}.json"
                n += 1
            record = {
                "schema_version": "1.0.0", "institution_code": "hosa", "venue": VENUE,
                "exhibition_title": b["title"], "is_special": "特別展" in (b["title"] or ""),
                "default_start_date": start, "default_end_date": end, "source_url": page,
                "list_source_url": b["pdf_url"], "archived_from_wayback": False,
                "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"),
                "items": info_items,
            }
            out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            written += 1
            print(f"wrote {out} ({len(info_items)} items; 読んだ行 {info['rows']}、"
                  f"明治以降 {info['modern_excluded']} 件除外)")
    print(f"追加 {written} 件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
