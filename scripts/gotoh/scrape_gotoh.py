#!/usr/bin/env python3
"""五島美術館の展覧会の出品目録 PDF から、明治以前の作品を data/gotoh/exhibitions/ に保存する。

使い方:
  python3 scripts/gotoh/scrape_gotoh.py
      公式サイトの「現在の展覧会」「次回の展覧会」ページを読み、出品目録 PDF がリンクされた
      展覧会で data/ に無いものを取り込む。
  python3 scripts/gotoh/scrape_gotoh.py --catalog-url URL --start YYYY-MM-DD --end YYYY-MM-DD \
          --title 展覧会名 --out-dir DIR
      1 件の目録だけを読み、DIR に書く（過去の手作業データとの照合用）。

読み方（PDF は縦書きで 90 度回転しているため、pdftotext -bbox の座標で行をまとめる）:
  - 1 行（同じ x 座標）の文字列を、時代（「○○時代」「○○世紀」「○○年（…）」）で作品ごとに切る。
  - 時代の直後に続く「○○蔵」「○○寄贈」「○○コレクション」は所蔵者として扱う。
  - ▲ 前期 / ▽ 後期 は、目録末尾の［展示予定期間］から日付を上書きする。
  - 明治以降の時代（明治・大正・昭和・平成・令和、または 1868 年以降の年）は除外する。
  - 時代が読めない作品、番号に欠けがある、作品が 1 つも読めない目録は書き出さず、警告を出す。
    （作品数のずれや読み違いを防ぐため。手作業データは書き換えない）

依存: 標準ライブラリと pdftotext（poppler-utils）。OCR や LLM は使わない。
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
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import common_http  # noqa: E402
from copies import is_copy  # noqa: E402

BASE = "https://www.gotoh-museum.or.jp"
PAGES = [f"{BASE}/event/open/", f"{BASE}/event/next/"]
DATA_DIR = ROOT / "data" / "gotoh" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
HOLDER_DEFAULT = "五島美術館"

# ---------- 公式サイト（展覧会ページ） ----------

SHOW_ALT = re.compile(
    r'alt="(?P<title>[^"]*?)\s*(?P<y1>\d{4})年(?P<m1>\d{1,2})月(?P<d1>\d{1,2})日［[^］]*］\s*[―－-]\s*'
    r'(?:(?P<y2>\d{4})年)?(?P<m2>\d{1,2})月(?P<d2>\d{1,2})日'
)
PDF_LINK = re.compile(r'<a\s[^>]*href="(?P<href>[^"]+\.pdf)"[^>]*>\s*出品目録', re.S)


def strip_comments(page: str) -> str:
    """HTML コメント（非表示の過去データ）を取り除く。"""
    return re.sub(r"(?s)<!--.*?-->", "", page)


def shows_on_page(page: str):
    """ページ内の展覧会（画像 alt の会期）と、直後に続く出品目録 PDF を対応付ける。"""
    body = strip_comments(page)
    events = []
    for m in SHOW_ALT.finditer(body):
        events.append((m.start(), "show", m))
    for m in PDF_LINK.finditer(body):
        events.append((m.start(), "pdf", m))
    events.sort(key=lambda e: e[0])
    shows: dict[tuple, dict] = {}
    current = None
    for _, kind, m in events:
        if kind == "show":
            y1, m1, d1 = int(m["y1"]), int(m["m1"]), int(m["d1"])
            y2 = int(m["y2"]) if m["y2"] else y1
            if (y2, int(m["m2"]), int(m["d2"])) < (y1, m1, d1):
                y2 = y1 + 1
            title = H.unescape(m["title"]).strip()
            key = (title, dt.date(y1, m1, d1).isoformat(), dt.date(y2, int(m["m2"]), int(m["d2"])).isoformat())
            shows.setdefault(key, {"title": title, "start": key[1], "end": key[2], "pdf": None})
            current = key
        elif current is not None and shows[current]["pdf"] is None:
            shows[current]["pdf"] = urljoin_site(m["href"])
    return list(shows.values())


def urljoin_site(href: str) -> str:
    href = H.unescape(href)
    if href.startswith("http"):
        return href
    return BASE + (href if href.startswith("/") else "/" + href)


def existing_dates() -> dict[tuple[str, str], Path]:
    out = {}
    for f in sorted(DATA_DIR.glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        out[(d["default_start_date"], d["default_end_date"])] = f
    return out


# ---------- 出品目録 PDF（pdftotext -bbox の単語座標から行を作る） ----------

WORD = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>')
DYN = ("縄文|弥生|古墳|飛鳥|奈良|平安|鎌倉|南北朝|安土桃山|桃山|江戸|室町|戦国|明治|大正|昭和|平成|令和|"
       "春秋|前漢|後漢|西晋|東晋|北宋|南宋|北魏|三国|六朝|五代|唐|宋|遼|金|元|明|清|高麗|朝鮮|新羅|百済|"
       "渤海|李朝|隋|秦|漢|晋")
KAN = "一二三四五六七八九十〇"
CENT = rf"[{KAN}]+(?:[〜～][{KAN}]+)?"
NEN = r"[^\s（）・■●★▲▽]{1,8}?年（[^）]*）"
ERA_RE = re.compile(
    rf"(?:(?:{DYN})(?:[〜～](?:{DYN}))?時代(?:・(?:{CENT}世紀|{NEN}))?"
    rf"|{CENT}世紀"
    rf"|(?:明治|大正|昭和|平成|令和)[{KAN}元]+年（[^）]*）)(?:頃|刊|製)?"
)
HOLDER_RE = re.compile(r"\s*[^\s（）■●★▲▽❖・]{1,24}?(?:寄贈|コレクション|寄託|美術館|博物館|文庫|図書館|大学附属[^\s]{0,12}|大学|神社|寺|財団|個人|館|蔵)蔵?")
NUM_MAP = {c: i + 1 for i, c in enumerate("❶❷❸❹❺❻❼❽❾❿⓫⓬⓭⓮⓯⓰⓱⓲⓳⓴")}
NUM_MAP.update({c: i + 1 for i, c in enumerate("⓵⓶⓷⓸⓹⓺⓻⓼⓽⓾")})
DESIG = {"国宝": "national-treasure", "重要文化財": "important-cultural-property", "重要美術品": "important-art-object"}
NOTE_RE = re.compile(r"前後期で(?:帖替|巻替|場面替|展示替)(?:予定)?")
DATE_TOKEN = re.compile(
    rf"(?:((?:[〇一二三四五六七八九]{{4}})|\d{{4}})年)?([{KAN}\d]+)月([{KAN}\d]+)日"
)
SKIP_ROW = ("出品番号", "時代・世紀", "休館日", "次回展示", "展示替のため", "★印は", "都合により",
            "館内整備", "出品目録", "主催", "協賛", "開館時間", "絵葉書")
PUNCT_ONLY = re.compile(r"^[\s｢｣「」『』（）()・、。,.\-―－〈〉▲▽★●※]*$")


class ParseError(RuntimeError):
    pass


def kanji_num(s: str) -> int:
    if s.isdigit():
        return int(s)
    d = {"〇": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    if s and all(c in d for c in s):
        return int("".join(str(d[c]) for c in s))
    if s == "元":
        return 1
    total, cur = 0, 0
    for c in s:
        if c == "十":
            total += (cur or 1) * 10
            cur = 0
        else:
            cur = d[c]
    return total + cur


def pdf_pages(pdf: bytes) -> list[list[tuple[float, float, float, float, str]]]:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "catalog.pdf")
        path.write_bytes(pdf)
        s = subprocess.run(["pdftotext", "-bbox", str(path), "-"], check=True,
                           capture_output=True, text=True).stdout
    return [[(float(a), float(b), float(c), float(e), re.sub(r"[\x00-\x1f]", "", H.unescape(t))) for a, b, c, e, t in WORD.findall(pg)]
            for pg in s.split("<page ")[1:]]


def page_rows(words):
    """同じ x 座標の単語を 1 行にする。行は上から下（x の大きい順）に並べる。"""
    words = sorted(words, key=lambda w: -w[0])
    rows: list[list] = []
    for w in words:
        if rows and abs(rows[-1][0][0] - w[0]) <= 3:
            rows[-1].append(w)
        else:
            rows.append([w])
    out = []
    for r in rows:
        r.sort(key=lambda w: w[1])
        text, prev = "", None
        for w in r:
            if prev is not None:
                text += " " if w[1] - prev[3] > 2.0 else ""
            text += w[4]
            prev = w
        out.append((r[0][0], text.strip()))
    return out


def parse_footer(text: str, base_year: int):
    """［展示予定期間］▲＝〈前期〉… ▽＝〈後期〉… から前期・後期の会期を読む。"""
    periods = {}
    for mark, label in (("▲", "〈前期〉"), ("▽", "〈後期〉")):
        i = text.find(label)
        if i < 0:
            continue
        seg = text[i + len(label):]
        j = seg.find("▽") if mark == "▲" else -1
        if j >= 0:
            seg = seg[:j]
        dates = list(DATE_TOKEN.finditer(seg))
        if len(dates) < 2:
            continue
        s, e = dates[0], dates[1]
        sy = int(s.group(1)) if s.group(1) and s.group(1).isdigit() else kanji_num(s.group(1)) if s.group(1) else base_year
        sd = dt.date(sy, kanji_num(s.group(2)), kanji_num(s.group(3)))
        ey = kanji_num(e.group(1)) if e.group(1) else sy
        if e.group(1) and e.group(1).isdigit():
            ey = int(e.group(1))
        ed = dt.date(ey, kanji_num(e.group(2)), kanji_num(e.group(3)))
        if ed < sd:
            ed = dt.date(ed.year + 1, ed.month, ed.day)
        periods[mark] = (sd.isoformat(), ed.isoformat())
    return periods


def era_is_post(era: str) -> bool:
    if re.search(r"明治|大正|昭和|平成|令和", era):
        return True
    m = re.search(rf"（([{KAN}\d]+)）", era)
    if m and len(m.group(1)) == 4:
        y = kanji_num(m.group(1))
        return y >= 1868
    return False


def clean_name(seg: str):
    """作品名の前後の印・指定・番号・注記を取り除く。戻り値: (番号, 指定, 名前, 注記, 前後期マーク)"""
    s = seg
    mark = None
    if "▲" in s:
        mark = "▲"
    elif "▽" in s:
        mark = "▽"
    number = None
    m = re.match(r"^[❶-❿⓫-⓴⓵-⓾]", s)
    if m:
        number = NUM_MAP[m.group(0)]
        s = s[1:]
    notes = []
    dm = re.search(r"展示予定期間＝((?:[〇一二三四五六七八九十\d]+年)?[〇一二三四五六七八九十\d]+月[〇一二三四五六七八九十\d]+日(?:［[^］]*］)?(?:[―－-])?)+", s)
    period_note = None
    if dm:
        period_note = dm.group(0)
        s = s.replace(dm.group(0), "")
    for nm in NOTE_RE.findall(s):
        notes.append(nm)
        s = s.replace(nm, "")
    s = re.sub(r"[▲▽★●※❖]", "", s)
    designation = "none"
    for word, code in DESIG.items():
        if s.lstrip().startswith(word):
            designation = code
            s = s.lstrip()[len(word):]
            break
    name = re.sub(r"\s+", " ", s.replace("｢", "「").replace("｣", "」")).strip(" 　・")
    return number, designation, name, notes, period_note, mark


def split_row(text: str):
    """1 行の文字列を (名前の部分, 時代, 所蔵者) の並びに切る。末尾は残りの文字列。"""
    out, pos = [], 0
    for m in ERA_RE.finditer(text):
        if m.start() < pos:
            continue
        seg, era = text[pos:m.start()], m.group(0)
        pos = m.end()
        holder = None
        hm = HOLDER_RE.match(text, pos)
        if hm:
            holder = hm.group(0).strip()
            pos = hm.end()
        out.append((seg, era, holder))
    return out, text[pos:]


def item_dates(period_note, start: dt.date, end: dt.date, mark, periods):
    s, e = start.isoformat(), end.isoformat()
    overridden, raw = False, None
    if period_note:
        dates = list(DATE_TOKEN.finditer(period_note))
        if len(dates) >= 2:
            a, b = dates[0], dates[1]
            sy = int(a.group(1)) if a.group(1) and a.group(1).isdigit() else (kanji_num(a.group(1)) if a.group(1) else start.year)
            sd = dt.date(sy, kanji_num(a.group(2)), kanji_num(a.group(3)))
            ey = (int(b.group(1)) if b.group(1) and b.group(1).isdigit() else kanji_num(b.group(1))) if b.group(1) else sy
            ed = dt.date(ey, kanji_num(b.group(2)), kanji_num(b.group(3)))
            if ed < sd:
                ed = dt.date(ed.year + 1, ed.month, ed.day)
            s, e = sd.isoformat(), ed.isoformat()
            overridden, raw = True, period_note
    if mark and mark in periods:
        s, e = periods[mark]
        overridden = True
        raw = f"{mark}（{'前期' if mark == '▲' else '後期'}）"
    return s, e, overridden, raw


def parse_catalog(pdf: bytes, start: str, end: str, title: str, source_url: str, warnings: list[str]):
    """戻り値: (レコード or None, 統計)。None のときは warnings に理由を入れる。"""
    s_date, e_date = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    titles = {t for t in (title, title.split("］")[-1]) if t and len(t) >= 3}
    periods: dict = {}
    items: list[dict] = []
    stats = {"entries": 0, "kept": 0, "post": 0, "noera_note": 0, "unreadable": 0}
    gallery = None
    header_x = None
    last_header_x = None
    unreadable_rows: list[str] = []
    pages = pdf_pages(pdf)
    # 前期・後期の会期は目録の末尾（別ページのこともある）。先に全ページから読む。
    for words in pages:
        for _, text in page_rows(words):
            if "〈前期〉" in text or "〈後期〉" in text:
                periods.update(parse_footer(text, s_date.year))
    for pi, words in enumerate(pages):
        rows = page_rows(words)
        hx = [x for x, t in rows if "出品番号" in t]
        if hx:
            header_x = min(hx)
            last_header_x = header_x
        limit = header_x if header_x is not None else last_header_x
        for x, text in rows:
            if "〈前期〉" in text or "〈後期〉" in text:
                periods.update(parse_footer(text, s_date.year))
                continue
            if limit is not None and x >= limit - 3:
                continue
            if any(k in text for k in SKIP_ROW):
                continue
            for t in sorted(titles, key=len, reverse=True):
                text = text.replace(t, "")
            text = text.strip()
            if not text:
                continue
            # ■ の後ろは展示室名（と見出し）。行を ■ で区切り、順に処理する。
            pieces = text.split("■")
            for k, piece in enumerate(pieces):
                if k > 0:
                    gm = re.match(r"(?:展示室|前室)[\d０-９―・\s]*(?:前室)?\s*\d*", piece)
                    if gm:
                        gallery = re.sub(r"[―・\s]", "", gm.group(0))
                        piece = piece[gm.end():]
                if not piece.strip():
                    continue
                segs, trailing = split_row(piece)
                for seg, era, holder in segs:
                    stats["entries"] += 1
                    number, designation, name, notes, period_note, mark = clean_name(seg)
                    if era_is_post(era) and not is_copy(name):
                        stats["post"] += 1
                        continue
                    if not name:
                        unreadable_rows.append(f"p{pi + 1} 作品名なし: {text}")
                        stats["unreadable"] += 1
                        continue
                    if PUNCT_ONLY.match(name) or "◆" in name:
                        continue
                    sd, ed, overridden, raw = item_dates(period_note, s_date, e_date, mark, periods)
                    raw_note_parts = ([raw] if raw else []) + notes
                    if period_note and not raw:
                        raw_note_parts.append(period_note)
                    holder_name = HOLDER_DEFAULT
                    if holder and not re.search(r"コレクション|寄託", holder):
                        holder_name = holder.rstrip("蔵")
                    elif holder:
                        raw_note_parts.append(holder)
                    items.append({
                        "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
                        "volume_index": None, "list_number": number,
                        "entity_key": f"ext:{holder_name}:{name}:作者不詳:0",
                        "designation": designation, "title": name, "volume_or_part": None, "artist": None,
                        "era": era, "holder": holder_name, "gallery": gallery,
                        "start_date": sd, "end_date": ed, "date_overridden_by_note": overridden,
                        "scene_note": None, "raw_note": "・".join(raw_note_parts) or None,
                    })
                    stats["kept"] += 1
                tail = trailing.strip()
                if not tail:
                    continue
                if k > 0 and not segs:
                    continue  # ■ の後ろの見出し（作品なし）
                if "展示予定期間" in tail or NOTE_RE.search(tail) or re.search(r"コレクション|寄贈|蔵$", tail):
                    stats["noera_note"] += 1
                    continue
                if PUNCT_ONLY.match(tail):
                    extra = re.sub(r"[▲▽★●※・\s]", "", tail).replace("｢", "「").replace("｣", "」")
                    if items and extra and set(extra) - set("「」"):
                        items[-1]["title"] = (items[-1]["title"] + extra).strip()
                        items[-1]["entity_key"] = f"ext:{items[-1]['holder']}:{items[-1]['title']}:作者不詳:0"
                    continue
                if "◆" in tail or re.fullmatch(r"[\s❖▲▽★●※]*[\u3000-\u9fff]*\s*", tail) and len(tail) <= 3:
                    continue
                if "◆" in tail or (re.search(r"章|序", tail) and len(tail) < 40):
                    continue
                unreadable_rows.append(f"p{pi + 1} 時代なし: {text}")
                stats["unreadable"] += 1
    # 番号の欠け（展示室ごとに 1 から連番か）
    by_gallery: dict = {}
    for it in items:
        if it["list_number"] is not None:
            by_gallery.setdefault(it["gallery"], []).append(it["list_number"])
    for g, nums in by_gallery.items():
        if sorted(nums) != list(range(1, len(nums) + 1)):
            warnings.append(f"番号の欠け（{g}）: {sorted(nums)[:30]}")
    if stats["unreadable"]:
        warnings.extend(unreadable_rows[:40])
        warnings.append(f"読めない行 {stats['unreadable']} 件")
    if not items:
        warnings.append("明治以前の作品が 1 件も読めませんでした")
    if not periods and any(i["date_overridden_by_note"] for i in items):
        warnings.append("前期・後期の会期が読めませんでした")
    if stats["unreadable"] or any(w.startswith("番号") for w in warnings) or not items:
        return None, stats
    for it in items:
        if it["list_number"] is None:
            del it["list_number"]
    record = {
        "schema_version": "1.0.0", "institution_code": "gotoh", "venue": "五島美術館",
        "exhibition_title": title, "is_special": True,
        "default_start_date": start, "default_end_date": end, "source_url": source_url,
        "archived_from_wayback": False,
        "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"), "items": items,
    }
    return record, stats


# ---------- 取り込み ----------

def fetch_pdf(url: str) -> bytes:
    res = common_http.get(url, referer=BASE + "/")
    res.raise_for_status()
    if not res.content.startswith(b"%PDF"):
        raise ParseError(f"PDF ではありません: {url}")
    return res.content


def write_record(record: dict, out_dir: Path) -> Path:
    name = f"{record['default_start_date'].replace('-', '')}_{record['default_end_date'].replace('-', '')}_mokuroku.json"
    out = out_dir / name
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out


def process(show: dict, out_dir: Path, existing: dict, today: dt.date) -> None:
    key = (show["start"], show["end"])
    label = f"{show['title']} {show['start']}〜{show['end']}"
    if key in existing:
        print(f"収録済み（変更しない）: {label} -> {existing[key].name}")
        return
    if not show["pdf"]:
        print(f"出品目録なし（未収録）: {label}")
        return
    warnings: list[str] = []
    record, stats = parse_catalog(fetch_pdf(show["pdf"]), show["start"], show["end"], show["title"],
                                  show["pdf"], warnings)
    print(f"{label}: 作品 {stats['kept']} 件（時代 {stats['entries']} 件中、明治以降 {stats['post']} 件、"
          f"時代なし・前後期の注記のみ {stats['noera_note']} 件、読めない {stats['unreadable']} 件）")
    for w in warnings:
        print(f"  warn: {w}", file=sys.stderr)
    if record is None:
        print(f"  書き出さず（読み取りが不確か）: {label}", file=sys.stderr)
        return
    out = write_record(record, out_dir)
    print(f"wrote {out}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--catalog-url")
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--title")
    ap.add_argument("--out-dir", default=str(DATA_DIR))
    args = ap.parse_args(argv)
    out_dir = Path(args.out_dir)
    today = dt.datetime.now(JST).date()
    if args.catalog_url:
        show = {"title": args.title, "start": args.start, "end": args.end, "pdf": args.catalog_url}
        process(show, out_dir, existing_dates() if out_dir == DATA_DIR else {}, today)
        return 0
    existing = existing_dates()
    seen = set()
    for url in PAGES:
        res = common_http.get(url)
        res.raise_for_status()  # 403 などは例外にして止める（ページを誤って読まない）
        shows = shows_on_page(res.text)
        for show in shows:
            k = (show["start"], show["end"])
            if k in seen:
                continue
            seen.add(k)
            process(show, out_dir, existing, today)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
