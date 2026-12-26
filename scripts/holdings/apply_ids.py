#!/usr/bin/env python3
"""展示データの仮ID・旧IDを正式な ID に置き換える。

- ext: の仮ID: data/holdings/{所蔵者}.json の作品と、所蔵者・題名が一意に一致するものを、その作品の
  ID（{所蔵者}:{キー}）に置き換える（Matcher）。巻の番号は各作品の volumes から引く。巻が特定できない
  複数巻の作品（unnumbered）は全件に展開する（AGENT.md 4.1 のケースC）。
- 付け替え済みの項目は、親 ID（base_catalog_id）だけを登録に合わせて直す。

使い方: python3 scripts/holdings/apply_ids.py [--dry-run]
何度実行しても同じ結果になる（置き換え後の ID は ext: ではないので再変換されない）。
各スクレイパーの後に実行する。
"""

from __future__ import annotations

import copy
import json
import re
import sys

from common import ROOT, Matcher, ambiguity_keys, base_ids, load_registry, new_ids


def retarget(item: dict, new_key: str, bases: dict[str, str]) -> dict:
    """新 ID の item を作る（一括展開のため複製もする）。巻番号は持たない（キーに巻を含む）。"""
    out = copy.deepcopy(item)
    base_id = new_key.partition(":")[2]
    out["entity_key"] = new_key
    out["base_catalog_id"] = bases.get(new_key, base_id)
    out["normalized_catalog_id"] = base_id
    out["volume_index"] = None
    out.pop("entity_key_hash", None)
    return out


def main() -> int:
    dry = "--dry-run" in sys.argv
    registry = load_registry()
    paths = sorted(ROOT.glob("data/*/*exhibitions/*.json"))
    records = []
    for path in paths:
        if path.name == "index.json":
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            records.extend(item for item in data.get("items", []) if isinstance(item, dict))
    matcher = Matcher(registry, ambiguity_keys(records))
    bases = base_ids(registry)
    files = items = 0
    keys: dict[str, list[str]] = {}
    for path in paths:
        if path.name == "index.json":
            continue
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        changed = False
        new_items: list[dict] = []
        for item in data.get("items", []):
            old = item.get("entity_key") or ""
            if old in bases and item.get("base_catalog_id") != bases[old]:
                item["base_catalog_id"] = bases[old]  # 付け替え済みの項目の親 ID を直す
                changed = True
            new_items.append(item)
            hit = matcher.resolve(old, item)
            if not hit:
                continue
            base, vol = hit
            ids = new_ids(base, registry[base], vol)
            if not ids:
                continue
            if any(k in registry[base] for k in ("id", "volumes", "unnumbered")):
                new_items.pop()  # 元の項目を、新 ID の項目（複数なら全件）に置き換える
                new_items.extend(retarget(item, new_id, bases) for new_id in ids)
                keys.setdefault(old, ids)
                items += 1
                changed = True
                continue
            namespace, _, base_id = base.partition(":")
            suffix = "" if vol is None else f"-{vol}"
            item["entity_key"] = base + suffix
            item["base_catalog_id"] = base_id
            item["normalized_catalog_id"] = base_id + suffix
            item["volume_index"] = vol
            if "catalog_id" in item:  # 東博の展示一覧の形式
                item["catalog_id"] = base_id + suffix
            item.pop("entity_key_hash", None)
            keys.setdefault(old, [item["entity_key"]])
            items += 1
            changed = True
        if changed:
            files += 1
            if not dry:
                data["items"] = new_items
                # 元のファイルの書き方（インデント・末尾改行）を保つ
                indent = len(raw.split("\n", 2)[1]) - len(raw.split("\n", 2)[1].lstrip()) if "\n" in raw else None
                text = json.dumps(data, ensure_ascii=False, indent=indent)
                path.write_text(text + ("\n" if raw.endswith("\n") else ""), encoding="utf-8")
    print(f"置き換え: {len(keys)} 種のID、{items} レコード、{files} ファイル" + ("（dry-run）" if dry else ""))
    for k in sorted(keys):
        print(f"  {k} -> {keys[k]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
