"""九州国立博物館 文化交流展示室（常設展）の展示作品一覧を取得し、data/kyuhaku/exhibitions/ に保存する。

情報源:
  https://collection.kyuhaku.jp/exhibition/            当月（例: 令和8年12月・1月に見られる作品）
  https://collection.kyuhaku.jp/exhibition/YYYYMM.html 前後の2か月分（ページ内の前後リンクをたどる）
  過去の月ページはサイトに残らないため、毎週「前・当・翌」の3ページを取って積み上げる。
  公式ページが無い月は Wayback Machine の最後の保存（対象期間の末日の1か月後まで）を使い、
  archived_from_wayback: true、source_url は元の公式 URL にする。

一覧の各行: 展示品名称 / 指定 / 出土地・作者・制作地等 / 所蔵者 / 展示場所 / 展示期間（予定）
  - 九博の収蔵品には収蔵品ギャラリー（/gallery/{id}.html）へのリンクがある。そのページから
    収蔵品番号（ColBase の organization_item_key と同じ、例: J1399）・時代・年付きの展示期間だけを取る
    （解説文は取らない: AGENT.md 2.1）。結果は data/kyuhaku/gallery_cache.json にキャッシュする。
  - 展示期間が「～2/14」のように開始日なしの場合は、
      (1) 既に保存済みの九博データで同じ作品・展示場所・終了日のレコードの開始日
      (2) 収蔵品ギャラリーの展示期間（終了日が一致するとき）
      (3) どちらも無ければ一覧の対象月の1日（raw_note に「開始日不明」と残す）
    の順で補う。

出力: data/kyuhaku/exhibitions/bunka_{YYYYMM}_t{テーマ番号}.json（1ページ×1テーマ=1ファイル）
  会期（対象2か月の末日）が実行日より前のファイルは取り直さない。

使い方:
  python3 scripts/kyuhaku/scrape_kyuhaku_bunka.py [--today YYYY-MM-DD] [--no-gallery]
"""

from __future__ import annotations

import argparse
import calendar
import datetime as dt
import html as htmllib
import json
import re
import sys
import unicodedata
import urllib.error
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import common_http  # noqa: E402
OUT_DIR = ROOT / "data" / "kyuhaku" / "exhibitions"
CACHE_PATH = ROOT / "data" / "kyuhaku" / "gallery_cache.json"
METADATA_PATH = ROOT / "data" / "kyuhaku" / "metadata.json"

BASE = "https://collection.kyuhaku.jp/exhibition/"
WAYBACK_CDX = "https://web.archive.org/cdx/search/cdx"
JST = dt.timezone(dt.timedelta(hours=9))

# schemas/raw_exhibition.schema.json の designation 列挙に合わせる。地方指定などは none にして raw_note に残す。
DESIG = {"国宝": "national-treasure", "重要文化財": "important-cultural-property",
         "重要美術品": "important-art-object"}
ARTIST_RE = re.compile(r"(筆|作|画|書|刻|造|製|模|写|著|撰|編|賛)$")

UNKNOWN_START_NOTE = "開始日不明（一覧に記載なし。初めて一覧で見た月の1日を仮置き）"

def fetch(url: str) -> str | None:
    """本文を返す。404 は None（呼び出し側で判断）。403 などは例外（回避しない）。"""
    res = common_http.get(url)
    if res.status_code == 404:
        return None
    res.raise_for_status()
    return res.text


def is_error_page(page: str) -> bool:
    return "エラー" in (re.search(r"<h1>([^<]*)", page) or [None, ""])[1]


def wayback_snapshot(url: str, win: tuple[dt.date, dt.date]) -> str | None:
    """対象期間の末日（+1か月）までに保存された最新の 200 の Wayback スナップショットの URL。"""
    until = win[1] + dt.timedelta(days=31)
    q = (f"{WAYBACK_CDX}?url={urllib.parse.quote(url, safe='')}&output=json"
         f"&filter=statuscode:200&to={until:%Y%m%d}235959&limit=-1")
    res = common_http.get(q)
    res.raise_for_status()
    if not res.text.strip():
        return None
    rows = json.loads(res.text)
    if len(rows) < 2:
        return None
    return f"https://web.archive.org/web/{rows[-1][1]}id_/{url}"


def month_page(url: str, win: tuple[dt.date, dt.date]) -> tuple[str | None, bool]:
    """公式ページ（無ければ Wayback）。返り値は (本文, Wayback から取ったか)。"""
    page = fetch(url)
    if page is not None and not is_error_page(page):
        return page, False
    snap = wayback_snapshot(url, win)
    if snap is None:
        return None, False
    page = fetch(snap)
    return (page, True) if page is not None and not is_error_page(page) else (None, False)


