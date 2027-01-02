#!/usr/bin/env python3
"""大阪市立東洋陶磁美術館（moco）の特別展・特集展・企画展の出品目録を data/moco/exhibitions/ に保存する。

使い方: python3 scripts/moco/scrape_moco.py

- 「過去の展覧会」の年別一覧（サイトの「年を選択」と同じ POST）から、特別展・特集展・企画展を集める。
- 展覧会ページの作品リスト（List of Works）PDF を読む。PDF は一時ディレクトリで処理し、保存しない。
- 既存ファイルの source_url（展覧会ページ・目録 PDF）と一致するものには触らない（手作業の収録分を守る）。
- 表の列は見出し語の座標で分ける。見出しが読めない、番号が 1 から連番にならない、登録番号・作品名・
  時代・所蔵が取れない作品が 1 点でもあれば、その展覧会は書き出さず警告だけ出す。
- 明治以降の作品は除外する。作品解説文・画像・PDF 本体は保存しない。
依存: 標準ライブラリと pdftotext（poppler-utils）。OCR や LLM は使わない。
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
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import common_http  # noqa: E402
from copies import is_copy  # noqa: E402

BASE = "https://www.moco.or.jp"
YEAR_URL = f"{BASE}/wp/lib/playback.php"  # 年別一覧（サイトの JS と同じ POST）
PAGE_URL = BASE + "/exhibition/past/?e={e}"
OUT_DIR = ROOT / "data" / "moco" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
HOLDER = "大阪市立東洋陶磁美術館"
START_YEAR = 2013  # 収録の開始年（既存データの最初の展覧会に合わせる）
# 一覧の見出し語 → (ファイル名の種別, is_special)
KINDS = {"特別展": ("special", True), "特集展": ("special", False), "企画展": ("planned", False)}
DESIG = {"国宝": "national-treasure", "重要文化財": "important-cultural-property",
         "重要美術品": "important-art-object"}
LIST_PDF = re.compile(r"list|リスト|目録|出品", re.I)  # 作品リストの PDF。解説・ポスター・チラシは含めない
MODERN = re.compile(r"(明治|大正|昭和|平成|令和|近代|現代|20世紀)")  # 時代の範囲の始まりが明治以降（「江戸後期〜明治」は江戸から始まるので残す）
ACC = re.compile(r"^[A-Za-z]{0,3}\d{3,6}([-−－ー]\d+)?$")  # 登録番号（枝番つきも含む）
MODERN_ARTIST = re.compile(r"[（(]\s*(18[6-9]\d|19\d\d|20\d\d)")  # 作者の生年が 1868 年以降（作者名の欄の年）
ERA_BASE = {"令和": 2018, "平成": 1988, "昭和": 1925}
ENTRY = re.compile(r'<a href="\./\?e=(\d+)">(.*?)</a>', re.S)
WORD = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="[\d.]+" yMax="[\d.]+">(.*?)</word>')
KANJI = re.compile(r"[\u3400-\u9fff々〇]")  # 漢字を含む行だけ日本語の本文とみなす（読み仮名・英語を除く）


class Skip(Exception):
    """この展覧会は書き出さない（読み取りに自信が持てない）。理由は警告に出す。"""


# ---------- HTTP ----------

def post(url: str, data: dict[str, str]) -> str:
    if not common_http.allowed_by_robots(url):
        raise common_http.Forbidden(f"robots.txt で禁止されています: {url}")
    headers = dict(common_http.BROWSER_HEADERS)
    headers.update({"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "X-Requested-With": "XMLHttpRequest", "Referer": f"{BASE}/exhibition/past/"})
    common_http._throttle()
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=common_http.TIMEOUT_SEC) as res:
            return res.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        if e.code == 403:
            raise common_http.Forbidden(f"403 で拒否されました: {url}") from e
        raise


def list_entries(year: int) -> list[tuple[int, str]]:
    body = post(YEAR_URL, {"playback": str(year), "lang": "jp"})
    out = []
    for e, inner in ENTRY.findall(body):
        m = re.search(r'<span class="title">(.*?)</span>', inner, re.S)
        kind = html.unescape(m[1]).strip() if m else ""
        out.append((int(e), kind))
    return out


# ---------- 展覧会ページ ----------

def clean(s: str) -> str:
    s = html.unescape(re.sub(r"<[^>]+>", "", s))
    return re.sub(r"[ \u3000\s]+", " ", s).strip()


def year_of(era: str | None, y: str) -> int:
    if y == "元":
        n = 1
    else:
        n = int(y)
    if era is None:
        if n < 1000:
            raise Skip(f"西暦・元号が読めません: {y}")
        return n
    return ERA_BASE[era] + n


def ascii_url(url: str) -> str:
    """日本語のファイル名を含む URL を、送れる形（パーセントエンコード）にする。記録には読める形を使う。"""
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.quote(urllib.parse.unquote(parts.path), safe="/%")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def detail_of(e: int) -> dict:
    res = common_http.get(PAGE_URL.format(e=e))
    res.raise_for_status()
    text = res.text
    m = re.search(r'<div id="program">\s*<h3>(.*?)</h3>\s*<small>(.*?)</small>', text, re.S)
    if not m:
        raise Skip("展覧会ページの見出し・会期が読めません")
    title = clean(m[1]).replace(" 「", "「")
    s = unicodedata.normalize("NFKC", clean(m[2]))
    dates = re.findall(r"(令和|平成|昭和)?\s*(\d+|元)年\s*(\d{1,2})月\s*(\d{1,2})日", s)
    if len(dates) < 1:
        raise Skip(f"会期が読めません: {s}")
    ds = sorted(dt.date(year_of(a or None, y), int(mo), int(d)) for a, y, mo, d in dates)
    pdfs = [urllib.parse.urljoin(PAGE_URL.format(e=e), h)
            for h in re.findall(r'href="([^"]+\.pdf)"', text)]
    pdfs = [u for u in pdfs if LIST_PDF.search(urllib.parse.unquote(u))]
    return {"title": title, "start": ds[0].isoformat(), "end": ds[-1].isoformat(),
            "pdf": pdfs[0] if pdfs else None}


# ---------- 出品目録 PDF ----------

def pages_of(pdf: bytes) -> list[list[tuple[float, float, str]]]:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        out = subprocess.run(["pdftotext", "-bbox", str(path), "-"], check=True,
                             capture_output=True, text=True).stdout
    return [[(float(x), float(y), html.unescape(w)) for x, y, w in WORD.findall(p)]
            for p in out.split("<page ")[1:]]


def columns_of(words) -> dict[str, float] | None:
    """見出し行（作品名称の行）の語の左端。見出しが無いページは None（前のページの列を使う）。"""
    titles = [y for x, y, w in words if w == "作品名称"]
    if not titles:
        return None
    hy = titles[0]
    zone = [(x, y, w) for x, y, w in words if abs(y - hy) <= 14]
    labels = {"no": "No.", "gal": "展示室", "acc": "登録番号", "desig": "指定", "title": "作品名称",
              "era": "時代・世紀", "kiln": "窯/作者名", "size": "寸法等", "holder": "所蔵"}
    cols = {}
    for key, label in labels.items():
        hits = [x for x, _, w in zone if w == label]
        if hits:
            cols[key] = min(hits)
    required = ("no", "gal", "acc", "title", "era", "holder")
    if any(k not in cols for k in required):
        raise Skip(f"列見出しが揃っていません: {sorted(cols)}")
    return cols


def lines_of(ws) -> list[str]:
    """語を行ごとにまとめ、行の中は左から順に連結する。"""
    groups: list[list] = []
    for x, y, w in sorted(ws, key=lambda t: (t[1], t[0])):
        if groups and y - groups[-1][0] <= 2:
            groups[-1][1].append((x, w))
        else:
            groups.append([y, [(x, w)]])
    return ["".join(w for _, w in sorted(g, key=lambda t: t[0])) for _, g in groups]


def ja(ws) -> str:
    return "".join(line for line in lines_of(ws) if KANJI.search(line))


def row_of(n: int, ws, c: dict[str, float]) -> dict:
    def col(lo, hi):
        return [t for t in ws if lo <= t[0] < hi]

    acc_hi = (c["desig"] - 5) if "desig" in c else (c["title"] - 5)
    acc = [w for x, _, w in col(c["no"] - 6, acc_hi) if ACC.match(w)]
    era_hi = (c["kiln"] - 5) if "kiln" in c else (c["holder"] - 10)
    kiln_hi = (c["size"] - 5) if "size" in c else (c["holder"] - 10)
    desig_text = "".join(w for x, _, w in col(c["desig"] - 5, c["title"] - 5)) if "desig" in c else ""
    kiln_words = col(c["kiln"] - 5, kiln_hi) if "kiln" in c else []
    return {
        "n": n,
        "acc": acc[0] if acc else None,
        "title": ja(col(c["title"] - 5, c["era"] - 5)),
        "era": ja(col(c["era"] - 5, era_hi)),
        "kiln": ja(kiln_words),
        "holder": ja(col(c["holder"] - 10, 10_000)),
        "desig": desig_text,
        "modern_artist": bool(MODERN_ARTIST.search("".join(w for _, _, w in ws))),
    }


def rows_of(pdf: bytes) -> tuple[list[dict], int]:
    rows: list[dict] = []
    cols = None
    for page in pages_of(pdf):
        cols = columns_of(page) or cols
        if cols is None:
            raise Skip("列見出しが読めません")
        hy = min((y for x, y, w in page if w == "作品名称"), default=0)
        anchors = sorted((y, int(w)) for x, y, w in page
                         if w.isdigit() and y > hy + 5 and cols["no"] - 6 <= x < cols["gal"] - 5)
        for i, (ay, n) in enumerate(anchors):
            end = anchors[i + 1][0] - 5 if i + 1 < len(anchors) else ay + 80
            ws = [t for t in page if ay - 5 <= t[1] < end]
            rows.append(row_of(n, ws, cols))
    numbers = [r["n"] for r in rows]
    if not numbers or numbers != list(range(1, len(numbers) + 1)):
        raise Skip(f"番号が 1 から連番になりません: {numbers[:30]}…")
    return rows, len(rows)


def holder_of(text: str) -> tuple[str, str | None]:
    """所蔵の欄から holder と、寄贈・コレクション名の注記（raw_note 用）を決める。

    目録の見出しは「作品は全て大阪市立東洋陶磁美術館蔵」。所蔵の欄の（　）より前が所蔵者。
    空・美術館名・「○○寄贈」・「○○コレクション」は美術館の作品、個人蔵と書かれたものは個人蔵。
    それ以外（借用品など）は欄の名前をそのまま holder にする。
    """
    inner = re.search(r"（([^）]+)）", text)
    base = re.sub(r"（.*$", "", text).strip()
    note = inner[1] if inner else None
    if "個人" in text:
        return "個人蔵", note
    if not base or base == HOLDER or base.endswith("寄贈") or "コレクション" in base:
        return HOLDER, note or (base if base and base != HOLDER else None)
    return base, note


def items_of(rows: list[dict], start: str, end: str) -> tuple[list[dict], int]:
    items, excluded, missing = [], 0, []
    for r in rows:
        n = r["n"]
        if ((not r["era"] and r["modern_artist"]) or MODERN.match(r["era"])) and not is_copy(r["title"]):
            excluded += 1  # 時代の欄が空でも作者の生年が 1868 年以降なら明治以降の作品
            continue
        if not r["era"]:
            missing.append(n)  # 時代が確認できない作品は入れない
            print(f"  warn: No.{n} {r['title']}: 時代が読めないため除外")
            continue
        if not r["title"]:
            raise Skip(f"No.{n}: 作品名が読めません")
        holder, gift = holder_of(r["holder"])
        if not r["acc"] and holder == HOLDER:  # 美術館の作品なのに登録番号が無いのは読み取りの失敗
            raise Skip(f"No.{n}: 登録番号が読めません")
        designation = next((v for k, v in DESIG.items() if k in r["desig"]), None)
        note = [f"目録No.{n}"]
        if gift:
            note.append(f"（{gift}）")
        if r["kiln"]:
            note.append(f"窯・作者：{r['kiln']}")
        items.append({
            "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
            "volume_index": None, "entity_key": f"ext:{holder}:{r['title']}:作者不詳:0",
            "designation": designation, "title": r["title"], "volume_or_part": None, "artist": None,
            "era": r["era"], "holder": holder, "gallery": None, "start_date": start,
            "end_date": end, "date_overridden_by_note": False, "scene_note": None,
            "raw_note": "／".join(note), "list_number": n,
        })
    if len(missing) * 10 > len(rows):  # 1割を超えて時代が取れないなら、読み取りが怪しいので書き出さない
        raise Skip(f"時代が取れない作品が多すぎます: {missing}")
    keys = [i["entity_key"] for i in items]
    dup = sorted({k for k in keys if keys.count(k) > 1})
    if dup:
        print(f"  warn: 同じ entity_key が重複: {dup[:5]}")
    return items, excluded


# ---------- 既存データ・保存 ----------

def known_sources() -> set[str]:
    known: set[str] = set()
    for f in OUT_DIR.glob("*.json"):
        d = json.loads(f.read_text(encoding="utf-8"))
        known.add(d.get("source_url") or "")
        known.add(d.get("list_source_url") or "")
    return known


def main() -> int:
    known = known_sources()
    cands: dict[int, str] = {}
    for year in range(START_YEAR, dt.date.today().year + 1):
        for e, kind in list_entries(year):
            if kind in KINDS:
                cands.setdefault(e, kind)
    print(f"候補 {len(cands)} 件（{START_YEAR}年〜）")
    wrote = 0
    for e in sorted(cands):
        page = PAGE_URL.format(e=e)
        if page in known:
            continue
        kind = cands[e]
        try:
            d = detail_of(e)
            if not d["pdf"]:
                print(f"e={e}: 作品リスト PDF がありません（{kind}）。スキップ")
                continue
            if d["pdf"] in known:
                continue
            pdf = common_http.fetch_bytes(ascii_url(d["pdf"]), accept=common_http.PDF_ACCEPT)
            rows, total = rows_of(pdf)
            items, excluded = items_of(rows, d["start"], d["end"])
        except Skip as s:
            print(f"e={e}: 警告・書き出しません: {s}")
            continue
        tag, is_special = KINDS[kind]
        out = OUT_DIR / f"{d['start'][:4]}{d['start'][5:7]}_{tag}-{e}.json"
        if out.exists():
            print(f"{out.name}: 既にあるため触りません")
            continue
        record = {
            "schema_version": "1.0.0", "institution_code": "moco", "venue": HOLDER,
            "exhibition_title": d["title"], "is_special": is_special,
            "default_start_date": d["start"], "default_end_date": d["end"],
            "source_url": page, "list_source_url": d["pdf"], "archived_from_wayback": False,
            "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"), "items": items,
        }
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {out} ({len(items)} items, 明治以降で除外 {excluded})")
        wrote += 1
    print(f"新規 {wrote} 件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
