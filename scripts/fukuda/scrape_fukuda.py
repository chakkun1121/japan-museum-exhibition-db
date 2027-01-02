#!/usr/bin/env python3
"""福田美術館（fukuda）の展覧会の作品リスト PDF を data/fukuda/exhibitions/ に保存する。

使い方: python3 scripts/fukuda/scrape_fukuda.py

展覧会一覧（https://fukuda-art-museum.jp/exhibition/）から展覧会ページを読み、各ページの
「作品リスト」PDF を取得して、明治以前と確認できた作品だけを 1 展覧会 1 ファイルで書き出す。
- 会期が終了した展覧会は読まない。手作業で収録済み（source_url か会期が一致）のものは触らない。
- 出品リストが無い（まだ公開されていない）展覧会は何も書かずに次へ進む。
- 時代が読めない作品、「19-20世紀」のように明治以降を含む作品、明治以降の作品は収録しない
  （件数と該当行を標準エラーに出す）。
- 403/5xx などの HTTP エラーは common_http が例外にし、ここでは回避せず終了する。
依存: 標準ライブラリと pdftotext（poppler-utils）。
"""

from __future__ import annotations

import datetime as dt
import html as H
import json
import re
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import common_http  # noqa: E402
from copies import is_copy  # noqa: E402

INDEX_URL = "https://fukuda-art-museum.jp/exhibition/"
OUT_DIR = ROOT / "data" / "fukuda" / "exhibitions"
JST = dt.timezone(dt.timedelta(hours=9))
HOLDER = "福田美術館"
INSTITUTION = "fukuda"


def fetch_text(url: str) -> str:
    res = common_http.get(url)
    res.raise_for_status()
    return res.text


def fetch_bytes(url: str, referer: str) -> bytes:
    res = common_http.get(url, referer=referer)
    res.raise_for_status()
    return res.content


def clean(s: str | None) -> str | None:
    s = re.sub(r"\s+", " ", (s or "")).strip()
    return s or None


def exhibition_links(index_html: str) -> list[str]:
    urls = re.findall(r'href="([^"#?]*?/exhibition/\d+/?)"', index_html)
    out = []
    for u in urls:
        full = urllib.parse.urljoin(INDEX_URL, u).rstrip("/")
        if full not in out and full != INDEX_URL.rstrip("/"):
            out.append(full)
    return out


def page_title(page: str) -> str:
    h1 = re.search(r"<h1[^>]*>(.*?)</h1>", page, re.S)
    if h1:
        t = clean(H.unescape(re.sub(r"<[^>]+>", " ", h1.group(1))))
        if t:
            return t
    t = re.search(r"<title[^>]*>(.*?)</title>", page, re.S)
    if not t:
        raise RuntimeError("展覧会名が読めません")
    return clean(H.unescape(t.group(1)).split("|")[0]) or "不明"


DATE_RANGE = re.compile(
    r"(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日[^〜～~\-]*[〜～~\-]\s*(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日"
)


def page_period(page: str) -> tuple[str, str]:
    text = re.sub(r"\s+", " ", H.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"(?s)<(script|style).*?</\1>", "", page))))
    # 「会期 2026年9月19日（土）～ 2027年1月17日（日）」の会期を読む（本文中の別の日付は使わない）
    label = re.search(r"会期\s*[：:]?\s*\d{4}年", text)
    m = DATE_RANGE.search(text, label.start()) if label else None
    if not m:
        raise RuntimeError("会期が読めません")
    y1, m1, d1, y2, m2, d2 = (int(m.group(i)) for i in range(1, 7))
    return dt.date(y1, m1, d1).isoformat(), dt.date(y2, m2, d2).isoformat()


def pdf_links(page: str, page_url: str) -> list[str]:
    links = []
    for href, label in re.findall(r'<a[^>]+href="([^"]+\.pdf)"[^>]*>(.*?)</a>', page, re.S):
        # 日本語のファイル名は %エンコードして取得する（HTTP のリクエスト行は ASCII のみ）
        full = urllib.parse.quote(urllib.parse.unquote(urllib.parse.urljoin(page_url, H.unescape(href))),
                                  safe=":/?&=#+,;@%~")
        decoded = urllib.parse.unquote(full)
        if "リスト" in decoded or "リスト" in H.unescape(re.sub(r"<[^>]+>", "", label)):
            if full not in links:
                links.append(full)
    return links


