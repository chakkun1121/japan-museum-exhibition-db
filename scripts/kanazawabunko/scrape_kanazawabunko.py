#!/usr/bin/env python3
"""神奈川県立金沢文庫（kanazawabunko）の展覧会の出品目録を data/kanazawabunko/exhibitions/ に保存する。

使い方:
  python3 scripts/kanazawabunko/scrape_kanazawabunko.py
  python3 scripts/kanazawabunko/scrape_kanazawabunko.py --out-dir DIR --no-manual-check   （検証用。一時ディレクトリに出す）

「展覧会一覧」（ichiran/index.html）から、令和7年度（FY2025）以降の年度ごとの一覧ページを読み、
そこにリンクされた展覧会の詳細ページを見る。詳細ページの出品目録 PDF（pdftotext -layout で読む）から
明治以前と確認できた作品を収録する。

- 出品目録として読めない PDF（展覧会パンフレット・画像だけの PDF・縦書きで崩れた表など）は使わない。
  HTML の「主要展示作品」欄は全点の目録ではないため使わない。
- 表は「番号・指定・資料名・時代・所蔵」の 1 行 1 作品のものだけ読む。前期・後期で作品が分かれる表、
  複数行にまたがる行、番号が 1 から連番にならない表は書き出さず、警告だけ出す。
- 制作年代が明治以降、または年代を確認できない作品は収録しない。「原本○○」（写真・複製の記録）、
  「写真」「複製」「絵葉書」なども収録しない（件数と該当行を標準出力に出す）。
- 手作業で収録済みのファイル（この script が作ったものでないファイル）と、source_url・出品目録 PDF の
  URL が一致する展覧会は触らない（会期の日付は一致の判定に使わない）。
- 会期前・会期中の自分が作ったファイルは再取得して上書きする。会期終了後は取得しない。
- 展覧会パンフレット・ポスター等の PDF 本体と HTML はリポジトリに置かない（一時ディレクトリで処理する）。
- 作品解説文・画像は保存しない。

依存: 標準ライブラリと pdftotext（poppler-utils）。OCR・LLM は使わない。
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
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import common_http  # noqa: E402
from copies import is_copy  # noqa: E402

BASE = "https://www.pen-kanagawa.ed.jp"
ICHIRAN_URL = f"{BASE}/kanazawabunko/tenrankai/ichiran/index.html"
FIRST_FY = 7  # 令和7年度（FY2025）から。既存データの最初の展覧会に合わせる
OUT_DIR = ROOT / "data" / "kanazawabunko" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
VENUE = "神奈川県立金沢文庫"
HOLDER = "神奈川県立金沢文庫"
# 所蔵の欄で「個人蔵」など所蔵者を特定できないものは holder を空にする（ishikawa と同じ扱い）
UNKNOWN_HOLDER = {"個人蔵", "寄託", "所蔵者不明"}
DESIG_MAP = {"国宝": "national-treasure", "重文": "important-cultural-property",
             "重美": "important-art-object", "県文": "none"}
DESIG_TOKENS = set(DESIG_MAP)

FY_INDEX_RE = re.compile(r'href="(/kanazawabunko/tenrankai/ichiran/r(\d+)/index\.html)"')
DETAIL_RE = re.compile(r'href="(/kanazawabunko/tenrankai/ichiran/r(\d+)/(\d{6}[^"#?]*?)\.html)"')
PDF_RE = re.compile(r'href="([^"]+\.pdf)"', re.I)
H1_RE = re.compile(r"(?s)<h1[^>]*>(.*?)</h1>")
DATE_RANGE_RE = re.compile(
    r"^(?:(令和|平成|西暦)?(\d{1,4})年(?:\(\d{4}\))?)?\s*(\d{1,2})月\s*(\d{1,2})日.*?[～〜~]\s*"
    r"(?:(令和|平成|西暦)?(\d{1,4})年(?:\(\d{4}\))?)?\s*(\d{1,2})月\s*(\d{1,2})日"
)
ROW_RE = re.compile(r"^\s{0,6}(\d{1,3}|参考)\s+(\S.*)$")  # 行頭の番号（または「参考」）で始まる作品行
COL_SPLIT = re.compile(r"\s{2,}")
# 制作年代の欄かどうか判定する語（classify で年代を読む）
ERA_TOKEN_RE = re.compile(r"(世紀|時代|年|明治|大正|昭和|平成|令和|江戸|室町|鎌倉|桃山|安土|平安|奈良|飛鳥|縄文|弥生|古墳|南北朝|^\d{4}$)")
MODERN_RE = re.compile(r"(明治|大正|昭和|平成|令和|近代|現代)")
PRE_NAME_RE = re.compile(r"(江戸|室町|鎌倉|桃山|安土|平安|奈良|飛鳥|縄文|弥生|古墳|南北朝)")
# 写真・複製・絵葉書など、古い作品そのものではない記録を除く
RECORD_RE = re.compile(r"(写真|複製|絵葉書|ポスター|チラシ)")
OWN_FILE_RE = re.compile(r"^\d{8}_\d{8}_")  # この script が作るファイル名（{会期開始}_{会期終了}_{ページ}.json）


class Skip(Exception):
    """この展覧会は書き出さない（読み取りに自信が持てない）。理由は警告に出す。"""


def norm(s: str | None) -> str | None:
    if s is None:
        return None
    s = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", s)).strip()
    return s or None


def classify(era: str) -> str:
    """制作年代の文字列を 'pre'（明治以前と確認できた）/ 'post' / 'unknown' に分ける。"""
    t = re.sub(r"\s+", "", unicodedata.normalize("NFKC", era))
    if MODERN_RE.search(t):
        return "post"
    years = [int(y) for y in re.findall(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(?!\d)", t)]
    if years:
        return "post" if max(years) >= 1868 else "pre"
    if PRE_NAME_RE.search(t):
        return "pre"
    nums = [int(n) for grp in re.findall(r"(\d{1,2})(?:～(\d{1,2}))?世紀", t) for n in grp if n]
    if not nums:
        return "unknown"
    if max(nums) >= 20:
        return "post"
    if max(nums) == 19:
        return "unknown"  # 19世紀だけでは江戸か明治か決まらない
    return "pre"


def text_of(page_html: str) -> list[str]:
    body = re.sub(r"(?s)<(script|style).*?</\1>", "", page_html)
    return [re.sub(r"\s+", " ", l).strip() for l in H.unescape(re.sub(r"<[^>]+>", "\n", body)).split("\n")
            if l.strip()]


def to_date(reiwa_or_ad: str | None, year: str | None, month: int, day: int,
            default_year: int) -> dt.date:
    if year:
        n = int(year)
        y = {"令和": 2018 + n, "平成": 1988 + n}.get(reiwa_or_ad or "", n if n >= 1900 else None)
        if y is None:
            raise Skip(f"年を読めません: {reiwa_or_ad}{year}年")
    else:
        y = default_year
    return dt.date(y, month, day)


def parse_detail(page_html: str, fy: int, url: str) -> dict:
    """詳細ページから見出し・会期・会場を読む。読めなければ Skip。"""
    h1 = H1_RE.search(page_html)
    if not h1:
        raise Skip("見出し（h1）が見つかりません")
    title = norm(H.unescape(re.sub(r"<[^>]+>", "", h1.group(1))))
    title = re.sub(r"^【開催期間終了】\s*", "", title or "").strip()
    if not title:
        raise Skip("展覧会名が空です")
    lines = text_of(page_html)
    if "会期" not in lines:
        raise NotExhibition("会期の欄がないため、展覧会の詳細ページではありません")
    j = lines.index("会期")
    m = None
    for cand in lines[j + 1:j + 3]:
        m = DATE_RANGE_RE.match(unicodedata.normalize("NFKC", cand))
        if m:
            break
    if not m:
        raise Skip(f"会期を読めません: {' '.join(lines[j + 1:j + 3])}")
    fy_year = 2018 + fy  # 令和 fy 年度は西暦 2018+fy 年の 4 月から
    era1, y1, mo1, d1, era2, y2, mo2, d2 = m.groups()
    mo1, d1, mo2, d2 = int(mo1), int(d1), int(mo2), int(d2)
    start_year = fy_year if mo1 >= 4 else fy_year + 1
    start = to_date(era1, y1, mo1, d1, start_year)
    end_default = start.year + (1 if (mo2, d2) < (mo1, d1) else 0)
    end = to_date(era2, y2, mo2, d2, end_default)
    if end < start:
        raise Skip(f"会期の終わりが始まりより前です: {start}〜{end}")
    venue_line = next((lines[k + 1] for k, l in enumerate(lines) if l == "会場" and k + 1 < len(lines)), None)
    if venue_line and VENUE not in venue_line:
        raise Skip(f"会場が {VENUE} ではありません: {venue_line}")
    return {"title": title, "start": start.isoformat(), "end": end.isoformat(), "url": url}


def pdf_text(pdf: bytes) -> str:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        s = subprocess.run(["pdftotext", "-layout", str(path), "-"], check=True,
                           capture_output=True, text=True).stdout
    return s.replace("\f", "\n")


class NotExhibition(Skip):
    """展覧会の詳細ページではない（会期の欄がない。年間スケジュールなど）。黙って飛ばす。"""


DESIG_HEAD_RE = re.compile(r"^(国宝|重文|県文|重美)附?\s+(.+)$")  # 「国宝附 ○○」「重文附 ○○」
HOLDER_RE = re.compile(r"(蔵|管理|保管|家|寺|文庫|館|寄託|個人|院|神社|財団)")
NUMBER_HEAD_RE = re.compile(r"(^|\s)(№|No\.?|番号|出品番号)(\s|$)")  # 「資料番号」（ID の欄）は含めない
COUNT_TAIL_RE = re.compile(r"\s*[0-9一二三四五六七八九十]+(通|冊|幅|枚|点|軀|口|面|巻|帖|紙|節|組)$")  # 員数（「1通」など）
PERIOD_RE = re.compile(r"\d{1,2}月\d{1,2}日\s*[～~]")  # 作品ごとの展示期間


def half_digits(s: str) -> str:
    """全角の数字・英字だけを半角にする（（）などの記号は、手作業データと同じく全角のまま残す）。"""
    return re.sub(r"[０-９Ａ-Ｚａ-ｚ]", lambda m: chr(ord(m.group()) - 0xFEE0), s)


def tidy(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def bare_era(col: str) -> str:
    """「1通 鎌倉時代」のように員数が前に付く欄から、時代の部分だけを取る。"""
    parts = col.split(" ")
    k = next((i for i, p in enumerate(parts) if ERA_TOKEN_RE.search(p)), 0)
    return " ".join(parts[k:])


def bare_holder(col: str) -> str:
    """「1324 称名寺・神奈川県立金沢文庫管理」から所蔵者（「・」の前の名前、管理・保管の語を除く）を取る。"""
    parts = col.split(" ")
    k = next((i for i, p in enumerate(parts) if HOLDER_RE.search(p)), len(parts) - 1)
    txt = " ".join(parts[k:])
    txt = re.split(r"[・/]", txt)[0]
    return re.sub(r"(管理|保管|所蔵)$", "", txt).strip()


def is_list_text(text: str) -> bool:
    """出品目録らしい表か（見出しに 資料名/作品名/名称・時代/年代・所蔵 がある）。"""
    return bool(re.search(r"(資料名|作品名|名称)", text) and re.search(r"(時代|年代|年号)", text)
                and re.search(r"所蔵", text))


def parse_table(text: str, detail: dict, warn) -> tuple[list[dict], int]:
    """番号付きの 1 行 1 作品の表から明治以前の作品を items にする。戻り値: (items, 除外件数)。
    読めなければ Skip。"""
    if re.search(r"前期|後期", text):
        raise Skip("前期・後期で作品が入れ替わる表です（未対応）")
    norm_text = unicodedata.normalize("NFKC", text)
    if PERIOD_RE.search(norm_text):
        raise Skip("作品ごとに展示期間が違う表です（未対応）")
    header = next((half_digits(l) for l in text.split("\n")
                   if NUMBER_HEAD_RE.search(half_digits(l))
                   and re.search(r"(資料名|作品名|名称)", l)), "")
    if not header:
        raise Skip("番号・資料名の見出しがない表です（未対応）")
    if "所蔵" not in header:  # 所蔵が見出し行にない表は、所蔵者を別の注記から読むことになるため未対応
        raise Skip(f"所蔵の欄がない表です（未対応）: {header.strip()[:60]}")
    rows: list[dict] = []
    unread: list[str] = []
    for raw_line in text.split("\n"):
        line = half_digits(raw_line).rstrip()  # 全角の番号・数字を半角に
        if not line.strip():
            continue
        if len(line) - len(line.lstrip()) >= 7:  # 字下げされた行は複数行にまたがる行の続き。ここでは読まない
            continue
        m = ROW_RE.match(line)
        if not m:
            if re.match(r"^\s*\d", line):  # 番号で始まるのに作品行として読めない行
                unread.append(raw_line.strip())
            continue
        no_txt, rest = m.group(1), m.group(2).rstrip()
        cols = [c.strip() for c in COL_SPLIT.split(rest) if c.strip()]
        desig = None
        if cols and cols[0] in DESIG_TOKENS:  # 指定の欄
            desig = cols.pop(0)
        elif cols and DESIG_HEAD_RE.match(cols[0]):  # 指定と名称が 1 つの欄にある
            mm = DESIG_HEAD_RE.match(cols[0])
            desig, cols[0] = mm.group(1), mm.group(2)
        if len(cols) >= 2 and " " in cols[0] and not ERA_TOKEN_RE.search(cols[1]):
            # 名称・員数・時代が 1 つの空白で続く場合（「1通」を名称から外し、時代を別の欄にする）
            parts = cols[0].split(" ")
            k = next((i for i in range(1, len(parts)) if ERA_TOKEN_RE.search(parts[i])), None)
            if k is not None:
                name_part = COUNT_TAIL_RE.sub("", " ".join(parts[:k]))
                cols = [name_part, parts[k]] + cols[1:]
        if len(cols) == 2 and " " in cols[1]:  # 時代と所蔵が 1 つの空白で続く場合
            era_part, holder_part = cols[1].rsplit(" ", 1)
            if ERA_TOKEN_RE.search(era_part) and HOLDER_RE.search(holder_part):
                cols[1:] = [era_part, holder_part]
        if len(cols) < 3 or not cols[0]:
            unread.append(raw_line.strip())
            continue
        name = cols[0]
        # 時代: 名称の後で最初に時代らしい欄。所蔵: その後で最初に所蔵者らしい欄（員数・年号などは読まない）
        ei = next((i for i in range(1, len(cols)) if ERA_TOKEN_RE.search(cols[i])), None)
        hi = next((i for i in range((ei or 0) + 1, len(cols)) if HOLDER_RE.search(cols[i])), None) if ei is not None else None
        if ei is None or hi is None:
            unread.append(raw_line.strip())
            continue
        rows.append({"no": None if no_txt == "参考" else int(no_txt), "ref": no_txt == "参考",
                     "name": name, "era": cols[ei], "holder": cols[hi], "desig": desig,
                     "raw": raw_line.strip()})
    total = len(rows) + len(unread)
    if total == 0:
        raise Skip("作品行を 1 行も読めません")
    if len(unread) * 10 > total:  # 1割を超えて読めない行があるなら、表の読み取りが怪しい
        raise Skip(f"読めない行が多すぎます（{len(unread)}/{total}）: {unread[:3]}")
    for u in unread:
        warn(f"読めない行（未収録）: {u}")
    nums = sorted(r["no"] for r in rows if r["no"] is not None)
    if nums and nums != list(range(1, nums[-1] + 1)):
        missing = sorted(set(range(1, nums[-1] + 1)) - set(nums))
        raise Skip(f"番号が 1 から連番になりません（読めなかった番号: {missing[:10]}）")
    items: list[dict] = []
    excluded = 0
    for r in rows:
        era = norm(bare_era(r["era"])) or ""
        name = tidy(r["name"])
        if era.startswith("原本") or RECORD_RE.search(name) or RECORD_RE.search(era):
            excluded += 1
            continue
        cls = classify(era)
        if cls == "post" and not is_copy(name):
            excluded += 1
            continue
        if cls == "unknown" and not is_copy(name):
            warn(f"制作年代を確認できず（未収録）: {r['raw']}")
            continue
        holder_txt = norm(bare_holder(r["holder"])) or ""
        holder = None if holder_txt in UNKNOWN_HOLDER else holder_txt
        designation = DESIG_MAP.get(r["desig"]) if r["desig"] else None
        note = ["参考（番号なし）" if r["ref"] else f"目録{r['no']}"]
        if r["desig"]:
            note.append(f"指定：{r['desig']}")
        note.append(f"所蔵：{holder_txt}")
        items.append({
            "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
            "volume_index": None,
            "entity_key": f"ext:{holder or '所蔵者不明'}:{name}:作者不詳:0",
            "designation": designation,
            "title": name, "volume_or_part": None, "artist": None,
            "era": era, "holder": holder, "gallery": None,
            "start_date": detail["start"], "end_date": detail["end"],
            "date_overridden_by_note": False, "scene_note": None,
            "raw_note": "・".join(note), "list_number": r["no"],
        })
    # 同じ entity_key が複数あるとき（同名の作品）は、番号で区別する
    keys = [i["entity_key"] for i in items]
    for it in items:
        if keys.count(it["entity_key"]) > 1:
            tag = it["list_number"] if it["list_number"] is not None else "ref"
            it["entity_key"] = f"{it['entity_key']}#{tag}"
    if not items:
        raise Skip("明治以前と確認できた作品が 1 点もありません")
    return items, excluded


def fy_index_urls(index_html: str) -> list[str]:
    out: list[str] = []
    for path, fy in FY_INDEX_RE.findall(index_html):
        if int(fy) >= FIRST_FY:
            out.append(BASE + path)
    return list(dict.fromkeys(out))


def detail_urls(fy_html: str, fy: int) -> list[str]:
    out = [BASE + path for path, n, _slug in DETAIL_RE.findall(fy_html) if int(n) == fy]
    return list(dict.fromkeys(out))


def load_existing(out_dir: Path) -> tuple[dict[str, dict], set[str]]:
    """既存ファイルを読む。戻り値: (URL → 自作ファイルの内容, 手作業（または終了済み）の URL 集合)。"""
    own: dict[str, dict] = {}
    done: set[str] = set()
    today = dt.datetime.now(JST).date().isoformat()
    for f in sorted(out_dir.glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        urls = {d.get("source_url"), d.get("list_source_url")} - {None}
        if OWN_FILE_RE.match(f.name):
            own_url = d.get("source_url")
            own[own_url] = d
            if (d.get("default_end_date") or "") < today:
                done |= urls  # 終了済みの自作ファイルは再取得しない
        else:
            done |= urls
    return own, done


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", type=Path, default=OUT_DIR)
    ap.add_argument("--no-manual-check", action="store_true", help="手作業データとの重複判定をしない（検証用）")
    args = ap.parse_args()
    out_dir: Path = args.out_dir
    today = dt.datetime.now(JST).date()
    now = dt.datetime.now(JST).isoformat(timespec="seconds")
    own, done = load_existing(out_dir) if out_dir.exists() else ({}, set())
    if args.no_manual_check:
        own, done = {}, set()

    index = common_http.get(ICHIRAN_URL)
    index.raise_for_status()
    fy_urls = fy_index_urls(index.text)
    if not fy_urls:
        raise RuntimeError("展覧会一覧に年度ごとの一覧ページがありません")
    failed = 0
    wrote = 0
    for fy_url in fy_urls:
        fy = int(re.search(r"/r(\d+)/", fy_url).group(1))
        page = common_http.get(fy_url)
        page.raise_for_status()
        for url in detail_urls(page.text, fy):
            if url in done:
                continue
            try:
                wrote += scrape_detail(url, fy, today, out_dir, own, done, now)
            except common_http.Forbidden:
                raise
            except NotExhibition as e:
                print(f"{url}: 展覧会の詳細ではないため飛ばす（{e}）")
            except Skip as e:  # 読み取りに自信が持てない・未対応の形式。警告だけ出して次へ（失敗扱いにしない）
                print(f"{url}: 書き出しません: {e}", file=sys.stderr)
            except (subprocess.CalledProcessError, RuntimeError) as e:
                failed += 1
                print(f"{url}: 処理できませんでした: {e}", file=sys.stderr)
    print(f"新規・更新 {wrote} 件")
    return 1 if failed else 0


def scrape_detail(url: str, fy: int, today: dt.date, out_dir: Path, own: dict, done: set[str], now: str) -> int:
    page = common_http.get(url)
    page.raise_for_status()
    detail = parse_detail(page.text, fy, url)
    if dt.date.fromisoformat(detail["end"]) < today and url in own:
        return 0  # 会期終了済みの自作ファイルは取得済み
    pdfs = [urllib.parse.urljoin(url, p) for p in dict.fromkeys(PDF_RE.findall(page.text))]
    if any(p in done for p in pdfs):  # 出品目録が手作業データの出典になっている
        print(f"{url}: 手作業で収録済みのため触らない")
        return 0
    if not pdfs:
        print(f"{url}: PDF なし（書き出さない）")
        return 0
    warnings: list[str] = []

    def warn(msg: str) -> None:
        warnings.append(msg)
        print(f"  warn: {msg}", file=sys.stderr)

    lists: list[tuple[str, str]] = []
    for p in pdfs:
        res = common_http.get(p, referer=url)
        res.raise_for_status()
        text = pdf_text(res.content)
        if not text.strip():
            print(f"{p}: テキストのない PDF（画像のみ。読まない）")
            continue
        if not is_list_text(text):
            print(f"{p}: 出品目録ではないため読まない")
            continue
        lists.append((p, text))
    if not lists:
        print(f"{url}: 出品目録として読める PDF がありません（書き出さない）")
        return 0
    if len(lists) > 1:
        raise Skip(f"出品目録が複数あります: {[p for p, _ in lists]}")
    list_url, text = lists[0]
    items, excluded = parse_table(text, detail, warn)
    slug = url.rstrip("/").rsplit("/", 1)[-1][:-len(".html")]
    target = out_dir / f"{detail['start'].replace('-', '')}_{detail['end'].replace('-', '')}_{slug}.json"
    is_special = "特別展" in detail["title"]
    record = {
        "schema_version": "1.0.0", "institution_code": "kanazawabunko", "venue": VENUE,
        "exhibition_title": detail["title"], "is_special": is_special,
        "default_start_date": detail["start"], "default_end_date": detail["end"],
        "source_url": url, "list_source_url": list_url, "archived_from_wayback": False,
        "scraped_at": now, "list_status": (
            "公式サイトの出品目録 PDF（テキスト）から明治以前と確認できた作品を収録。"
            "明治以降・年代不明・「原本」や写真・複製などの記録は対象外。"
            f"除外 {excluded} 件、警告 {len(warnings)} 件"),
        "items": items,
    }
    if target.exists():
        old = json.loads(target.read_text(encoding="utf-8"))
        key = lambda r: [(i["title"], i["era"], i["holder"], i["list_number"]) for i in r["items"]]
        if key(old) == key(record):
            print(f"{target.name}: 変更なし")
            return 0
    out_dir.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {target} ({len(items)} items, 明治以降などで除外 {excluded} 件, 警告 {len(warnings)} 件)")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
