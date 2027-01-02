#!/usr/bin/env python3
"""名古屋市蓬左文庫（hosa）の展示案内から、出品リスト PDF を読んで data/hosa/exhibitions/ に保存する。

使い方:
  python3 scripts/hosa/scrape_hosa.py
      展示案内（exhibition/index.html）にリンクされた「今年度の展示」「今後の展示」ページを見て、
      出品リストがあり、まだ data/hosa/exhibitions/ に無い展覧会だけを追加する。
  python3 scripts/hosa/scrape_hosa.py --page URL --out DIR --no-skip
      検証用。指定ページだけを見て、既存データに関係なく DIR に書き出す。

既存ファイルは上書きしない（会期の開始日・終了日と source_url が一致するものは収録済みとして飛ばす）。

出品リストの読み方（pdf_rows）:
  pdftotext -bbox で単語ごとの座標を取り、表の列（作品名・作者所用者・時代・世紀・所蔵者）を
  x 座標で分ける。1 行に収まらない作品（題名や所有者が前後の行に折り返す）は、行番号の位置から
  最も近い行番号の作品へ入れる。大きい字（章の見出し）は除く。
  次の場合は、その展覧会を丸ごと書き出さない（標準出力に理由を出す）:
    - 題名が行番号の上と下の両方に分かれている（どちらに属すか決められない）
    - 列の位置が決められない・行番号が 1 から連番にならない・所蔵者が決められない
  時代が読めない作品は、その作品だけ入れない（推測で埋めない）。明治以降の作品は除外する。
解説文・画像は保存しない。PDF は一時ディレクトリで読み、リポジトリには置かない。
依存: 標準ライブラリと pdftotext（poppler-utils）。
"""

from __future__ import annotations

import argparse
import bisect
import datetime as dt
import html as H
import json
import re
import statistics
import subprocess
import sys
import tempfile
import unicodedata
from collections import Counter
from pathlib import Path
from urllib.parse import urljoin

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import common_http  # noqa: E402
from copies import is_copy  # noqa: E402

INDEX_URL = "https://housa.city.nagoya.jp/exhibition/"
OUT_DIR = ROOT / "data" / "hosa" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
VENUE = "名古屋市蓬左文庫"
ERA_BASE = {"平成": 1988, "令和": 2018, "昭和": 1925}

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


BBOX_WORD = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>', re.S)
TABLE_HEADER = {"No.", "No", "指定", "作品名称", "作品名", "作品名・所用者", "作者・所用者ほか",
                "作者・所用者・寄贈者", "作者・所用者", "作者", "所用者", "時代", "世紀", "所蔵者", "所蔵先",
                "展示期間", "期間", "図録№", "図録", "名称"}
MARK = re.compile(r"[〇◎●⦿□○◯]")
HEADER_LIKE = re.compile(r"作品名・|所用者・伝来|展示期間|所蔵者欄")
DIGIT = re.compile(r"[0-9]{1,3}")
DATE_LIKE = re.compile(r"[0-9]|世紀|年")


def pdf_words(data: bytes) -> list[list[dict]]:
    """ページごとの単語（座標つき）を返す。pdftotext -bbox の出力を一時ディレクトリで読む。"""
    with tempfile.TemporaryDirectory() as d:
        src = Path(d, "list.pdf")
        src.write_bytes(data)
        out = Path(d, "words.html")
        subprocess.run(["pdftotext", "-bbox", "-enc", "UTF-8", str(src), str(out)],
                       check=True, capture_output=True)
        doc = out.read_text(encoding="utf-8", errors="replace")
    pages = []
    for chunk in doc.split("<page ")[1:]:
        words = []
        for m in BBOX_WORD.finditer(chunk):
            t = unicodedata.normalize("NFKC", H.unescape(m.group(5))).strip()
            if not t:
                continue
            x0, y0, x1, y1 = (float(m.group(i)) for i in range(1, 5))
            words.append({"x0": x0, "x1": x1, "y0": y0, "y1": y1, "t": t})
        pages.append(words)
    return pages


