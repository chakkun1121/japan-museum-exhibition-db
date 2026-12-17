"""奈良国立博物館 名品展（常設展）の展示品一覧PDFを取得し、data/narahaku/exhibitions/ に保存する。

流れ:
  1. 名品展一覧（/exhibition_cat/usual/）から各展覧会ページ（/exhibition/usual/{slug}/）を見つける。
  2. 展覧会ページから「展示品一覧」PDFへのリンク・展示名・会期・会場を取る。
  3. PDF を一時ディレクトリに落として `pdftotext -bbox`（poppler-utils）で単語と座標にし、列を読み分ける。
  4. 館蔵品（所蔵者「当館」）は ColBase 由来の data/narahaku/metadata.json と
     作品名・世紀・指定で照合し、一意に決まった時だけ narahaku:{ColBase番号} を付ける。
     寄託品・個人蔵・照合できない館蔵品は ext: キー（AGENT.md 4.2）。

差分取得（AGENT.md 3.2 相当）:
  data/narahaku/usual_pdf_index.json に PDF URL → 出力ファイル・会期末 を記録する。
  会期末が実行日より前の PDF はダウンロードしない。会期中・会期前のものは毎回取り直し、
  内容（scraped_at 以外）が変わった時だけ上書きする。

PDF・HTML はリポジトリに保存しない（AGENT.md 2.2）。解説文は取らない（AGENT.md 2.1）。

使い方:
  python3 scripts/narahaku/scrape_narahaku_usual.py [--today YYYY-MM-DD] [--force]
"""

from __future__ import annotations

import argparse
import datetime as dt
import html as htmllib
import json
import re
import subprocess
import sys
import tempfile
import unicodedata
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "holdings"))
import common_http  # noqa: E402
from common import volume_number  # noqa: E402
OUT_DIR = ROOT / "data" / "narahaku" / "exhibitions"
INDEX_PATH = ROOT / "data" / "narahaku" / "usual_pdf_index.json"
METADATA_PATH = ROOT / "data" / "narahaku" / "metadata.json"

SITE = "https://www.narahaku.go.jp"
USUAL_INDEX = f"{SITE}/exhibition_cat/usual/"
# UA・Accept は scripts/common_http.py（通常の Chrome 相当）。奈良博は Bot 風の UA だと 403 になる。
JST = dt.timezone(dt.timedelta(hours=9))