def nfkc(s: str | None) -> str:
    return unicodedata.normalize("NFKC", s or "").strip()


def text_of(fragment: str) -> str:
    t = re.sub(r"<!--.*?-->", "", fragment, flags=re.S)
    return re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", t))).strip()


# ---------------------------------------------------------------------------
# 日付（一覧は年なしの M/D）
# ---------------------------------------------------------------------------

def window_of(yyyymm: str) -> tuple[dt.date, dt.date]:
    """YYYYMM ページの対象期間（当月1日〜翌月末日）。"""
    y, m = int(yyyymm[:4]), int(yyyymm[4:])
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    return dt.date(y, m, 1), dt.date(ny, nm, calendar.monthrange(ny, nm)[1])


def _with_year(md: str, years: list[int]) -> list[dt.date]:
    m, d = (int(x) for x in md.split("/"))
    out = []
    for y in years:
        try:
            out.append(dt.date(y, m, d))
        except ValueError:
            pass
    return out


def parse_period(raw: str, win: tuple[dt.date, dt.date]) -> tuple[dt.date | None, dt.date | None]:
    """'12/1～2/14' / '～3/31' を対象期間に合わせて年を補って日付にする。

    開始日: 対象期間の末日以前で最も遅い候補。終了日: 対象期間の初日以降で最も早い候補。
    """
    s = nfkc(raw).replace("〜", "~").replace("～", "~")
    m = re.fullmatch(r"(\d{1,2}/\d{1,2})?\s*~\s*(\d{1,2}/\d{1,2})?", s)
    if not m:
        return None, None
    years = [win[0].year - 1, win[0].year, win[0].year + 1]
    start = end = None
    if m.group(1):
        c = [d for d in _with_year(m.group(1), years) if d <= win[1]]
        start = max(c) if c else None
    if m.group(2):
        c = [d for d in _with_year(m.group(2), years) if d >= win[0] and (start is None or d >= start)]
        end = min(c) if c else None
    return start, end


# ---------------------------------------------------------------------------
# 一覧ページ
# ---------------------------------------------------------------------------

def page_month(page: str, url: str) -> str:
    m = re.search(r"/(\d{6})\.html$", url)
    if m:
        return m.group(1)
    # トップ（当月）は前月リンクの翌月
    prev = re.search(r'class="prev"[^>]*>\s*<a href="(\d{6})\.html"', page)
    nxt = re.search(r'class="next"[^>]*>\s*<a href="(\d{6})\.html"', page)
    if prev:
        y, mo = int(prev.group(1)[:4]), int(prev.group(1)[4:])
        return f"{y + (mo == 12)}{(mo % 12) + 1:02d}"
    if nxt:
        y, mo = int(nxt.group(1)[:4]), int(nxt.group(1)[4:])
        return f"{y - (mo == 1)}{((mo - 2) % 12) + 1:02d}"
    raise ValueError(f"対象月が分かりません: {url}")


def neighbor_links(page: str) -> list[str]:
    return re.findall(r'class="(?:prev|next)"[^>]*>\s*<a href="(\d{6})\.html"', page)


def parse_list(page: str) -> list[dict]:
    """テーマ見出し（h3.theme）ごとに表の行を読む。"""
    themes = []
    parts = re.split(r'(<h3 class="theme theme(\d+)[^"]*"[^>]*>.*?</h3>)', page, flags=re.S)
    # parts: [前置き, h3全体, 番号, 本文, h3全体, 番号, 本文, ...]
    for i in range(1, len(parts) - 2, 3):
        h3, no, body = parts[i], parts[i + 1], parts[i + 2]
        title = re.search(r'<span class="title">(.*?)</span>', h3, flags=re.S)
        if int(no) <= 5 and title:
            name = text_of(title.group(1))
        else:  # 寄贈者顕彰室（A室）／アジアの民族造形（B室）のような番号なし見出し
            name = re.sub(r"\s*([（(／/])\s*", r"\1", text_of(h3)).replace(" ）", "）")
        rows = []
        for tr in re.findall(r"<tr>\s*<td.*?</tr>", body, flags=re.S):
            tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, flags=re.S)
            if len(tds) < 6:
                continue
            link = re.search(r"collection\.kyuhaku\.jp/gallery/(\d+)\.html", tds[0])
            rows.append({
                "title": nfkc(text_of(tds[0])), "desig": nfkc(text_of(tds[1])),
                "origin": nfkc(text_of(tds[2])), "holder": nfkc(text_of(tds[3])),
                "gallery": nfkc(text_of(tds[4])), "period": nfkc(text_of(tds[5])),
                "gallery_id": link.group(1) if link else None,
            })
        themes.append({"no": int(no), "name": nfkc(name), "rows": rows})
    return themes


# ---------------------------------------------------------------------------
# 収蔵品ギャラリー
# ---------------------------------------------------------------------------

