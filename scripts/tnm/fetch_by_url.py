#!/usr/bin/env python3
"""展示ページのURLを渡して、作品リストJSONを取得・保存する。

  python3 fetch_by_url.py "https://www.tnm.jp/modules/r_exhibition/index.php?controller=item&id=8445"
  python3 fetch_by_url.py URL1 URL2 --outdir DIR

URLに controller=item&id=N が無いものはエラーにする。
指定されたURLは再取得して上書きする（スキップ判定はしない）。
"""

import argparse
import re
import sys
from pathlib import Path

from tnm_core import DEFAULT_OUTDIR, build_exhibition, fetch, is_missing_page, item_url, write_json


def item_id_from_url(url: str) -> int:
    m = re.search(r"controller=item(?:&amp;|&)id=(\d+)", url)
    if not m:
        raise SystemExit(f"展示ページのURLではありません: {url}")
    return int(m.group(1))


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("urls", nargs="+")
    p.add_argument("--outdir", type=Path, default=DEFAULT_OUTDIR)
    args = p.parse_args(argv)
    for url in args.urls:
        i = item_id_from_url(url)
        page = fetch(item_url(i))
        if is_missing_page(page):
            print(f"missing {i}", file=sys.stderr)
            continue
        data = build_exhibition(i, page)
        if not data["items"]:
            print(f"no works {i}", file=sys.stderr)
            continue
        write_json(data, args.outdir / f"{i}.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