SYMBOLS = "◉◎■□△▲◇◆●○"  # 指定の記号（凡例: ◉国宝 ◎重要文化財 ■都道府県 □府 △市町村）
SYMBOL_DESIG = {"◉": "national-treasure", "◎": "important-cultural-property"}
KANJI = {"〇": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
DESIG = {"国宝": "national-treasure", "重文": "important-cultural-property",
         "重要文化財": "important-cultural-property"}
DESIG_COLBASE = {"national-treasure": "国宝", "important-cultural-property": "重要文化財", "none": None}
DEPTS = {"彫刻", "絵画", "書跡", "工芸", "考古", "歴史資料", "染織", "金工", "漆工", "陶磁"}
PREFS = set("北海道 青森 岩手 宮城 秋田 山形 福島 茨城 栃木 群馬 埼玉 千葉 東京 神奈川 新潟 富山 石川 福井 "
            "山梨 長野 岐阜 静岡 愛知 三重 滋賀 京都 大阪 兵庫 奈良 和歌山 鳥取 島根 岡山 広島 山口 徳島 "
            "香川 愛媛 高知 福岡 佐賀 長崎 熊本 大分 宮崎 鹿児島 沖縄".split())
NUM = r"[0-9一二三四五六七八九十百]+"
COUNT_RE = re.compile(rf"^(?:{NUM}\S{{1,2}}(?:のうち{NUM}\S{{1,2}})?|一括|一式|一具|一組|{NUM}件)$")
ERA_HINT = re.compile(r"時代|世紀|現代|紀元|\([0-9〇一二三四五六七八九]{3,4}\)")
WEEKDAYS = "月火水木金土日"

# ---------------------------------------------------------------------------
# 取得
# ---------------------------------------------------------------------------

def fetch(url: str) -> bytes:
    res = common_http.get(url)
    if res.status_code == 403:
        raise RuntimeError(f"403 で拒否されました: {url}")
    res.raise_for_status()
    return res.content


def fetch_text(url: str) -> str:
    body = fetch(url).decode("utf-8", errors="replace")
    if "推奨ブラウザ" in body and "exhibition" not in body:
        raise RuntimeError(f"UA で弾かれました: {url}")
    return body


def nfkc(s: str | None) -> str:
    return unicodedata.normalize("NFKC", s or "").strip()


def html_to_lines(page: str) -> list[str]:
    t = re.sub(r"<script.*?</script>|<style.*?</style>|<!--.*?-->", "", page, flags=re.S)
    t = re.sub(r"<[^>]+>", "\n", t)
    return [nfkc(htmllib.unescape(line)) for line in t.split("\n") if line.strip()]


# ---------------------------------------------------------------------------
# 日付
# ---------------------------------------------------------------------------

DATE_RE = re.compile(
    r"(?:(?:令和\s*(\d+|元)\s*年)\s*(?:\(\s*(\d{4})\s*\))?\s*年?|(\d{4})\s*年)?\s*"
    r"(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*(?:\(\s*([月火水木金土日])\S*?\s*\))?")
RANGE_SEP = re.compile(r"^\s*[~〜～ー－-]\s*")


def _year(m: re.Match) -> int | None:
    if m.group(3):
        return int(m.group(3))
    if m.group(2):
        return int(m.group(2))
    if m.group(1):
        return 2018 + (1 if m.group(1) == "元" else int(m.group(1)))
    return None


def find_ranges(text: str, default_year: int | None = None) -> list[dict]:
    """文字列中の「日付～日付」を拾う。終わり側の年が無ければ開始年から補う（年跨ぎは +1）。

    返り値: [{"start": date, "end": date|None, "weekday_ok": bool}]
    """
    text = nfkc(text)
    dates = list(DATE_RE.finditer(text))
    out = []
    i = 0
    while i < len(dates):
        a = dates[i]
        ya = _year(a) or default_year
        if ya is None:
            i += 1
            continue
        start = dt.date(ya, int(a.group(4)), int(a.group(5)))
        if not RANGE_SEP.match(text[a.end():]):
            i += 1
            continue
        end, ok = None, a.group(6) in (None, WEEKDAYS[start.weekday()])
        between = text[a.end():dates[i + 1].start()] if i + 1 < len(dates) else None
        if between is not None and RANGE_SEP.sub("", between).strip() == "":
            b = dates[i + 1]
            yb = _year(b) or ya
            end = dt.date(yb, int(b.group(4)), int(b.group(5)))
            if end < start:
                end = dt.date(yb + 1, end.month, end.day)
            ok = ok and b.group(6) in (None, WEEKDAYS[end.weekday()])
            i += 1
        out.append({"start": start, "end": end, "weekday_ok": ok})
        i += 1
    return out


# ---------------------------------------------------------------------------
# 展覧会ページ
# ---------------------------------------------------------------------------

def discover_pages(index_html: str) -> list[str]:
    urls = []
    for m in re.finditer(r'href="(https://www\.narahaku\.go\.jp/exhibition/usual/[^"/]+/)"', index_html):
        if m.group(1) not in urls:
            urls.append(m.group(1))
    return urls


def parse_page(url: str, page: str) -> dict:
    m = re.search(r'<h1 class="exhibition-txt">(.*?)</h1>', page, flags=re.S)
    title = nfkc(htmllib.unescape(re.sub(r"<[^>]+>", "", m.group(1)))) if m else None
    if not title:
        m = re.search(r"<title>([^<]*?)\s*-\s*奈良国立博物館", page)
        title = nfkc(m.group(1)) if m else url
    lines = html_to_lines(page)
    venue = None
    for i, line in enumerate(lines):
        if re.sub(r"\s", "", line) == "会場" and i + 1 < len(lines):
            venue = re.sub(r"^奈良国立博物館\s*", "", lines[i + 1]).strip() or None
            if venue and not venue.startswith("-->"):
                break
            venue = None
    ranges = []
    for line in lines:
        ranges += find_ranges(line)
    pdfs = []
    for m in re.finditer(r'<a [^>]*href="([^"]+\.pdf)"[^>]*>(.*?)</a>', page, flags=re.S):
        href, label = m.group(1), nfkc(re.sub(r"<[^>]+>", "", m.group(2)))
        if ("一覧" in label or "list" in href.lower()) and href not in pdfs:
            pdfs.append(href)
    return {"url": url, "slug": url.rstrip("/").rsplit("/", 1)[-1], "title": title,
            "venue": venue, "ranges": ranges, "pdfs": pdfs}


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------

def pdf_rows(pdf_bytes: bytes) -> list[list[tuple[float, str]]]:
    with tempfile.TemporaryDirectory() as d:
        src, dst = Path(d) / "list.pdf", Path(d) / "list.html"
        src.write_bytes(pdf_bytes)
        subprocess.run(["pdftotext", "-bbox", str(src), str(dst)], check=True)
        doc = dst.read_text(encoding="utf-8")
    rows: list[list[tuple[float, str]]] = []
    for pg in re.split(r"<page\b", doc)[1:]:
        by_y: dict[int, list[tuple[float, str]]] = {}
        for x, y, w in re.findall(r'<word xMin="([\d.]+)" yMin="([\d.]+)"[^>]*>(.*?)</word>', pg):
            # 同じ行で y が 1px ほどずれることがあるので 3px 単位でまとめる
            key = round(float(y) / 3)
            by_y.setdefault(key, []).append((float(x), nfkc(htmllib.unescape(w))))
        rows += [sorted(by_y[k]) for k in sorted(by_y)]
    return rows


def _mode(xs: list[float]) -> float | None:
    if not xs:
        return None
    c = Counter(round(x / 4) for x in xs).most_common(1)[0][0]
    return min(x for x in xs if round(x / 4) == c)


NOTE_RE = re.compile(r"巻替え")
VOL_TOKEN_RE = re.compile(r"[上中下]巻")  # 所蔵者欄の右側に入る上下巻の表記（巻が分かれる作品）


def split_symbols(text: str) -> tuple[str, str]:
    """先頭の指定記号（△□■◎◉…）を切り離す。"""
    m = re.match(rf"^([{SYMBOLS}]+)\s*(.*)$", text)
    return (m[1], m[2]) if m else ("", text)


def parse_pdf(rows: list[list[tuple[float, str]]], page: dict) -> dict:
    """PDF の行を作品レコード候補にする。列は座標の最頻値から推定する。"""
    era_x = _mode([x for r in rows for x, w in r if re.search(r"時代|世紀", w) and w != "時代"])
    holder_x = _mode([r[-1][0] for r in rows if len(r) >= 4])
    if era_x is None or holder_x is None:
        raise ValueError("PDF の列を推定できませんでした")
    venue_word = None
    feature = None
    period = None
    out = []
    default_year = page["ranges"][0]["start"].year if page["ranges"] else None
    heading = None  # 直前の作品行（「-1 …」のような子行の親の題名）
    for r in rows:
        text = " ".join(w for _, w in r)
        rs = find_ranges(text, default_year)
        if rs:
            period = rs[0]
            continue
        if m := re.search(r"特集展示\s*「([^」]+)」", text):
            feature = m.group(1)
        if any(w.startswith("※") for _, w in r) or "会期" in text:
            continue
        left = [(x, w) for x, w in r if x < era_x - 3 and w != "|"]
        right = [(x, w) for x, w in r if x >= era_x - 3]
        if not left and len(right) == 1 and right[0][1].endswith(("館", "階")):
            venue_word = right[0][1]
            continue
        if any(w in ("作品名称", "所蔵者", "№", "指定") for _, w in r):
            continue
        if left and not right:  # 親見出し（子行の題名の前置きに使う）
            heading_tokens = [w for _, w in left if not re.fullmatch(r"\d{1,3}|[%s]+" % SYMBOLS, w)]
            if heading_tokens and not re.fullmatch(r"-\d+", heading_tokens[0]):
                heading = " ".join(heading_tokens)
            continue
        if not left or not right:
            continue
        if not any(ERA_HINT.search(w) for _, w in right):
            continue

        # 左側: [目録番号] [指定記号・国宝重文] [部門] 題名… [員数] [品質・形状…]
        no = None
        if len(left) >= 2 and re.fullmatch(r"\d{1,3}", left[0][1]):
            no = left.pop(0)[1]
        marks = ""
        while left and re.fullmatch(rf"[{SYMBOLS}]+", left[0][1]):
            marks += left.pop(0)[1]
        desig = "none"
        if left and left[0][1] in DESIG:
            desig = DESIG[left.pop(0)[1]]
        if left and left[0][1] in DEPTS:
            left.pop(0)
        count = None
        for i in range(1, len(left)):
            if COUNT_RE.match(left[i][1]):
                count = left[i][1]
                left = left[:i]
                break
        is_sub = bool(left) and re.fullmatch(r"-\d+", left[0][1]) is not None
        if is_sub and heading and len(left) >= 2:
            # 子行（「-1 三彩垂木先瓦」）は直前の親題名の「のうち」として扱う
            left = [(left[0][0], f"{heading}のうち {split_symbols(left[1][1])[1]}")] + left[2:]
        elif not is_sub and left:
            heading = " ".join(w for _, w in left if not re.fullmatch(rf"[{SYMBOLS}]+", w)) or heading
        if left:
            sym, first = split_symbols(left[0][1])
            marks += sym
            left[0] = (left[0][0], first)
            left = [(x, w) for x, w in left if w]
        if not left:
            continue

        # 右側: 巻替え表記・上下巻は所蔵者欄から外す
        vols: list[str] = []
        notes: list[str] = []
        kept = []
        for x, w in right:
            if NOTE_RE.search(w) or w in ("あり）", "あり)"):
                notes.append("巻替えあり")
            elif VOL_TOKEN_RE.fullmatch(w):
                vols.append(w)
            else:
                kept.append((x, w))
        notes = list(dict.fromkeys(notes))
        right = kept
        if not right:
            continue

        # 展示期間欄（「6面」「8/22」など）は所蔵者に入れない
        right = [(x, w) for x, w in right if not COUNT_RE.match(w) and not re.fullmatch(r"[0-9/～〜~-]+", w)]
        # 年代欄（時代・年号）と、所蔵者欄（都道府県＋所蔵者。都道府県が無い行もある）に分ける
        body = [(x, w) for x, w in right if x >= era_x + 60]
        pref_tokens = [(x, w) for x, w in body if w in PREFS and x < holder_x - 3]
        holder_tokens = [(x, w) for x, w in body if (x, w) not in pref_tokens]
        era_tokens = [w for x, w in right if x < era_x + 60]
        out.append({
            "title_x": left[0][0], "title_tokens": [w for _, w in left], "desig": desig, "dept": None,
            "count": count, "era": " ".join(era_tokens) or None,
            "pref": pref_tokens[0][1] if pref_tokens else None,
            "holder": " ".join(w for _, w in holder_tokens) or None,
            "period": period, "feature": feature,
            "no": no, "marks": marks, "vols": vols, "notes": notes,
        })
    # 展示期間が作品の列ごとに分かれる出品目録（「8/22」「～ 9/3」などの断片）は行単位では会期を決めきれない
    fragments = sum(1 for r in rows for _, w in r if re.fullmatch(r"\d{1,2}/\d{1,2}", w))
    return {"rows": out, "venue_word": venue_word, "feature": feature, "period_fragments": fragments}


# ---------------------------------------------------------------------------
# ColBase 照合
# ---------------------------------------------------------------------------

def kanji_num(s: str) -> int:
    if s.isdigit():
        return int(s)
    if "百" in s:
        a, _, b = s.partition("百")
        return (KANJI[a] if a else 1) * 100 + (kanji_num(b) if b else 0)
    if "十" in s:
        a, _, b = s.partition("十")
        return (KANJI[a] if a else 1) * 10 + (KANJI[b] if b else 0)
    return int("".join(str(KANJI[c]) for c in s))


def era_century(era: str | None) -> str | None:
    """era から ColBase の jidai_seiki 形式（NFKC 後の '9世紀' / '13~14世紀'）を作る。"""
    era = nfkc(era)
    k = "〇一二三四五六七八九十0-9"
    m = re.search(rf"([{k}]+)(?:~([{k}]+))?世紀", era)
    if m:
        a = kanji_num(m.group(1))
        return f"{a}~{kanji_num(m.group(2))}世紀" if m.group(2) else f"{a}世紀"
    m = re.search(r"\(([〇一二三四五六七八九0-9]{3,4})\)", era)  # 和暦（西暦）
    if m:
        y = int("".join(str(KANJI.get(c, c)) for c in m.group(1)))
        return f"{(y - 1) // 100 + 1}世紀"
    return None


class ColBase:
    def __init__(self, path: Path):
        items = json.loads(path.read_text(encoding="utf-8"))["items"]
        self.items = [(k, v["facts"]) for k, v in items.items()
                      if v["facts"].get("shozousha") == "奈良国立博物館"]

    def resolve(self, title: str, era: str | None, designation: str) -> list[str]:
        cen, want = era_century(era), DESIG_COLBASE[designation]
        t = re.sub(r"\s+", "", nfkc(title))
        cands = []
        for key, f in self.items:
            ct = re.sub(r"\s+", "", nfkc(f["title"]))
            if not (ct == t or ct.startswith(t) or t.startswith(ct)):
                continue
            if cen and f.get("jidai_seiki") and nfkc(f["jidai_seiki"]) != cen:
                continue
            have = f.get("bunkazai") or None
            if have == want:
                cands.append((0, key))
            elif have is None and want:  # 新指定品は ColBase に未反映のことがある
                cands.append((1, key))
        best = min((r for r, _ in cands), default=None)
        return [k for r, k in cands if r == best]


# ---------------------------------------------------------------------------
# レコード化
# ---------------------------------------------------------------------------

def page_range_for(page: dict, start: dt.date) -> dict | None:
    for r in page["ranges"]:
        if r["start"] == start and r["end"]:
            return r
    return None


def build_items(parsed: dict, page: dict, gallery: str | None, colbase: ColBase,
                warnings: list[str]) -> list[dict]:
    rows = parsed["rows"]
    title_x0 = _mode([r["title_x"] for r in rows]) or 0
    items, parent = [], None
    if parsed.get("period_fragments"):
        warnings.append("展示期間が列ごとに分かれている可能性があります（M/D の断片あり）。"
                        "作品ごとの会期は手で確認してください")
    for r in rows:
        period = r["period"] or (page["ranges"][0] if page["ranges"] else None)
        if not period:
            warnings.append(f"会期不明のため除外: {' '.join(r['title_tokens'])}")
            continue
        if not period["weekday_ok"] or period["end"] is None:
            fixed = page_range_for(page, period["start"])
            if fixed:
                if not period["weekday_ok"]:
                    warnings.append(f"PDFの会期 {period['start']}～{period['end']} は曜日が合わないため"
                                    f"展覧会ページの {fixed['start']}～{fixed['end']} を採用")
                period = fixed
        if period["end"] is None:
            warnings.append(f"会期末不明のため除外: {' '.join(r['title_tokens'])}")
            continue
        tokens = list(r["title_tokens"])
        artist = tokens.pop() if len(tokens) >= 2 and re.search(r"(作|筆)$", tokens[-1]) else None
        if artist in ("筆", "作") and tokens:  # 「明誉古 筆」のように姓と「筆」が分かれた場合
            artist = f"{tokens.pop()}{artist}"
        title = " ".join(tokens)
        desig = r["desig"]
        if desig == "none":  # 文化財の指定記号（◉国宝 ◎重要文化財）
            if "◉" in r["marks"]:
                desig = SYMBOL_DESIG["◉"]
            elif "◎" in r["marks"]:
                desig = SYMBOL_DESIG["◎"]
        if r["count"] is None and r["title_x"] <= title_x0 + 3:  # 一括指定の親行（子行が字下げで続く）
            parent = (title, desig)
            continue
        if parent and r["title_x"] > title_x0 + 3:
            title, desig = f"{parent[0]}のうち {title}", parent[1]
        else:
            parent = None
        holder = r["holder"]
        if holder == "当館":
            holder = "奈良国立博物館"
        elif holder and r["pref"]:
            holder = f"{r['pref']}・{holder}"
        raw_parts = []
        if r["no"]:
            raw_parts.append(f"目録No.{r['no']}")
        if r["marks"]:
            raw_parts.append(f"指定記号 {r['marks']}")
        raw_parts += r["notes"]
        raw_note = " ".join(raw_parts) or None
        # 上下巻が1行に並ぶ作品は巻ごとにレコードを分ける（AGENT.md 4.1 ケースC）
        for vol in (r["vols"] or [None]):
            number = volume_number(vol, r["count"]) if vol else None
            rec = {
                "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
                "volume_index": None, "entity_key": "", "designation": desig, "title": title,
                "volume_or_part": vol or r["count"], "artist": artist, "era": r["era"], "holder": holder,
                "gallery": gallery, "start_date": period["start"].isoformat(),
                "end_date": period["end"].isoformat(), "raw_note": raw_note,
            }
            cands = colbase.resolve(title, r["era"], desig) if holder == "奈良国立博物館" else []
            if len(cands) > 1 and number:
                cands = [c for c in cands if c.endswith(f"-{number}")]
            if len(cands) == 1:
                cid = cands[0].split(":", 1)[1]
                base, _, vol_no = cid.partition("-")
                rec.update(base_catalog_id=base, normalized_catalog_id=cid,
                           volume_index=None if vol_no in ("", "0") else int(vol_no), entity_key=cands[0])
            else:
                rec["entity_key"] = f"ext:{holder or '所蔵者不明'}:{title}:{artist or '作者不詳'}:{number or 0}"
                if len(cands) > 1:
                    warnings.append(f"ColBase 候補が複数のため ext: のまま: {title} {r['era']} -> {cands}")
            items.append(rec)
    return items


def choose_gallery(page: dict, venue_word: str | None) -> str | None:
    pv = page["venue"]
    if venue_word and (not pv or venue_word.startswith(pv)):
        return venue_word
    return pv or venue_word


def write_if_changed(path: Path, doc: dict) -> bool:
    if path.exists():
        old = json.loads(path.read_text(encoding="utf-8"))
        if {k: v for k, v in old.items() if k != "scraped_at"} == \
                {k: v for k, v in doc.items() if k != "scraped_at"}:
            return False
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--today", type=dt.date.fromisoformat, default=dt.datetime.now(JST).date())
    ap.add_argument("--force", action="store_true", help="会期終了済みの PDF も取り直す")
    ap.add_argument("--dry-run", action="store_true", help="ファイルを書かず、結果だけ表示する")
    args = ap.parse_args(argv)

    if not args.dry_run:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
    index = json.loads(INDEX_PATH.read_text(encoding="utf-8")) if INDEX_PATH.exists() else {}
    colbase = ColBase(METADATA_PATH)

    pages = discover_pages(fetch_text(USUAL_INDEX))
    print(f"名品展ページ: {len(pages)} 件")
    for url in pages:
        page = parse_page(url, fetch_text(url))
        print(f"- {page['title']} ({page['slug']}): 一覧PDF {len(page['pdfs'])} 件")
        for pdf_url in page["pdfs"]:
            known = index.get(pdf_url)
            if known and not args.force and known["end_date"] < args.today.isoformat() \
                    and (OUT_DIR / known["file"]).exists():
                print(f"  skip（会期終了）: {pdf_url}")
                continue
            warnings: list[str] = []
            parsed = parse_pdf(pdf_rows(fetch(pdf_url)), page)
            gallery = choose_gallery(page, parsed["venue_word"])
            items = build_items(parsed, page, gallery, colbase, warnings)
            for w in dict.fromkeys(warnings):
                print(f"  warn: {w}")
            if not items:
                print(f"  展示品を読めませんでした: {pdf_url}")
                continue
            start = min(i["start_date"] for i in items)
            end = max(i["end_date"] for i in items)
            title = f"名品展 {page['title']}"
            if parsed["feature"]:
                title += f"（特集展示「{parsed['feature']}」）"
            fname = f"usual_{start.replace('-', '')}_{page['slug']}.json"
            doc = {
                "schema_version": "1.0.0", "institution_code": "narahaku", "venue": "奈良国立博物館",
                "exhibition_title": title, "is_special": False,
                "default_start_date": start, "default_end_date": end, "source_url": page["url"],
                "scraped_at": dt.datetime.now(JST).replace(microsecond=0).isoformat(),
                "items": items,
            }
            if args.dry_run:
                n_id = sum(1 for i in items if not i["entity_key"].startswith("ext:"))
                print(f"  [dry-run] {fname}（{start}～{end}、{len(items)} 件、ColBase番号 {n_id} 件）")
                continue
            changed = write_if_changed(OUT_DIR / fname, doc)
            n_id = sum(1 for i in items if not i["entity_key"].startswith("ext:"))
            print(f"  {'更新' if changed else '変更なし'}: {fname}（{start}～{end}、{len(items)} 件、"
                  f"ColBase番号 {n_id} 件）")
            index[pdf_url] = {"file": fname, "end_date": end}
    if not args.dry_run:
        INDEX_PATH.write_text(json.dumps(dict(sorted(index.items())), ensure_ascii=False, indent=2) + "\n",
                              encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