def parse_gallery(page: str) -> dict:
    """収蔵品番号・時代・年代世紀・展示期間だけを取り出す（解説文は捨てる）。"""
    lines = [nfkc(text_of(x)) for x in re.split(r"<[^>]+>", re.sub(r"<script.*?</script>", "", page, flags=re.S))]
    lines = [x for x in lines if x]

    def after(label: str) -> str | None:
        for i, x in enumerate(lines[:-1]):
            if x == label:
                return lines[i + 1]
        return None

    period = None
    for x in lines:
        m = re.match(r"展示期間\(予定\):\s*(\d{4})年(\d{2})月(\d{2})日~(\d{4})年(\d{2})月(\d{2})日", x)
        if m:
            g = [int(v) for v in m.groups()]
            period = [dt.date(*g[:3]).isoformat(), dt.date(*g[3:]).isoformat()]
            break
    era = " ".join(v for v in (after("時代"), after("年代世紀")) if v) or None
    return {"catalog_id": after("収蔵品番号"), "era": era, "period": period}


class Gallery:
    def __init__(self, path: Path, enabled: bool):
        self.path, self.enabled = path, enabled
        self.cache: dict[str, dict] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        self.fetched = 0

    def get(self, gid: str, need_end: str | None = None) -> dict | None:
        """キャッシュを返す。無い・または必要な終了日の期間が無いときだけ取りに行く。"""
        c = self.cache.get(gid)
        stale = c is None or (need_end and not any(p[1] == need_end for p in c.get("periods", []))
                              and need_end not in c.get("checked_ends", []))
        if stale and self.enabled:
            try:
                page = fetch(f"https://collection.kyuhaku.jp/gallery/{gid}.html")
            except (common_http.HTTPStatusError, urllib.error.URLError) as e:
                print(f"  warn: 収蔵品ギャラリー {gid} の取得に失敗: {e}", file=sys.stderr)
                return c
            if page is None:
                print(f"  warn: 収蔵品ギャラリー {gid} は無い（404）", file=sys.stderr)
                return c
            g = parse_gallery(page)
            self.fetched += 1
            periods = (c or {}).get("periods", [])
            if g["period"] and g["period"] not in periods:
                periods = sorted(periods + [g["period"]])
            checked = sorted(set((c or {}).get("checked_ends", [])) | ({need_end} if need_end else set()))
            c = {"catalog_id": g["catalog_id"] or (c or {}).get("catalog_id"),
                 "era": g["era"] or (c or {}).get("era"), "periods": periods}
            # 終了日が一致する期間がギャラリーに無かった終了日（同じ確認を繰り返さない）
            checked = [e for e in checked if not any(p[1] == e for p in periods)]
            if checked:
                c["checked_ends"] = checked
            self.cache[gid] = c
            if self.fetched % 25 == 0:
                self.save()
        return c

    def save(self) -> None:
        self.path.write_text(json.dumps(dict(sorted(self.cache.items(), key=lambda kv: int(kv[0]))),
                                        ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# レコード化
# ---------------------------------------------------------------------------

def known_starts() -> dict[tuple, tuple[str, bool]]:
    """保存済みデータから (entity_key, gallery, end_date) → (開始日, 仮置きか)。

    確定した開始日を優先し、無ければ仮置きのうち最も早いものを使う
    （月ページごとに別の仮置き日が付いて逆引きで重複するのを防ぐ）。
    """
    out: dict[tuple, tuple[str, bool]] = {}
    for p in OUT_DIR.glob("*.json"):
        for it in json.loads(p.read_text(encoding="utf-8"))["items"]:
            tentative = "開始日不明" in (it.get("raw_note") or "")
            k = (it["entity_key"], it["gallery"], it["end_date"])
            cand = (it["start_date"], tentative)
            cur = out.get(k)
            if cur is None or (cur[1], cur[0]) > (cand[1], cand[0]):
                out[k] = cand
    return out


def _gallery_start(gallery: "Gallery", gid: str, end: dt.date) -> str | None:
    g = gallery.get(gid, end.isoformat())
    return next((p[0] for p in (g or {}).get("periods", []) if p[1] == end.isoformat()), None)


def build_item(r: dict, win, gallery: Gallery, colbase: set[str], starts: dict) -> dict | None:
    start, end = parse_period(r["period"], win)
    if end is None:
        print(f"  warn: 展示期間を読めないため除外: {r['title']} [{r['period']}]", file=sys.stderr)
        return None
    origin = r["origin"]
    artist = origin if origin and ARTIST_RE.search(origin) and "出土" not in origin else None
    holder = r["holder"] or None
    era, cid = None, None
    g = gallery.get(r["gallery_id"]) if r["gallery_id"] else None
    if g:
        era = g.get("era")
        cid = nfkc(g.get("catalog_id")) or None
    if cid:
        entity_key = f"kyuhaku:{cid}"
        if entity_key not in colbase:
            print(f"  note: {entity_key}（{r['title']}）は ColBase メタデータに無い番号", file=sys.stderr)
    else:
        # 作者が無い場合は出土地・制作地で同名作品を区別する（例: 刃部磨製石斧 × 2）
        entity_key = f"ext:{holder or '所蔵者不明'}:{r['title']}:{artist or origin or '作者不詳'}:0"
    gallery_name = (f"文化交流展示室 {r['gallery']}"
                    if r["gallery"].endswith("室") and r["gallery"] != "基本展示室" else r["gallery"])
    notes = []
    if r["desig"] and r["desig"] not in DESIG:
        notes.append(f"指定: {r['desig']}")
    if origin and not artist:
        notes.append(f"出土地・制作地等: {origin}")
    notes.append(f"展示期間（予定）: {r['period']}")
    if start is None:
        # 優先順: 保存済みの確定開始日 → 収蔵品ギャラリーの期間 → 保存済みの仮置き → 対象月の1日（仮置き）
        known, tentative = starts.get((entity_key, gallery_name, end.isoformat()), (None, False))
        s = known if known and not tentative else None
        if not s and r["gallery_id"]:
            s = _gallery_start(gallery, r["gallery_id"], end)
        if s:
            start = dt.date.fromisoformat(s)
        else:
            start = dt.date.fromisoformat(known) if known else win[0]
            notes.append(UNKNOWN_START_NOTE)
    return {
        "raw_catalog_id": cid, "base_catalog_id": cid, "normalized_catalog_id": cid, "volume_index": None,
        "entity_key": entity_key, "designation": DESIG.get(r["desig"], "none"),
        "title": r["title"], "volume_or_part": None, "artist": artist, "era": era, "holder": holder,
        "gallery": gallery_name,
        "start_date": start.isoformat(), "end_date": end.isoformat(), "raw_note": " / ".join(notes),
    }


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
    ap.add_argument("--no-gallery", action="store_true", help="収蔵品ギャラリーを取りに行かない（キャッシュのみ）")
    args = ap.parse_args(argv)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    colbase = set(json.loads(METADATA_PATH.read_text(encoding="utf-8"))["items"])
    gallery = Gallery(CACHE_PATH, not args.no_gallery)

    top = fetch(BASE)
    if top is None:
        raise SystemExit("ERROR: 九博の展示ページ（当月）を取得できません")
    pages = {page_month(top, BASE): (BASE, top)}
    for ym in neighbor_links(top):
        if ym not in pages:
            pages[ym] = (f"{BASE}{ym}.html", None)

    try:
        for ym in sorted(pages):  # 古い月から（開始日の補完に前の月の結果を使う）
            url, page = pages[ym]
            win = window_of(ym)
            if win[1] < args.today and any(OUT_DIR.glob(f"bunka_{ym}_t*.json")):
                print(f"{ym}: 対象期間終了済みのため skip")
                continue
            from_wb = False
            if page is None:
                page, from_wb = month_page(url, win)
            if page is None:
                print(f"{ym}: ページなし（公式・Wayback とも無し）")
                continue
            if from_wb:
                print(f"{ym}: 公式ページが無いため Wayback Machine の保存を使用")
            themes = parse_list(page)
            print(f"{ym}: テーマ {len(themes)}、作品 {sum(len(t['rows']) for t in themes)} 件")
            starts = known_starts()
            for t in themes:
                items = [x for x in (build_item(r, win, gallery, colbase, starts) for r in t["rows"]) if x]
                if not items:
                    continue
                label = f"テーマ{t['no']}「{t['name']}」" if t["no"] <= 5 else t["name"]
                doc = {
                    "schema_version": "1.0.0", "institution_code": "kyuhaku", "venue": "九州国立博物館",
                    "exhibition_title": f"文化交流展示 {label}", "is_special": False,
                    "default_start_date": win[0].isoformat(), "default_end_date": win[1].isoformat(),
                    "source_url": f"{BASE}{ym}.html",
                    "archived_from_wayback": from_wb,
                    "scraped_at": dt.datetime.now(JST).replace(microsecond=0).isoformat(),
                    "items": items,
                }
                name = f"bunka_{ym}_t{t['no']}.json"
                changed = write_if_changed(OUT_DIR / name, doc)
                n_id = sum(1 for i in items if i["entity_key"].startswith("kyuhaku:"))
                print(f"  {'更新' if changed else '変更なし'}: {name}（{len(items)} 件、収蔵品番号 {n_id} 件）")
    finally:
        gallery.save()
    print(f"収蔵品ギャラリー取得: {gallery.fetched} 件")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