def yc(w: dict) -> float:
    return (w["y0"] + w["y1"]) / 2


def join_pieces(ws: list[dict], body: float) -> str | None:
    """同じ欄の単語を読む順（行ごと、行内は左から）につなぐ。行が変わるところは空白なしでつなぐ。"""
    lines: list[list[dict]] = []
    for w in sorted(ws, key=yc):
        if lines and abs(yc(w) - yc(lines[-1][0])) < 4:
            lines[-1].append(w)
        else:
            lines.append([w])
    out = []
    for line in lines:
        line.sort(key=lambda w: w["x0"])
        for i, w in enumerate(line):
            if i and w["x0"] - line[i - 1]["x1"] > 0.2 * body:
                out.append(" ")
            out.append(w["t"])
    return clean("".join(out))


HOLDER_MAP = {
    "名古屋市蓬左文庫": "名古屋市蓬左文庫", "蓬左文庫": "名古屋市蓬左文庫",
    "徳川美術館": "徳川美術館",
    "徳川林政史研究所": "徳川林政史研究所", "林政史": "徳川林政史研究所",
    "個人": "個人蔵", "個人蔵": "個人蔵",
}
HOLDER_SUFFIX = ("館", "蔵", "文庫", "研究所", "寺", "神社", "美術館", "博物館", "ミュージアム", "会社", "協会", "所")
ERA_START = re.compile(
    r"^(?:朝鮮王朝|李氏朝鮮|万暦|萬暦|嘉靖|永楽|宣徳|成化|崇禎|康熙|雍正|乾隆|安土桃山|桃山|江戸|室町|鎌倉|南北朝|平安|奈良|飛鳥|縄文|弥生|古墳|戦国|明治|大正|昭和|平成|令和|"
    r"近世|中世|近代|古代|中国|朝鮮|李朝|高麗|南宋|北宋|宋|元|明|清|唐|漢|オランダ|阿蘭陀|ヨーロッパ|西洋|"
    r"文永|建治|弘安|正応|永仁|正安|嘉元|徳治|延慶|応長|正和|文保|元応|元亨|正中|嘉暦|元徳|元弘|建武|延元|"
    r"暦応|康永|貞和|観応|文和|延文|康安|貞治|応安|永和|康暦|永徳|至徳|嘉慶|康応|明徳|応永|正長|永享|嘉吉|文安|"
    r"宝徳|享徳|康正|長禄|寛正|文正|応仁|文明|長享|延徳|明応|文亀|永正|大永|享禄|天文|弘治|永禄|元亀|天正|文禄|"
    r"慶長|元和|寛永|正保|慶安|承応|明暦|万治|寛文|延宝|天和|貞享|元禄|宝永|正徳|享保|元文|寛保|延享|寛延|宝暦|"
    r"明和|安永|天明|寛政|享和|文化|文政|天保|弘化|嘉永|安政|万延|文久|元治|慶応|慶應|"
    r"インド|ペルシャ|琉球|日本|\d{1,2}世紀)(?=$|[\s\d<＜(（\-〜~時世年])"
)


def clean_holder(raw: str | None) -> str | None:
    """所蔵者欄から所蔵者名だけを取る（「(…寄贈)」の注記と、前期・後期の表示は落とす）。"""
    if not raw:
        return None
    h = re.sub(r"[（(].*$", "", raw).strip()
    h = re.sub(r"\s*(?:前期|後期)(?:[：:].*)?$", "", h).strip()
    h = re.sub(r"\s+[AB]$", "", h).strip()  # 展示期間の A・B（前期・後期）が所蔵者欄に入った場合
    return h or None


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


