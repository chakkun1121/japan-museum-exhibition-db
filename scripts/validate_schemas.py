#!/usr/bin/env python3
"""data/ 以下を形式ごとのスキーマで検証する（違反があれば終了コード 1）。

- data/tnm/exhibitions/*.json … schemas/tnm_legacy_exhibition.schema.json（旧形式）
- それ以外の data/*/exhibitions/*.json, data/*/special_exhibitions/*.json … schemas/raw_exhibition.schema.json
"""
import glob
import json
import sys
from pathlib import Path

import jsonschema

ROOT = Path(__file__).resolve().parent.parent


def validator(name):
    return jsonschema.Draft202012Validator(json.loads((ROOT / "schemas" / name).read_text()))


def main() -> int:
    raw = validator("raw_exhibition.schema.json")
    legacy = validator("tnm_legacy_exhibition.schema.json")
    bad = 0
    for f in sorted(glob.glob(str(ROOT / "data/*/exhibitions/*.json")) + glob.glob(str(ROOT / "data/*/special_exhibitions/*.json"))):
        p = Path(f)
        if p.name == "index.json":  # 一覧用。展覧会ファイルではない
            continue
        v = legacy if p.parent.parent.name == "tnm" and p.parent.name == "exhibitions" else raw
        errs = list(v.iter_errors(json.loads(p.read_text())))
        if errs:
            bad += 1
            e = errs[0]
            print(f"{p.relative_to(ROOT)}: {e.message[:120]} ({'/'.join(map(str, e.absolute_path))})")
    print(f"違反 {bad} 件", file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
