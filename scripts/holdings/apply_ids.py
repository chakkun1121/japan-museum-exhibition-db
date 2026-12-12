#!/usr/bin/env python3
"""展示データの仮ID（ext:）のうち、data/holdings/works.json の作品と一致するものを正式な ID に置き換える。

使い方: python3 scripts/holdings/apply_ids.py [--dry-run]
何度実行しても同じ結果になる。各スクレイパーの後に実行する。
"""

from __future__ import annotations

import json
import sys

from common import ROOT, Matcher, load_registry


def main() -> int:
    dry = "--dry-run" in sys.argv
    matcher = Matcher(load_registry())
    files = items = 0
    keys: set[str] = set()
    for path in sorted(ROOT.glob("data/*/*exhibitions/*.json")):
        if path.name == "index.json":
            continue
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        changed = False
        for item in data.get("items", []):
            old = item.get("entity_key") or ""
            hit = matcher.resolve(old)
            if not hit:
                continue
            base, vol = hit
            namespace, _, base_id = base.partition(":")
            suffix = "" if vol is None else f"-{vol}"
            item["entity_key"] = base + suffix
            item["base_catalog_id"] = base_id
            item["normalized_catalog_id"] = base_id + suffix
            item["volume_index"] = vol
            if "catalog_id" in item:  # 東博の展示一覧の形式
                item["catalog_id"] = base_id + suffix
            item.pop("entity_key_hash", None)
            keys.add(old)
            items += 1
            changed = True
        if changed:
            files += 1
            if not dry:
                # 元のファイルの書き方（インデント・末尾改行）を保つ
                indent = len(raw.split("\n", 2)[1]) - len(raw.split("\n", 2)[1].lstrip()) if "\n" in raw else None
                text = json.dumps(data, ensure_ascii=False, indent=indent)
                path.write_text(text + ("\n" if raw.endswith("\n") else ""), encoding="utf-8")
    print(f"置き換え: {len(keys)} 種の仮ID、{items} レコード、{files} ファイル" + ("（dry-run）" if dry else ""))
    for k in sorted(keys):
        print(f"  {k} -> {matcher.resolve(k)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