def pdf_rows(data: bytes) -> list[dict]:
    """出品リストの作品行を読む。各行は {no, title, owner, era, holder}（時代が読めなければ era は None）。
    読み方の要点は本ファイル冒頭の説明を参照。読めない・決められない場合は Skip。"""
    pages = pdf_words(data)
    allw = [w for p in pages for w in p]
    if not allw:
        raise Skip("PDF から文字を取り出せません（画像の PDF の可能性）")
    body = statistics.median(w["y1"] - w["y0"] for w in allw)
    # 章などの大きい見出しと表の見出し・印（〇◎など）は作品の文字ではないので外す
    pages = [[w for w in p if w["y1"] - w["y0"] <= 1.5 * body and w["t"] not in TABLE_HEADER
              and not MARK.fullmatch(w["t"]) and not HEADER_LIKE.search(w["t"])] for p in pages]

    # 行番号の列: 左側にある数字の列のうち、いちばん多いまとまり
    xs = sorted(w["x0"] for p in pages for w in p if DIGIT.fullmatch(w["t"]) and w["x0"] < 200)
    groups: list[list[float]] = []
    for x in xs:
        if groups and x - groups[-1][-1] <= 12:
            groups[-1].append(x)
        else:
            groups.append([x])
    if not groups:
        raise Skip("行番号の列が見つかりません")
    best = max(groups, key=len)
    if len(best) < 5:
        raise Skip("行番号の列が見つかりません")
    lo, hi = best[0] - 3, best[-1] + 3

    def is_anchor(w: dict) -> bool:
        return bool(DIGIT.fullmatch(w["t"])) and lo <= w["x0"] <= hi

    n_rows = sum(1 for p in pages for w in p if is_anchor(w))
    title_lo = hi + 3  # 行番号の列の右の少し先から作品名の列

    # 列の左端: 十分に多い単語の x 座標（同じ列は 8pt 以内にまとめる）
    body_words = [w for p in pages for w in p if w["x0"] >= title_lo]
    hist = Counter(round(w["x0"] / 3) * 3 for w in body_words)
    thresh = max(6, 0.15 * n_rows)
    starts: list[float] = []
    for x in sorted(x for x, c in hist.items() if c >= thresh):
        if starts and x - starts[-1] <= 14:  # 同じ列の左端がずれた分（時代の語の頭など）をまとめる
            if hist[x] > hist[starts[-1]]:
                starts[-1] = x
        else:
            starts.append(x)
    if len(starts) < 2:
        raise Skip("表の列が読めません")

    def col_of(x: float) -> int:
        idx = -1
        for i, s in enumerate(starts):
            if s - 4 <= x:
                idx = i
        return idx

    era_score: Counter = Counter()
    date_score: Counter = Counter()
    holder_score: Counter = Counter()
    for w in body_words:
        i = col_of(w["x0"])
        if i < 0:
            continue
        if ERA_START.match(w["t"]) and not re.search(r"[0-9]", w["t"]):
            era_score[i] += 1
        if DATE_LIKE.search(w["t"]):
            date_score[i] += 1
        if w["t"] in HOLDER_MAP or w["t"].endswith(HOLDER_SUFFIX):
            holder_score[i] += 1
    # 時代の列は、時代の名だけ（数字を含まない語）が最も多い列
    era_i = max(range(len(starts)), key=lambda i: era_score[i])
    if era_score[era_i] < max(3, 0.3 * n_rows):
        raise Skip("時代の列が見つかりません")
    owner_i = era_i - 1
    if owner_i < 0:
        raise Skip("作者・所用者の列が見つかりません")
    century_i = era_i + 1 if era_i + 1 < len(starts) and date_score[era_i + 1] >= 0.3 * n_rows else None
    after = [i for i in range(era_i + 1, len(starts)) if i != century_i and holder_score[i] > 0]
    holder_i = max(after, key=lambda i: holder_score[i]) if after else None

    era_x = starts[era_i]

    def region(w: dict) -> str | None:
        if w["x0"] < title_lo:
            return None
        i = col_of(w["x0"])
        # 作者欄の文字が長く、時代の語（数字を含まない）が時代の列の少し手前から始まる場合は時代とする
        if i == owner_i and w["x0"] >= era_x - 20 and ERA_START.match(w["t"]) and not re.search(r"[0-9]", w["t"]):
            return "era"
        if i < owner_i:
            return "title"
        if i == owner_i:
            return "owner"
        if i == era_i:
            return "era"
        if i == century_i:
            return "century"
        if i == holder_i:
            return "holder"
        return None

    # 行番号ごとに、近い行番号へ単語を入れる（縦の中点で分ける）
    anchors_by_page = []
    gaps = []
    for p in pages:
        a = sorted((w for w in p if is_anchor(w)), key=yc)
        anchors_by_page.append(a)
        gaps += [yc(b) - yc(c) for c, b in zip(a, a[1:])]
    spacing = statistics.median(gaps) if gaps else 2 * body

    rows: list[dict] = []
    for p, anchors in zip(pages, anchors_by_page):
        if not anchors:
            continue
        ys = [yc(a) for a in anchors]
        ids = {id(a) for a in anchors}
        # 「参考」の行（番号がなく、「参」「考」で始まる）は作品ではないので、次の番号の行までを除く
        ref_spans = []
        for w in p:
            if w["t"] == "参" and w["x0"] < title_lo:
                nxt = [y for y in ys if y > yc(w)]
                ref_spans.append((yc(w) - 8, nxt[0] if nxt else float("inf")))
        bucket: dict[int, list[tuple[str, dict]]] = {k: [] for k in range(len(anchors))}
        for w in p:
            if id(w) in ids:
                continue
            if any(a <= yc(w) < b for a, b in ref_spans):
                continue
            r = region(w)
            if r is None:
                continue
            y = yc(w)
            if y < ys[0] - spacing or y > ys[-1] + spacing:
                continue
            k = bisect.bisect_left(ys, y)
            cands = [c for c in (k - 1, k) if 0 <= c < len(ys)]
            d = {c: abs(y - ys[c]) for c in cands}
            near = min(cands, key=lambda c: d[c])
            if sum(1 for c in cands if d[c] == d[near]) > 1:
                raise Skip(f"行が決められません（No.{anchors[near]['t']} 付近）")
            bucket[near].append((r, w))
        for k, a in enumerate(anchors):
            no = a["t"]
            pieces = bucket[k]
            ya = ys[k]
            # 同じ番号の下に時代の行が複数ある場合（同じ番号の作品が縦に並ぶ）は、時代の行ごとに分ける
            era_lines: list[list[float]] = []
            for w in sorted((w for r, w in pieces if r == "era" and ERA_START.match(w["t"])), key=yc):
                if era_lines and yc(w) - era_lines[-1][-1] <= 6:
                    era_lines[-1].append(yc(w))
                else:
                    era_lines.append([yc(w)])
            if len(era_lines) <= 1:
                subs = [(pieces, era_lines[0][0] if era_lines else ya)]
            else:
                refs = [statistics.mean(l) for l in era_lines]
                subs = [([], ref) for ref in refs]
                for r, w in pieces:
                    d = sorted(range(len(refs)), key=lambda j: abs(yc(w) - refs[j]))
                    if abs(yc(w) - refs[d[0]]) == abs(yc(w) - refs[d[1]]):
                        raise Skip(f"行が決められません（No.{no}）")
                    subs[d[0]][0].append((r, w))
            for sub_pieces, ref in subs:
                # 題名が時代の行の上下に続く場合も、1 つの番号は 1 作品なので読む順につなぐ
                title_ws = [w for r, w in sub_pieces if r == "title"]
                title = join_pieces(title_ws, body)
                if not title:
                    raise Skip(f"作品名が読めません（No.{no}）")
                owner = join_pieces([w for r, w in sub_pieces if r == "owner"], body)
                era_ws = [w for r, w in sub_pieces if r == "era"]
                cen_ws = [w for r, w in sub_pieces if r == "century"]
                hold_ws = [w for r, w in sub_pieces if r == "holder"]
                if len(era_ws) > 3 or len(hold_ws) > 3:
                    raise Skip(f"時代・所蔵者の欄が読めません（No.{no}）")
                era = join_pieces(era_ws, body)
                if era and not ERA_START.match(era):
                    era = None  # 時代が読めない（推測で埋めない）
                if era and cen_ws:
                    era = f"{era} {join_pieces(cen_ws, body)}"
                rows.append({"no": int(no), "title": title, "owner": owner, "era": era,
                             "holder": join_pieces(hold_ws, body)})
    rows.sort(key=lambda r: r["no"])
    return rows


