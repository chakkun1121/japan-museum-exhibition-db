#!/usr/bin/env python3
"""皇居三の丸尚蔵館 公式収蔵品サイトから、事実情報（詳細表の項目）のみを取得する。

AGENT.md 2 に準拠する:
  - 解説文・見どころ等の本文は一切抽出・保存しない（詳細表 <table> の th/td のみ読む）。
  - 生HTMLはコミットしない。--out で指定するローカル一時ディレクトリにのみ保存する。
  - リクエスト間は MIN_INTERVAL 秒以上あける（プロセスをまたいでも共有のロックで直列化）。

使い方:
  python3 fetch_official.py list   --out DIR   # 一覧（hasImage=true, 全ページ）から詳細ID一覧を作る
  python3 fetch_official.py detail ID --out DIR  # 1作品の詳細表を取得して DIR/detail/ID.json に保存
"""
import argparse
import datetime as dt
import fcntl
import html
import json
import os
import re
import sys
import time
import http.cookiejar
import urllib.error
import urllib.request
from pathlib import Path

# scripts/ 直下の共通ヘルパ（robots.txt 確認・ブラウザ相当のヘッダ）
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import common_http  # noqa: E402

BASE = "https://collection.shozokan.nich.go.jp/"
# サイト側の「次へ」リンクと同じパラメータ順（view=list&page=N&limit=100）にする
LIST_QUERY = (
    "at=searchByTheme&id=1&hasImage=&photograph=include&sortBy=lastUpdated"
    "&sortType=desc&hasImage=true&view=list&page={page}&limit=100"
)
MIN_INTERVAL = 4.5  # 秒。3〜5秒以上の要件を満たす
LOCK_DIR = os.path.expanduser("~/.cache/museum-exhibition-db")
LOCK_FILE = os.path.join(LOCK_DIR, "shozokan_throttle.lock")


def throttle():
    """全プロセス共通のロックを取り、前回リクエストから MIN_INTERVAL 秒空ける。"""
    os.makedirs(LOCK_DIR, exist_ok=True)
    with open(LOCK_FILE, "a+") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        lk.seek(0)
        s = lk.read().strip()
        last = float(s) if s else 0.0
        wait = last + MIN_INTERVAL - time.time()
        if wait > 0:
            time.sleep(wait)
        lk.seek(0)
        lk.truncate()
        lk.write(str(time.time()))
        lk.flush()
        fcntl.flock(lk, fcntl.LOCK_UN)


# ページング（page=N）はセッションCookieが無いと1ページ目と同じ内容が返るため、Cookieを保持する
_OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def fetch(url):
    """robots.txt で禁止された URL は取らない。UA・Accept は通常の Chrome 相当（common_http）。
    403 は止める（リトライや回避はしない）。Cookie は上の _OPENER が保持する。"""
    if not common_http.allowed_by_robots(url):
        raise RuntimeError(f"robots.txt で禁止されています: {url}")
    throttle()
    req = urllib.request.Request(url, headers=dict(common_http.BROWSER_HEADERS))
    try:
        with _OPENER.open(req, timeout=30) as r:
            return r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        if e.code == 403:
            raise RuntimeError(f"403 で拒否されました（停止）: {url}") from e
        raise


def clean(fragment):
    fragment = re.sub(r"<!--.*?-->", "", fragment, flags=re.S)  # サイト側でコメントアウトされた値は無視
    text = html.unescape(re.sub(r"<[^>]+>", " ", fragment))
    return re.sub(r"\s+", " ", text).strip()


def parse_detail(page):
    m = re.search(r"<table>(.*?)</table>", page, re.S)
    if not m:
        raise ValueError("詳細表が見つからない")
    fields = {}
    for th, td in re.findall(r"<th[^>]*>(.*?)</th>\s*<td[^>]*>(.*?)</td>", m.group(1), re.S):
        label = clean(th)
        if label:
            fields[label] = clean(td)
    if not fields.get("管理番号"):
        raise ValueError("管理番号が空または見つからない（別ページ構造の可能性）")
    return fields


def cmd_list(out):
    ids = []
    total = None
    for page_no in range(1, 100):
        page = fetch(f"{BASE}?{LIST_QUERY.format(page=page_no)}")
        if total is None:
            m = re.search(r"/\s*([0-9,]+)件中", page)
            total = int(m.group(1).replace(",", "")) if m else None
        found = re.findall(r"at=detail&id=(\d+)", page)
        new = [i for i in dict.fromkeys(found) if i not in ids]
        if not new:
            break
        ids.extend(new)
        if total is not None and len(ids) >= total:
            break
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "list.json"), "w", encoding="utf-8") as f:
        json.dump({"total_reported": total, "count": len(ids), "ids": ids}, f, ensure_ascii=False, indent=2)
    print(json.dumps({"total_reported": total, "count": len(ids)}, ensure_ascii=False))


def cmd_detail(work_id, out):
    detail_dir = os.path.join(out, "detail")
    html_dir = os.path.join(out, "html")
    os.makedirs(detail_dir, exist_ok=True)
    os.makedirs(html_dir, exist_ok=True)
    target = os.path.join(detail_dir, f"{work_id}.json")
    if os.path.exists(target):
        print(f"skip (exists): {target}")
        return
    url = f"{BASE}?at=detail&id={work_id}&rec_no=0&artpic_id=&ated=searchByTheme"
    page = fetch(url)
    with open(os.path.join(html_dir, f"{work_id}.html"), "w", encoding="utf-8") as f:
        f.write(page)
    fields = parse_detail(page)
    record = {
        "site_id": work_id,
        "management_no": fields["管理番号"],
        "fields": fields,
        "source_url": f"https://shozokan.nich.go.jp/collection/object/{fields['管理番号']}",
        "fetched_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).isoformat(timespec="seconds"),
    }
    with open(target, "w", encoding="utf-8") as f:
        json.dump(record, f, ensure_ascii=False, indent=2)
    print(f"ok: {work_id} -> {record['management_no']} ({fields.get('作品名', '')})")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_list = sub.add_parser("list")
    p_list.add_argument("--out", required=True)
    p_detail = sub.add_parser("detail")
    p_detail.add_argument("id")
    p_detail.add_argument("--out", required=True)
    args = ap.parse_args()
    if args.cmd == "list":
        cmd_list(args.out)
    else:
        cmd_detail(args.id, args.out)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # 失敗は明示的に返す
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
