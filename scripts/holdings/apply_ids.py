#!/usr/bin/env python3
"""展示データの仮ID・旧IDを正式な ID に置き換える。

- ext: の仮ID: data/holdings/works.json の作品と一致するものを work: の ID に置き換える（Matcher）。
- 派生物（模本・写本・復元模写・写し）の work: ID: data/holdings/derived_ids.json の対応表で
  {所蔵者}:{キー} に置き換える。巻番号つきの旧ID（work:X-1）は volumes で、一括・巻不明の旧ID
  （work:X / work:X-0）は unnumbered の全件に展開する（AGENT.md 4.1 のケースC）。

使い方: python3 scripts/holdings/apply_ids.py [--dry-run]
何度実行しても同じ結果になる（置き換え後のIDは対応表の旧IDに一致しないため再変換されない）。
各スクレイパーの後に実行する。
"""

from __future__ import annotations

import copy
import json
import re
import sys

from common import ROOT, Matcher, load_registry

DERIVED = ROOT / "data" / "holdings" / "derived_ids.json"


def load_derived() -> dict[str, dict]:
    """旧 work: ID → 新 ID の対応表。derived_ids.json（派生物）と ids_part*.json（国宝の本体など）を合わせる。"""
    table: dict[str, dict] = {}
    for f in [DERIVED, *sorted(DERIVED.parent.glob("ids_part*.json"))]:
        if f.exists():
            table.update(json.loads(f.read_text(encoding="utf-8"))["items"])
    return table


def resolve_derived(entity_key: str, table: dict[str, dict]) -> list[str] | None:
    """旧 work: ID を新 ID の一覧にする。対応表に無ければ None。"""
    m = re.fullmatch(r"(work:.+?)(?:-(\d+))?", entity_key)
    if not m:
        return None
    base, num = m.group(1), m.group(2)
    spec = table.get(base)
    if not spec:
        return None
    if num is not None and num in spec.get("volumes", {}):
        return [spec["volumes"][num]]
    if "unnumbered" in spec and (num is None or num == "0"):
        return list(spec["unnumbered"])
    if "id" in spec:
        # 作品に ID が1つだけ。巻の枝番（-1, -0 など）は展示データの volume_or_part に残る
        return [spec["id"]]
    if "volumes" in spec and num is None:
        # 巻ごとの ID があるセットの、巻を指定しない出品。仮の巻番号つき slug は枝番を除いて親にする
        first = next(iter(spec["volumes"].values()))
        base = re.sub(r"-\d+$", "", first) if spec.get("status") == "unverified" else None
        return [base] if base else None
    return None


def base_ids(table: dict[str, dict]) -> dict[str, str]:
    """新 ID → 親 ID（by_base_id のキー）。巻・枝をまとめて引けるようにする。
    公開DBの作品ID「NNNNNN-VVV-SSS」は先頭6桁、確認できていない巻ごとの仮 ID「slug-N」は枝番を除く。"""
    out: dict[str, str] = {}
    for spec in table.values():
        pairs = [(spec["id"], False)] if "id" in spec else []
        pairs += [(v, True) for v in spec.get("volumes", {}).values()]
        pairs += [(v, False) for v in spec.get("unnumbered", [])]
        for new_id, is_vol in pairs:
            holder, _, key = new_id.partition(":")
            base = key
            if re.fullmatch(r"\d{6}-\d{3}-\d{3}", key):
                base = key[:6]
            elif is_vol and spec.get("status") == "unverified":
                base = re.sub(r"-\d+$", "", key)
            out[new_id] = base
    return out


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
    matcher = Matcher(load_registry())
    table = load_derived()
    bases = base_ids(table)
    files = items = 0
    keys: dict[str, list[str]] = {}
    for path in sorted(ROOT.glob("data/*/*exhibitions/*.json")):
        if path.name == "index.json":
            continue
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        changed = False
        new_items: list[dict] = []
        for item in data.get("items", []):
            old = item.get("entity_key") or ""
            derived = resolve_derived(old, table)
            if derived:
                for new_key in derived:
                    new_items.append(retarget(item, new_key, bases))
                keys.setdefault(old, derived)
                items += 1
                changed = True
                continue
            if old in bases and item.get("base_catalog_id") != bases[old]:
                item["base_catalog_id"] = bases[old]  # 付け替え済みの項目の親 ID を直す
                changed = True
            new_items.append(item)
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