def build_items(data: bytes, room: str | None, start: str, end: str) -> tuple[list[dict], dict]:
    """出品リストから明治以前の作品を取り出す。読めない・決められない場合は Skip。
    時代が読めない作品は入れず、info["no_era"] に番号を残す。"""
    text = unicodedata.normalize("NFKC", pdf_text(data))
    if not text.strip():
        raise Skip("PDF から文字を取り出せません（画像の PDF の可能性）")
    rows = pdf_rows(data)
    if not rows:
        raise Skip("出品リストから作品行を読めません")
    nums = sorted({r["no"] for r in rows})
    if nums != list(range(1, len(nums) + 1)):
        raise Skip(f"番号が 1 から連番になりません（{nums[:5]}…{nums[-3:]}、{len(nums)} 番）")
    # 同じ番号の作品が縦に並ぶ（2 つまで）のは許す。それ以上・時代が読めない行が多いときは読み違いとみて書かない
    counts = Counter(r["no"] for r in rows)
    if max(counts.values()) > 2:
        raise Skip("同じ番号の行が 3 つ以上あります（読み違いの疑い）")
    no_era_rows = sum(1 for r in rows if r["era"] is None)
    if no_era_rows > 0.15 * len(rows):
        raise Skip(f"時代が読めない行が多すぎます（{no_era_rows}/{len(rows)}、読み違いの疑い）")
    exc = holder_exceptions(text)
    blank = holder_blank_default(text)
    items, modern, no_era = [], 0, []
    for r in rows:
        if r["era"] is None:
            no_era.append(r["no"])
            continue
        if era_is_modern(r["era"]) and not is_copy(r["title"]):
            modern += 1
            continue
        raw_holder = clean_holder(r["holder"])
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
        title_head, title_vol = split_volume(clean(r["title"]))
        title_c = clean(title_head or r["title"])
        artist, volume = split_volume(clean(r["owner"]))
        volume = volume or title_vol
        key_title = re.sub(r"\s+", "", title_c)
        items.append({
            "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
            "volume_index": None,
            "entity_key": f"ext:{holder_out or '所蔵者不明'}:{key_title}:{artist or '作者不詳'}:0",
            "designation": None, "title": title_c, "volume_or_part": volume, "artist": artist,
            "era": clean(r["era"]), "holder": holder_out, "gallery": room,
            "start_date": start, "end_date": end, "date_overridden_by_note": False,
            "scene_note": None, "raw_note": None, "list_number": str(r["no"]),
        })
    refs = [l.strip() for l in text.splitlines() if l.strip().startswith("参考")]
    info = {"rows": len(rows), "modern_excluded": modern, "refs": refs, "no_era": no_era}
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
                info_items, info = build_items(fetch_bytes(b["pdf_url"], referer=page), b["room"], start, end)
            except Skip as e:
                print(f"要確認（未収録）: {b['title']} ({start}〜{end}): {e}")
                continue
            for ref in info["refs"]:
                print(f"参考品は未収録: {b['title']}: {ref}")
            if info["no_era"]:
                print(f"時代が読めず未収録の作品（No.）: {b['title']} ({start}〜{end}): "
                      f"{', '.join(str(n) for n in info['no_era'])}")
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
                  f"明治以降 {info['modern_excluded']} 件除外、時代不明 {len(info['no_era'])} 件未収録)")
    print(f"追加 {written} 件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
