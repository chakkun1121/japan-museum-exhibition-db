#!/usr/bin/env python3
"""data/ 配下の展示データから配信用の逆引きJSON（dist/）を生成する。

入力は data/*/exhibitions/ と data/*/special_exhibitions/ を自動で拾う（館を足しても登録は不要）。
data/tnm/exhibitions/ だけは東博の展示一覧の旧形式として読む。

使い方:
  python3 scripts/build_index.py

出力（AGENT.md 5.3 の形式）:
  dist/by_id/{機関コード}/{normalized_catalog_id}.json   1巻（枝番）単位の展示履歴
  dist/by_base_id/{機関コード}/{base_catalog_id}.json    セット全体の全巻集約履歴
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
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INPUT_DIR = ROOT / "data" / "tnm" / "exhibitions"
HOLDINGS_DIR = ROOT / "data" / "holdings"  # 所蔵者ごとの作品（{所蔵者}.json）と所蔵者のメタデータ（_holders.json）
# ColBase などの作品メタデータ（data/{機関コード}/metadata.json）がある機関と、その名前
INSTITUTIONS = {
    "tnm": "東京国立博物館", "kyohaku": "京都国立博物館", "narahaku": "奈良国立博物館",
    "kyuhaku": "九州国立博物館", "shozokan": "皇居三の丸尚蔵館", "nabunken": "奈良文化財研究所",
    "tobunken": "東京文化財研究所",
}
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
            # 管理番号のない原本は所蔵先データの ID（work:...）に置き換え済み
            namespace = entity_key.partition(":")[0]
            records.append({
                "institution": None if namespace == "ext" else namespace,
                "base_catalog_id": item.get("base_catalog_id") if namespace == "work" else None,
                "volume_index": item.get("volume_index"),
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


def standard_dirs() -> list[Path]:
    """AGENT.md 5.1 の標準形式（1展覧会・会期=1ファイル）のディレクトリを data/ から探す。"""
    found = [*ROOT.glob("data/*/exhibitions"), *ROOT.glob("data/*/special_exhibitions")]
    # 同じ作品の代表 title/holder は最初のレコードから取るので、東博を先に読む
    return sorted((d for d in found if d.is_dir() and d != INPUT_DIR),
                  key=lambda d: (d.parent.name != INSTITUTION_CODE, d))


def load_special_exhibitions(input_dir: Path, use_item_ids: bool = False) -> list[dict]:
    """標準形式（1展覧会・会期=1ファイル、東博特別展・他館）を読む。中止された展覧会は展示履歴に含めない。

    use_item_ids: 記録側の base_catalog_id / volume_index を使う（奈良博の ColBase 番号 645-0 は
    単巻なので volume=None にしたい）。東博特別展は記録側の値に揺れがあるため従来どおり番号から分割する。
    """
    records: list[dict] = []
    for path in sorted(input_dir.glob("*.json")):
        if path.name == "index.json":
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("status") == "cancelled":
            continue
        items = data.get("items", [])
        if items and not any(item.get("entity_key") for item in items):
            # 形式の違うファイルを黙って落とさない
            raise ValueError(f"{path}: entity_key を持つ作品がありません（AGENT.md 5.1 の形式ではない）")
        for item in items:
            entity_key = item.get("entity_key")
            if not entity_key:
                continue
            # 管理番号があるキーは `{機関コード}:{番号}`、ないものは `ext:...`
            institution, _, catalog_id = entity_key.partition(":")
            records.append({
                "venue": data.get("venue"),
                "exhibition_title": data.get("exhibition_title"),
                "is_special": data.get("is_special"),
                "volume_or_part": item.get("volume_or_part"),
                "scene_note": item.get("scene_note"),
                "source_url": data.get("source_url"),
                "gallery": item.get("gallery"),
                "hall": None,
                "item": item,
                "entity_key": entity_key,
                "institution": None if institution == "ext" else institution,
                "catalog_id": None if institution == "ext" else catalog_id,
                # 東博の管理番号（A-12353 など、先頭が大文字の英字）以外の ID（所蔵者:キー形式）は、記録側の親 ID を使う
                "base_catalog_id": (item.get("base_catalog_id")
                                    if use_item_ids or institution == "work"
                                    or institution != INSTITUTION_CODE
                                    or not re.match(r"[A-Z]", catalog_id or "") else None),
                "volume_index": item.get("volume_index"),
            })
    return records


def to_exhibition_entry(rec: dict) -> dict:
    item = rec["item"]
    return {
        "venue": rec.get("venue") or VENUE,
        "gallery": rec["gallery"],
        "hall": rec["hall"],
        # 以下4項目と scene_note は特別展のみ値が入る（常設の展示一覧からは未抽出）
        "exhibition_title": rec.get("exhibition_title"),
        "is_special": rec.get("is_special"),
        "volume_or_part": rec.get("volume_or_part"),
        "start_date": item.get("start_date"),
        "end_date": item.get("end_date"),
        "scene_note": rec.get("scene_note"),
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


def write_holders(registry: dict[str, dict], bases: dict[str, str], now: str) -> None:
    """dist/holders/{所蔵者}.json（その所蔵者の作品の一覧）と dist/holders/index.json を作る。
    利用側が、所蔵者ごとの一覧から作品を探して ID を得るための入口（検索は利用側で行う）。"""
    meta = json.loads((HOLDINGS_DIR / "_holders.json").read_text(encoding="utf-8"))["holders"]
    out: dict[str, list[dict]] = {}
    for key, w in registry.items():
        holder, _, cid = key.partition(":")
        ids = ([w["id"]] if "id" in w else []) + list(w.get("volumes", {}).values()) + list(w.get("unnumbered", []))
        if not ids:  # ColBase などの管理番号の項目は、各館の metadata.json の作品に重ねる
            continue
        base = bases.get(ids[0], ids[0].partition(":")[2])
        entry = {"id": key, "lookup": f"by_base_id/{ids[0].partition(':')[0]}/{base}.json", "ids": ids}
        entry.update({k: v for k, v in w.items() if k not in ("id", "volumes", "unnumbered", "key") and v is not None})
        out.setdefault(holder, []).append(entry)
    index = []
    for inst, name in INSTITUTIONS.items():
        path = ROOT / "data" / inst / "metadata.json"
        if not path.exists():
            continue
        extra = {k.partition(":")[2]: v for k, v in registry.items() if k.startswith(inst + ":")}
        works = []
        for v in json.loads(path.read_text(encoding="utf-8"))["items"].values():
            ck = v["organization_item_key"]
            e = {"id": f"{inst}:{ck}", "lookup": f"by_base_id/{inst}/{ck}.json"}
            e.update({k: x for k, x in v["facts"].items() if x is not None})
            e.update({k: x for k, x in extra.get(ck, {}).items() if k in ("kana", "designation", "designation_id", "source_url")})
            works.append(e)
        out[inst] = works
        meta.setdefault(inst, {})["name"] = name
    for holder, works in sorted(out.items()):
        info = {k: v for k, v in meta.get(holder, {}).items() if k != "works"}
        write(DIST / "holders" / f"{holder}.json", {"holder": holder, **info, "updated_at": now,
                                                  "works": sorted(works, key=lambda x: x["id"])})
        index.append({"id": holder, **info, "works": len(works), "path": f"holders/{holder}.json"})
    write(DIST / "holders" / "index.json", {"updated_at": now, "holders": index})


def write_search(rows: list[list]) -> None:
    """dist/search.json: 作品名から引くための一覧（MCP サーバーなどが使う）。大きいので詰めて書く。"""
    (DIST / "search.json").write_text(json.dumps(
        {"columns": ["path", "title", "holder", "artist", "kana", "exhibitions"], "works": rows},
        ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    write_search_lines(rows)


def fold(s: str | None) -> str:
    """表記の揺れをそろえる。mcp_server/server.py と worker/src/index.js の fold と同じ規則にする。"""
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = re.sub(r"[\s・･,、。「」『』()\[\]〈〉【】\-]", "", s)
    return "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in s)


def write_search_lines(rows: list[list]) -> None:
    """dist/search.tsv: HTTP 版 MCP サーバー（worker/）用。1行 = 照合用の題名・照合用の全項目・行の JSON。

    Worker は CPU 時間が短いので、全体を解析せずバイト列のまま探す。展示の多い順に並べておく。
    """
    with (DIST / "search.tsv").open("w", encoding="utf-8", newline="\n") as f:
        f.write("\n")
        for r in sorted(rows, key=lambda r: -r[5]):  # 同数は元の順（stdio 版と同じ）
            f.write("\t".join([fold(r[1]), fold("".join(x or "" for x in r[1:5])),
                               json.dumps(r, ensure_ascii=False, separators=(",", ":"))]) + "\n")


def main() -> int:
    if not INPUT_DIR.is_dir():
        print(f"input not found: {INPUT_DIR}", file=sys.stderr)
        return 1

    now = dt.datetime.now(JST).isoformat(timespec="seconds")
    records = load_exhibitions(INPUT_DIR)
    for d in standard_dirs():
        # 東博の特別展は記録側の巻番号に揺れがあるため、管理番号から分割する
        records += load_special_exhibitions(d, use_item_ids=d.parent.name != INSTITUTION_CODE)

    # エントリ（展示履歴）を作り、キーごとに振り分ける
    by_id: dict[tuple[str, str], list[dict]] = {}    # (機関, normalized_catalog_id) -> entries
    by_base: dict[tuple[str, str], list[dict]] = {}  # (機関, base_catalog_id) -> entries
    by_ext: dict[str, list[dict]] = {}   # entity_key -> entries
    meta: dict[str, dict] = {}           # lookup_key -> title/holder
    base_meta: dict[tuple[str, str], dict] = {}  # (機関, base_catalog_id) -> 代表 title/holder（最初のレコード）
    entry_by_key: dict[str, list[dict]] = {}  # entity_key -> entries（エイリアス用）

    for rec in records:
        entry = to_exhibition_entry(rec)
        entity_key = rec["entity_key"]
        entry_by_key.setdefault(entity_key, []).append(entry)
        cid = rec["catalog_id"]
        if cid:
            inst = rec.get("institution") or INSTITUTION_CODE
            base, vol = split_catalog(cid)
            if rec.get("base_catalog_id"):
                base, vol = rec["base_catalog_id"], rec.get("volume_index")
            by_id.setdefault((inst, cid), []).append({**entry, "volume_index": vol})
            by_base.setdefault((inst, base), []).append({**entry, "volume_index": vol})
            base_meta.setdefault((inst, base), {
                "title": rec["item"].get("title"),
                "holder": rec["item"].get("holder"),
            })
            meta.setdefault(f"{inst}:{cid}", {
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

    # 所蔵先データの作品は、展示履歴がまだなくても引けるようにする
    sys.path.insert(0, str(ROOT / "scripts" / "holdings"))
    from common import base_ids, load_registry  # noqa: E402

    registry = load_registry()
    bases = base_ids(registry)
    for key, work in registry.items():
        info = {"title": work.get("title"), "holder": work.get("holder"), "artist": None}
        ids = ([work["id"]] if "id" in work else []) + list(work.get("volumes", {}).values()) \
            + list(work.get("unnumbered", [])) or [key]
        for new_id in ids:
            inst, _, cid = new_id.partition(":")
            base = bases.get(new_id, cid)
            by_id.setdefault((inst, cid), [])
            by_base.setdefault((inst, base), [])
            for m in (meta.setdefault(new_id, dict(info)), base_meta.setdefault((inst, base), dict(info))):
                m["holder"] = m["holder"] or info["holder"]  # 展示データに所蔵者がなければ補う

    # 出力先を作り直す（dist は生成物なので丸ごと置き換える）
    if DIST.exists():
        shutil.rmtree(DIST)

    counts = {"by_id": 0, "by_base_id": 0, "by_ext": 0, "by_alias": 0}
    search: list[list] = []
    kana = {}  # (機関, base_catalog_id) -> 読み
    for key, work in registry.items():
        ids = ([work["id"]] if "id" in work else []) + list(work.get("volumes", {}).values()) \
            + list(work.get("unnumbered", [])) or [key]
        for new_id in ids:
            inst, _, cid = new_id.partition(":")
            kana[(inst, bases.get(new_id, cid))] = work.get("kana")

    for (inst, cid), entries in by_id.items():
        exhibitions = dedupe_and_sort(entries)
        m = meta[f"{inst}:{cid}"]
        write(DIST / "by_id" / inst / f"{cid}.json", {
            "lookup_key": f"{inst}:{cid}",
            "alias_group": None,
            "title": m["title"],
            "holder": m["holder"],
            "updated_at": now,
            "exhibitions": exhibitions,
        })
        counts["by_id"] += 1

    for (inst, base), entries in by_base.items():
        exhibitions = dedupe_and_sort(entries)
        m = base_meta[(inst, base)]
        write(DIST / "by_base_id" / inst / f"{base}.json", {
            "lookup_key": f"{inst}:{base}",
            "base_catalog_id": base,
            "alias_group": None,
            "title": m["title"],
            "holder": m["holder"],
            "updated_at": now,
            "exhibitions": exhibitions,
        })
        counts["by_base_id"] += 1
        artist = next((meta[k]["artist"] for k in (f"{inst}:{base}", f"{inst}:{base}-1")
                       if meta.get(k, {}).get("artist")), None)
        search.append([f"by_base_id/{inst}/{base}.json", m["title"], m["holder"], artist,
                       kana.get((inst, base)), len(exhibitions)])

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
        search.append([f"by_ext/{ext_hash12(entity_key)}.json", m["title"], m["holder"], m["artist"],
                       None, len(exhibitions)])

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

    write_holders(registry, bases, now)
    write_search(search)

    # ルートへのアクセスは GitHub リポジトリへ転送（dist/ は毎回作り直すので、ここで書き出す）
    (DIST / "index.html").write_text(REDIRECT_HTML.format(url=REPO_URL), encoding="utf-8")
    # AI 向けの案内（static/llms.txt）をそのまま配る
    shutil.copyfile(ROOT / "static" / "llms.txt", DIST / "llms.txt")

    print(f"built dist from {len(records)} works: {counts}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
