#!/usr/bin/env python3
"""展示IDの一覧（直接指定 or ファイル）から、未取得のものだけ取得する。

  python3 fetch_from_list.py --ids 8001 8002 8003
  python3 fetch_from_list.py --ids-file ids.txt

スキップ判定は tnm_core.fetch_ids を参照（scan_status.json があればそれ、
無ければ {id}.json の有無）。--force で記録・ファイルを無視して取り直す。
"""

import argparse
import sys
from pathlib import Path

from tnm_core import DEFAULT_OUTDIR, DEFAULT_STATUS, fetch_ids


def read_ids(path: Path) -> list[int]:
    ids = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            ids.append(int(line))
    return ids


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--ids", type=int, nargs="+")
    g.add_argument("--ids-file", type=Path)
    p.add_argument("--outdir", type=Path, default=DEFAULT_OUTDIR)
    p.add_argument("--status", type=Path, default=DEFAULT_STATUS)
    p.add_argument("--force", action="store_true")
    args = p.parse_args(argv)
    ids = args.ids if args.ids else read_ids(args.ids_file)
    counts = fetch_ids(ids, args.outdir, args.status, args.force)
    print(f"done: {counts}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