def pdf_text(pdf: bytes) -> str:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        return subprocess.run(["pdftotext", "-layout", str(path), "-"], check=True,
                              capture_output=True, text=True).stdout


def period_dates(text: str, start: str, end: str) -> dict[str, tuple[str, str]]:
    """「前期：9/19（土）～11/17（火） 後期：…」から前期・後期の会期を読む。年は会期の開始年を基準に補う。"""
    base = dt.date.fromisoformat(start)
    out: dict[str, tuple[str, str]] = {}

    def md(m: str, d: str) -> str:
        day = dt.date(base.year, int(m), int(d))
        if day < base:
            day = dt.date(base.year + 1, int(m), int(d))
        return day.isoformat()

    for name in ("前期", "後期"):
        m = re.search(name + r"[：:]\s*(\d{1,2})/(\d{1,2})[^～〜~\-]*[～〜~\-]\s*(\d{1,2})/(\d{1,2})", text)
        if m:
            out[name] = (md(m.group(1), m.group(2)), md(m.group(3), m.group(4)))
    return out


MODERN = re.compile(r"(明治|大正|昭和|平成|令和|近代|現代)")
PRE_NAME = re.compile(r"(江戸|室町|鎌倉|桃山|安土|平安|奈良|慶長|元和|寛永|正保|慶安|承応|明暦|万治|寛文|延宝|天和|貞享|元禄|宝永|正徳|享保|元文|寛保|延享|寛延|宝暦|明和|安永|天明|寛政|享和|文化|文政|天保|弘化|嘉永|安政|万延|文久|元治|慶応|慶應)")
YEAR4 = re.compile(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(?!\d)")


def classify(era: str) -> str:
    """制作年の表記から 'pre'（明治以前と確認）/ 'post'（明治以降）/ 'unknown' を返す。"""
    t = re.sub(r"\s+", "", era)
    if "19-20世紀" in t or "19～20世紀" in t or "18-20世紀" in t:
        return "unknown"  # 明治以降を含む範囲は収録しない（確認できないため）
    if MODERN.search(t) or re.search(r"20世紀", t):
        return "post"
    years = [int(y) for y in YEAR4.findall(t)]
    if years:
        return "post" if max(years) >= 1868 else "pre"
    if re.search(r"(1[0-9]|[1-9])世紀", t) or PRE_NAME.search(t):
        return "pre"
    return "unknown"


PAT_WORD = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>')
COLS = [("no", "No."), ("artist", "作者名"), ("title", "作品名"), ("period", "展示期間"),
        ("material", "材"), ("shape", "形"), ("era", "制作年"), ("holder", "所")]


def pdf_pages_words(pdf: bytes) -> list[list[tuple[float, float, str]]]:
    """pdftotext -bbox の語（x, y, 文字）をページごとに返す。"""
    with tempfile.TemporaryDirectory() as d:
        path = Path(d, "list.pdf")
        path.write_bytes(pdf)
        s = subprocess.run(["pdftotext", "-bbox", str(path), "-"], check=True,
                           capture_output=True, text=True).stdout
    pages = []
    for pg in s.split("<page ")[1:]:
        words = [(float(a), float(b), H.unescape(t).strip()) for a, b, _, _, t in PAT_WORD.findall(pg)]
        pages.append([w for w in words if w[2]])
    return pages


def parse_rows(pages):
    """ページごとの語を列（ヘッダの x 位置）に振り分けて作品行を読む。戻り値: (rows, warnings)。"""
    rows: list[dict] = []
    warnings: list[str] = []
    header = None  # [(x, key)]
    pending = ""
    stray_artists: list[tuple[float, str]] = []
    for words in pages:
        labels = {w[2]: w for w in words if w[2] in ("No.", "作者名", "作品名", "展示期間", "材", "形", "制作年", "所")}
        if "作者名" in labels and "作品名" in labels:
            # 列の中心（ヘッダ語の中心）で振り分ける。左端では右寄せ・中央寄せの値を取り違えるため
            header = sorted(
                [((labels[text][0] + labels[text][0] + 8) / 2, key) for key, text in COLS if text in labels],
                key=lambda t: t[0])
            body = [w for w in words if w[1] > labels["作者名"][1] + 8]
        elif header is None:
            continue
        else:
            body = words
        # 行にまとめる
        body = sorted(body, key=lambda w: (w[1], w[0]))
        lines: list[list] = []
        for w in body:
            if lines and abs(lines[-1][0][1] - w[1]) <= 3.5:
                lines[-1].append(w)
            else:
                lines.append([w])
        for ln in lines:
            cells: dict[str, str] = {k: "" for _, k in header}
            for x, y, t in sorted(ln, key=lambda w: w[0]):
                # 語の中心に最も近い列へ入れる（語の幅は文字数で近似）
                cx = x + 5 * len(t) / 2
                col = min(header, key=lambda h: abs(h[0] - cx))[1]
                cells[col] += t
            text = "".join(cells.values())
            if not text.strip():
                continue
            no = cells.get("no", "").strip()
            if re.fullmatch(r"\d+", no):
                era = clean(cells.get("era", ""))
                if pending:
                    era = clean(f"{pending} {era or ''}")
                    pending = ""
                rows.append({
                    "y": ln[0][1], "no": int(no), "artist": clean(cells.get("artist")), "title": clean(cells.get("title")),
                    "period": clean(cells.get("period")), "material": clean(cells.get("material")),
                    "shape": clean(cells.get("shape")), "era": era,
                    "holder": clean(cells.get("holder")), "rawline": " | ".join(
                        f"{k}:{v}" for k, v in cells.items() if v),
                })
            elif not (cells.get("artist") or cells.get("title")) and cells.get("era") \
                    and not cells.get("period") and not cells.get("holder"):
                era = cells["era"].strip()
                if era.startswith("（") and rows:
                    rows[-1]["era"] = clean(f"{rows[-1]['era'] or ''} {era}")
                else:
                    pending = era
            elif cells.get("artist") and not cells.get("title") and not cells.get("era"):
                # 作者名が二行に渡る場合の続き（「伊藤若冲」の下に「画」など）は、近い行の作者に付ける
                stray_artists.append((ln[0][1], cells["artist"].strip()))
            elif cells.get("artist") or cells.get("title"):
                warnings.append(f"番号のない行（未収録）: {' | '.join(f'{k}:{v}' for k, v in cells.items() if v)}")
    if pending:
        warnings.append(f"制作年の続きが付く行がない（未収録）: {pending}")
    for y, name in stray_artists:
        # 作者名の続きは、同じ作品の行（作者が空で、上下 25pt 以内）に付ける
        near = [r for r in rows if not r["artist"] and abs(r["y"] - y) <= 25]
        if near:
            r = min(near, key=lambda r: abs(r["y"] - y))
            r["artist"] = name
        else:
            warnings.append(f"作者名の続きが行に付かない（未収録）: {name}")
    for r in rows:
        if r["artist"] and r["artist"].endswith("画") and len(r["artist"]) >= 3:
            r["artist"] = r["artist"][:-1]  # 「伊藤若冲画」の「画」（作者欄の付記）
    nos = [r["no"] for r in rows]
    if nos and nos != list(range(1, len(nos) + 1)):
        warnings.append(f"出品番号が連番でない: {nos[:5]}...")
    return rows, warnings


def items_of(rows: list[dict], start: str, end: str, periods: dict, exhibition_id: str):
    items, excluded = [], {"post": 0, "unknown": 0}
    # 同じ作者・作品名で制作年の違うものは、キーの作品名に制作年を添えて区別する
    eras: dict[tuple, set] = {}
    for r in rows:
        eras.setdefault((r["holder"], r["title"], r["artist"]), set()).add(r["era"])
    for r in rows:
        kind = classify(r["era"] or "")
        if (kind != "pre" and not is_copy(r["title"])) or not r["title"]:
            excluded["post" if kind == "post" else "unknown"] += 1
            if kind == "unknown":
                print(f"時代不明（未収録）: {r['rawline']}", file=sys.stderr)
            continue
        period = r["period"] or "通期"
        m = re.search(r"(\d{1,2})/(\d{1,2})\D*?[～〜~\-]\s*(\d{1,2})/(\d{1,2})", period)
        if m:  # 作品ごとの個別会期（例：「4/25（土）-5/8（金）」）
            base = dt.date.fromisoformat(start)
            def md(mo, d):
                day = dt.date(base.year, int(mo), int(d))
                return (day if day >= base else dt.date(base.year + 1, int(mo), int(d))).isoformat()
            s, e = md(m.group(1), m.group(2)), md(m.group(3), m.group(4))
        elif period in periods:
            s, e = periods[period]
        else:  # 通期など
            s, e = start, end
        holder = r["holder"] or "所蔵者不明"
        artist = r["artist"] or "作者不詳"
        key_title = r["title"]
        if len(eras[(r["holder"], r["title"], r["artist"])]) > 1:
            key_title += f"({r['era']})"
        items.append({
            "raw_catalog_id": None, "base_catalog_id": None, "normalized_catalog_id": None,
            "volume_index": None, "entity_key": f"ext:{holder}:{key_title}:{artist}:0",
            "designation": None, "title": r["title"], "volume_or_part": clean(
                f"{r['material'] or ''} {r['shape'] or ''}") or None,
            "artist": r["artist"], "era": r["era"], "holder": r["holder"], "gallery": None,
            "start_date": s, "end_date": e, "date_overridden_by_note": s != start or e != end,
            "scene_note": None, "raw_note": f"出品番号{r['no']}。展示期間 {period}",
            "list_number": r["no"],
        })
    return items, excluded


def existing_manual_or_ours(url: str, start: str, end: str, out: Path) -> str:
    """'manual'（手作業で収録済み）/ 'ours'（このスクリプトが作ったファイル）/ 'none'。"""
    for f in OUT_DIR.glob("*.json"):
        if f.name == "index.json":
            continue
        d = json.loads(f.read_text(encoding="utf-8"))
        if f == out:
            continue
        if d.get("source_url") == url or (d.get("default_start_date"), d.get("default_end_date")) == (start, end):
            return "manual"
    if out.exists():
        return "ours"
    return "none"


def scrape_exhibition(url: str, today: dt.date) -> None:
    page = fetch_text(url)
    title = page_title(page)
    start, end = page_period(page)
    if dt.date.fromisoformat(end) < today:
        print(f"{url}: 会期終了済み（読まない）")
        return
    ex_id = re.search(r"/exhibition/(\d+)", url).group(1)
    out = OUT_DIR / f"{ex_id}.json"
    state = existing_manual_or_ours(url, start, end, out)
    if state == "manual":
        print(f"{url}: 手作業で収録済み（触らない）")
        return
    links = pdf_links(page, url)
    if not links:
        print(f"{url}: 作品リスト（PDF）なし")
        return
    rows, warnings = [], []
    text_all = ""
    for pdf_url in links:
        pdf = fetch_bytes(pdf_url, referer=url)
        text_all += pdf_text(pdf)
        r, w = parse_rows(pdf_pages_words(pdf))
        rows += r
        warnings += w
    if not rows:
        raise RuntimeError(f"作品リストから作品を読めません: {url}")
    for w in warnings:
        print(w, file=sys.stderr)
    periods = period_dates(text_all, start, end)
    items, excluded = items_of(rows, start, end, periods, ex_id)
    print(f"{url}: 作品 {len(rows)} 行, 収録 {len(items)}, 除外 明治以降 {excluded['post']} / 時代不明 {excluded['unknown']}")
    if not items:
        print(f"{url}: 明治以前の作品なし")
        return
    record = {
        "schema_version": "1.0.0", "institution_code": INSTITUTION, "venue": HOLDER,
        "exhibition_title": title, "is_special": True,
        "default_start_date": start, "default_end_date": end, "source_url": url,
        "archived_from_wayback": False,
        "scraped_at": dt.datetime.now(JST).isoformat(timespec="seconds"),
        "list_source_url": links[0], "list_status": "retrieved",
        "items": items,
    }
    if state == "ours":
        old = json.loads(out.read_text(encoding="utf-8"))
        key = lambda r: [(i["title"], i["artist"], i["era"], i["start_date"], i["end_date"]) for i in r["items"]]
        if key(old) == key(record):
            print(f"{out.name}: 変更なし")
            return
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out} ({len(items)} items)")


def main() -> int:
    today = dt.datetime.now(JST).date()
    index = fetch_text(INDEX_URL)
    links = exhibition_links(index)
    if not links:
        raise RuntimeError("展覧会一覧に展覧会へのリンクがありません")
    for url in links:
        scrape_exhibition(url, today)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
