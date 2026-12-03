#!/usr/bin/env python3
"""data/tnm/exhibitions/*.json（スクレイプ結果）から配信用の逆引きJSON（dist/）を生成する。

使い方:
  python3 scripts/build_index.py

出力（AGENT.md 5.3 の形式）:
  dist/by_id/tnm/{normalized_catalog_id}.json   1巻（枝番）単位の展示履歴
  dist/by_base_id/tnm/{base_catalog_id}.json    セット全体の全巻集約履歴
  dist/by_ext/{hash12}.json                     管理番号なし作品（ext:）の展示履歴
  dist/by_alias/{alias_group}.json              mappings/aliases.json による名寄せ統合履歴

- dist/ は毎回作り直す（手動編集禁止・Git管理外）。
- 重複排除: entity_key + venue + start_date + end_date + gallery が同一なら1件にまとめる。
- exhibitions は start_date の降順（新しい展示が先頭）。
依存: 標準ライブラリのみ。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INPUT_DIR = ROOT / "data" / "tnm" / "exhibitions"
ALIASES = ROOT / "mappings" / "aliases.json"
DIST = ROOT / "dist"

INSTITUTION_CODE = "tnm"
VENUE = "東京国立博物館"
REPO_URL = "https://github.com/chakkun1121/japan-museum-exhibition-db"

# dist/ のルートにアクセスされたとき GitHub リポジトリへ転送するページ
REDIRECT_HTML = """<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta http-equiv="refresh" content="0; url={url}">
<link rel="canonical" href="{url}">
<title>museum-exhibition-db</title>
</head>
<body>
<p>このAPIのドキュメントは <a href="{url}">GitHub リポジトリ</a> を参照してください。</p>
<script>location.replace("{url}");</script>
</body>
</html>
"""
JST = dt.timezone(dt.timedelta(hours=9))

# 末尾に巻番号（-数字）が付いた管理番号: A-11871-2 → base=A-11871, volume=2
_VOLUME_TAIL = re.compile(r"^(.*\d)-(\d+)$")


def split_catalog(normalized: str) -> tuple[str, int | None]:
    """正規化済み管理番号を (base_catalog_id, volume_index) に分ける（AGENT.md 4.1）。"""
    m = _VOLUME_TAIL.match(normalized)
    if m:
        return m.group(1), int(m.group(2))
    return normalized, None


def ext_hash12(entity_key: str) -> str:
    return hashlib.sha256(entity_key.encode("utf-8")).hexdigest()[:12]


def load_exhibitions(input_dir: Path) -> list[dict]:
    """スクレイプ結果を 1作品=1レコードの配列にする（展示情報をアイテムに付与）。"""
    records: list[dict] = []
    for path in sorted(input_dir.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        location = data.get("location") or {}
        for item in data.get("items", []):
            entity_key = item.get("entity_key")
            if not entity_key:
                continue
            records.append({
                "source_url": data.get("source"),
                "gallery": location.get("room"),
                "hall": location.get("hall"),
                "default_start_date": data.get("default_start_date"),
                "default_end_date": data.get("default_end_date"),
                "item": item,
                "entity_key": entity_key,
                "catalog_id": item.get("catalog_id"),
            })
    return records


def to_exhibition_entry(rec: dict) -> dict:
    item = rec["item"]
    return {
        "venue": VENUE,
        "gallery": rec["gallery"],
        "hall": rec["hall"],
        "exhibition_title": None,  # スクレイプ対象外（展覧会名は未取得）
        "is_special": None,        # 未判定
        "volume_or_part": None,    # 巻表記の抽出は未実装
        "start_date": item.get("start_date"),
        "end_date": item.get("end_date"),
        "scene_note": None,        # 未抽出
        "raw_note": item.get("raw_note"),
        "source_url": rec["source_url"],
        "entity_key": rec["entity_key"],
    }


def dedupe_and_sort(entries: list[dict]) -> list[dict]:
    seen: set[tuple] = set()
    out: list[dict] = []
    for e in entries:
        key = (e["entity_key"], e["venue"], e["start_date"], e["end_date"], e["gallery"])
        if key in seen:
            continue
        seen.add(key)
        out.append(e)
    # start_date 降順（新しい展示が先頭）。None は最後へ。
    out.sort(key=lambda e: e["start_date"] or "", reverse=True)
    return out


def write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    if not INPUT_DIR.is_dir():
        print(f"input not found: {INPUT_DIR}", file=sys.stderr)
        return 1

    now = dt.datetime.now(JST).isoformat(timespec="seconds")
    records = load_exhibitions(INPUT_DIR)

    # エントリ（展示履歴）を作り、キーごとに振り分ける
    by_id: dict[str, list[dict]] = {}    # normalized_catalog_id -> entries
    by_base: dict[str, list[dict]] = {}  # base_catalog_id -> entries
    by_ext: dict[str, list[dict]] = {}   # entity_key -> entries
    meta: dict[str, dict] = {}           # lookup_key -> title/holder
    base_meta: dict[str, dict] = {}      # base_catalog_id -> 代表 title/holder（最初のレコード）
    entry_by_key: dict[str, list[dict]] = {}  # entity_key -> entries（エイリアス用）

    for rec in records:
        entry = to_exhibition_entry(rec)
        entity_key = rec["entity_key"]
        entry_by_key.setdefault(entity_key, []).append(entry)
        cid = rec["catalog_id"]
        if cid:
            base, vol = split_catalog(cid)
            by_id.setdefault(cid, []).append({**entry, "volume_index": vol})
            by_base.setdefault(base, []).append({**entry, "volume_index": vol})
            base_meta.setdefault(base, {
                "title": rec["item"].get("title"),
                "holder": rec["item"].get("holder"),
            })
            meta.setdefault(f"tnm:{cid}", {
                "title": rec["item"].get("title"),
                "holder": rec["item"].get("holder"),
                "artist": rec["item"].get("artist"),
            })
        else:
            by_ext.setdefault(entity_key, []).append(entry)
            meta.setdefault(entity_key, {
                "title": rec["item"].get("title"),
                "holder": rec["item"].get("holder"),
                "artist": rec["item"].get("artist"),
            })

    # 出力先を作り直す（dist は生成物なので丸ごと置き換える）
    if DIST.exists():
        shutil.rmtree(DIST)

    counts = {"by_id": 0, "by_base_id": 0, "by_ext": 0, "by_alias": 0}

    for cid, entries in by_id.items():
        exhibitions = dedupe_and_sort(entries)
        m = meta[f"tnm:{cid}"]
        write(DIST / "by_id" / INSTITUTION_CODE / f"{cid}.json", {
            "lookup_key": f"tnm:{cid}",
            "alias_group": None,
            "title": m["title"],
            "holder": m["holder"],
            "updated_at": now,
            "exhibitions": exhibitions,
        })
        counts["by_id"] += 1

    for base, entries in by_base.items():
        exhibitions = dedupe_and_sort(entries)
        m = base_meta[base]
        write(DIST / "by_base_id" / INSTITUTION_CODE / f"{base}.json", {
            "lookup_key": f"tnm:{base}",
            "base_catalog_id": base,
            "alias_group": None,
            "title": m["title"],
            "holder": m["holder"],
            "updated_at": now,
            "exhibitions": exhibitions,
        })
        counts["by_base_id"] += 1

    for entity_key, entries in by_ext.items():
        exhibitions = dedupe_and_sort(entries)
        m = meta[entity_key]
        write(DIST / "by_ext" / f"{ext_hash12(entity_key)}.json", {
            "lookup_key": entity_key,
            "alias_group": None,
            "title": m["title"],
            "holder": m["holder"],
            "updated_at": now,
            "exhibitions": exhibitions,
        })
        counts["by_ext"] += 1

    # 名寄せ（任意）: mappings/aliases.json があるときだけ生成
    if ALIASES.exists():
        aliases = json.loads(ALIASES.read_text(encoding="utf-8"))
        for group, spec in aliases.items():
            entries: list[dict] = []
            for key in spec.get("keys", []):
                entries.extend(entry_by_key.get(key, []))
            if not entries:
                continue
            exhibitions = dedupe_and_sort(entries)
            write(DIST / "by_alias" / f"{group}.json", {
                "lookup_key": None,
                "alias_group": group,
                "label": spec.get("label"),
                "keys": spec.get("keys", []),
                "updated_at": now,
                "exhibitions": exhibitions,
            })
            counts["by_alias"] += 1

    # ルートへのアクセスは GitHub リポジトリへ転送（dist/ は毎回作り直すので、ここで書き出す）
    (DIST / "index.html").write_text(REDIRECT_HTML.format(url=REPO_URL), encoding="utf-8")

    print(f"built dist from {len(records)} works: {counts}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
