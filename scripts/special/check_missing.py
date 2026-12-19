#!/usr/bin/env python3
"""各館の一覧ページにある特別展のうち、data/ にまだ無いものを検出する。

国立館と三の丸尚蔵館はこのファイル、それ以外の館は listers.py で一覧を読む。

使い方:
  python3 scripts/special/check_missing.py                 # 全館を調べて表示するだけ
  python3 scripts/special/check_missing.py --museum tnm    # 1館だけ
  python3 scripts/special/check_missing.py --issues        # 未収録分の GitHub issue を作成・収録済みは close（gh が必要）

- 有無は「館 ＋ 会期の開始日・終了日」で判定する（展覧会名は表記が揺れるので使わない）。
- 対象は会期が終わっていないもの（開催中・開催予定）。
- 拾うのは展覧会名・会期・URL だけ（解説文は保存しない）。
- 一覧から1件も読めなければ、ページ構成が変わったとみなしてエラー終了する。
依存: 標準ライブラリのみ。
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import re
import subprocess
import sys
import time
import unicodedata
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import listers  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
USER_AGENT = ("Mozilla/5.0 (compatible; museum-exhibition-db/0.1; "
              "+https://github.com/chakkun1121/japan-museum-exhibition-db)")
REQUEST_INTERVAL_SEC = 5.0
JST = dt.timezone(dt.timedelta(hours=9))
LABEL = "missing-exhibition"

_PERIOD = re.compile(
    r"(20\d\d)年\s*(\d{1,2})月\s*(\d{1,2})日\s*[~〜–—-]\s*(?:(20\d\d)年\s*)?(\d{1,2})月\s*(\d{1,2})日")


def text_of(fragment: str) -> str:
    fragment = re.sub(r"<(rt|rp)\b[^>]*>.*?</\1>", "", fragment, flags=re.S)  # ふりがな
    fragment = re.sub(r"</?(ruby|rb)\b[^>]*>", "", fragment)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def parse_period(fragment: str) -> tuple[str, str] | None:
    """「令和8年（2026）12月12日（土）～1月17日（日）」などから (開始日, 終了日) を取る。"""
    s = unicodedata.normalize("NFKC", text_of(fragment))
    s = re.sub(r"令和\s*(\d+)年\s*(?:\(20\d\d\))?", lambda m: f"{2018 + int(m[1])}年", s)
    s = re.sub(r"\([^)]*\)", " ", s)  # 曜日
    m = _PERIOD.search(s)
    if not m:
        return None
    y1, m1, d1, y2, m2, d2 = m.groups()
    year2 = int(y2) if y2 else int(y1) + (int(m2) < int(m1))
    return (dt.date(int(y1), int(m1), int(d1)).isoformat(),
            dt.date(year2, int(m2), int(d2)).isoformat())


def fetch(url: str, ua: str = USER_AGENT) -> str:
    time.sleep(REQUEST_INTERVAL_SEC)
    req = urllib.request.Request(url, headers={"User-Agent": ua})
    with urllib.request.urlopen(req, timeout=60) as res:
        return res.read().decode("utf-8", errors="replace")


def entry(title: str, period: tuple[str, str] | None, url: str) -> dict:
    if not period:
        raise ValueError(f"会期が読めません: {title} ({url})")
    return {"title": title, "start": period[0], "end": period[1], "url": url}


def list_tnm() -> list[dict]:
    url = "https://www.tnm.jp/modules/r_exhibition/index.php?controller=ctg&cid=1"
    page = fetch(url)
    body = page[page.index('<ul class="information-list'):]
    out = []
    for li in body.split('<div class="img"')[1:]:
        title = re.search(r'<h2 class="title">(.*?)</h2>', li, re.S)
        link = re.search(r'href="(https://www\.tnm\.jp/modules/r_free_page/index\.php\?id=\d+)"', li)
        if title:
            out.append(entry(text_of(title[1]), parse_period(li), link[1] if link else url))
    return out


def list_narahaku() -> list[dict]:
    url = "https://www.narahaku.go.jp/exhibition_cat/special/"
    # 奈良博は UA に Chrome/ などが無いと 403 を返すので足す（scrape_narahaku_usual.py と同じ）
    page = fetch(url, USER_AGENT + " Chrome/130.0")
    out = []
    for block in page.split('class="wp-block-columns exhibition-box"')[1:]:
        # 特集展示（thematic_exhibition）は名品展の一部なので対象外
        if not re.search(r'class="label (?:special|feature)(?:_exhibition)?"', block):
            continue
        title = re.search(r'class="exhibition-txt">(.*?)</p>', block, re.S)
        period = re.search(r'class="kaiki-txt">(.*?)</p>', block, re.S)
        link = re.search(r'href="(https://www\.narahaku\.go\.jp/exhibition/special/[^"]+)"', block)
        out.append(entry(text_of(title[1]), parse_period(period[1]), link[1] if link else url))
    return out


def list_kyohaku() -> list[dict]:
    base = "https://www.kyohaku.go.jp"
    url = f"{base}/jp/exhibitions/special/"
    out = []
    for block in fetch(url).split('class="exhibitionList__item"')[1:]:
        if not re.search(r'class="exhibitionList__cap">特別展<', block):
            continue
        title = re.search(r'class="exhibitionList__title">(.*?)</h3>', block, re.S)
        period = re.search(r'class="exhibitionList__date">(.*?)</div>', block, re.S)
        link = re.search(r'<a href="([^"]+)"', block)
        href = link[1] if link else url
        out.append(entry(text_of(title[1]), parse_period(period[1]),
                         base + href if href.startswith("/") else href))
    return out


def list_kyuhaku() -> list[dict]:
    url = "https://www.kyuhaku.jp/exhibition/exhibition_schedule.html"
    out = []
    for block in fetch(url).split('class="entry-title"')[1:]:
        block = re.sub(r"<!--.*?-->", "", block, flags=re.S)
        if not re.search(r"<h5[^>]*>\s*特別展\s*</h5>", block):
            continue
        title = re.search(r"<h3[^>]*>(.*?)</h3>", block, re.S)
        data = block.split('class="entry-data"', 1)[1]
        out.append(entry(text_of(title[1]), parse_period(data), url))
    return out


def list_shozokan() -> list[dict]:
    out: dict[str, dict] = {}
    for url in ("https://shozokan.nich.go.jp/exhibitions",
                "https://shozokan.nich.go.jp/exhibitions/upcoming"):
        for block in fetch(url).split('class="exhibitions-list__item"')[1:]:
            if "is-shozokan" not in block:  # 他館での展示は対象外
                continue
            link = re.search(r'href="([^"]+)"', block)
            title = re.search(r'class="exhibitions-list__title">(.*?)</h2>', block, re.S)
            period = re.search(r'datetime="(\d{4}-\d\d-\d\d)/(\d{4}-\d\d-\d\d)"', block)
            out[link[1]] = entry(text_of(title[1]), period.groups() if period else None, link[1])
    return list(out.values())


MUSEUMS = {
    "tnm": ("東京国立博物館", list_tnm),
    "narahaku": ("奈良国立博物館", list_narahaku),
    "kyohaku": ("京都国立博物館", list_kyohaku),
    "kyuhaku": ("九州国立博物館", list_kyuhaku),
    "shozokan": ("皇居三の丸尚蔵館", list_shozokan),
}


# 国立館以外の館（listers.py）。こちらは常設・企画展も一覧に混ざるので、収録済みの判定に全展覧会を使う
NATIONAL = set(MUSEUMS)
MUSEUMS.update(listers.MUSEUMS)


def recorded_periods(code: str) -> list[tuple[str, str]]:
    """data/ にある特別展の会期。"""
    periods = []
    for path in (ROOT / "data" / code).glob("*exhibitions/*.json"):
        if path.name == "index.json" or (code == "tnm" and path.parent.name == "exhibitions"):
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("is_special") or code not in NATIONAL:
            periods.append((data.get("default_start_date"), data.get("default_end_date")))
    return periods


def check(code: str, today: str) -> tuple[dict[str, list[dict]], set[str]]:
    """(未収録のキー -> 展覧会, 収録済みのキー) を返す。"""
    venue, lister = MUSEUMS[code]
    listed = lister()
    if not listed:
        raise ValueError(f"{venue}: 一覧から1件も読めません（ページ構成の変更を確認してください）")
    recorded = recorded_periods(code)
    groups: dict[tuple[str, str], list[dict]] = {}
    for e in listed:
        if e["end"] >= today:
            groups.setdefault((e["start"], e["end"]), []).append(e)
    missing = {f"{code}|{s}|{e}": items for (s, e), items in groups.items()
               if recorded.count((s, e)) < len(items)}
    done = {f"{code}|{s}|{e}" for s, e in recorded} - set(missing)
    print(f"{venue}: 一覧 {len(listed)} 件、開催中・予定 {sum(map(len, groups.values()))} 件、"
          f"うち未収録の会期 {len(missing)} 件")
    for items in missing.values():
        for e in items:
            print(f"  - {e['start']}〜{e['end']} {e['title']} {e['url']}")
    return missing, done


def gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def sync_issues(code: str, missing: dict[str, list[dict]], done: set[str]) -> None:
    gh("label", "create", LABEL, "--force", "--description", "出品リストが未収録の展覧会")
    issues = json.loads(gh("issue", "list", "--label", LABEL, "--state", "all",
                           "--limit", "1000", "--json", "number,state,body"))
    known = {}
    for issue in issues:
        m = re.search(r"<!-- exhibition: (\S+) -->", issue["body"])
        if m:
            known[m[1]] = issue
    venue = MUSEUMS[code][0]
    for key, items in missing.items():
        if key in known:
            continue
        first = items[0]
        lines = "\n".join(f"- {e['title']}\n  {e['url']}" for e in items)
        body = (f"<!-- exhibition: {key} -->\n{venue}の展覧会の出品リストが data/ にありません。\n\n"
                f"会期: {first['start']}〜{first['end']}\n\n{lines}\n\n"
                f"出品目録が公開されたら AGENT.md 5.1 の形式で data/{code}/ に追加してください。"
                "同じ会期のデータが入ると、次回の実行でこの issue は閉じます。")
        gh("issue", "create", "--label", LABEL, "--body", body,
           "--title", f"未収録: {venue} {first['title']}（{first['start']}〜{first['end']}）")
    for key, issue in known.items():
        if key in done and issue["state"] == "OPEN":
            gh("issue", "close", str(issue["number"]), "--comment", "data/ に追加されたので閉じます。")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--museum", choices=sorted(MUSEUMS), action="append")
    ap.add_argument("--issues", action="store_true")
    args = ap.parse_args()
    today = dt.datetime.now(JST).date().isoformat()
    failed = 0
    for code in args.museum or MUSEUMS:
        try:
            missing, done = check(code, today)
            if args.issues:
                sync_issues(code, missing, done)
        except Exception as e:  # 1館の失敗で他館を止めない
            detail = getattr(e, "stderr", None) or e
            print(f"ERROR {code}: {detail}", file=sys.stderr)
            failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
