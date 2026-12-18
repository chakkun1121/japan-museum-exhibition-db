#!/usr/bin/env python3
"""国宝（美術工芸品）と、まほろばコレクションの絵巻の所蔵先を data/holdings/works.json にまとめる。

使い方:
  git clone --depth 1 https://github.com/code4heritage/national-treasures-of-fine-arts {dir}
  python3 scripts/holdings/build_registry.py {dir}

- 読み（データベースに無いもの）は data/holdings/kana_supplement.json、まほろばの一覧は data/holdings/mahoroba.json。

- 国宝の出典は「国指定文化財等データベース」（文化庁）。解説文（description）は取り込まない。
- 国立文化財機構の所蔵品は ColBase の管理番号が一意に決まればそれを使う。
- それ以外は work:{読みのローマ字}。一度割り当てた ID は作り直しても変えない。
"""

from __future__ import annotations

import argparse
import collections
import json
from pathlib import Path

from common import REGISTRY, ROOT, load_registry, slug, title_keys

MUSEUMS = ("tnm", "kyohaku", "narahaku", "kyuhaku", "shozokan")
NICH = "独立行政法人国立文化財機構"
STORAGE = {"東京国立博物館": "tnm", "京都国立博物館": "kyohaku", "奈良国立博物館": "narahaku",
           "九州国立博物館": "kyuhaku"}


def colbase_index() -> dict[str, set[str]]:
    index: dict[str, set[str]] = {}
    for code in MUSEUMS:
        items = json.loads((ROOT / "data" / code / "metadata.json").read_text(encoding="utf-8"))["items"]
        for key, v in items.items():
            if v["facts"].get("bunkazai") in ("国宝", "national-treasure") and not key.startswith("ext:"):
                for t in title_keys(v["facts"].get("title") or ""):
                    index.setdefault(t, set()).add(key)
    return index


def find_colbase(colbase: dict, record: dict, used: dict) -> str | None:
    """保管施設の館の ColBase 番号で、名称が一意に一致するもの。"""
    code = STORAGE.get(record.get("storage_facility"))
    for t in title_keys(record["name"]):
        found = [k for k in colbase.get(t, ()) if not code or k.startswith(code + ":")]
        if len(found) == 1 and found[0] not in used:
            return found[0]
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("kokuho_dir", type=Path)
    args = ap.parse_args()

    records = [json.loads(line) for f in sorted(args.kokuho_dir.glob("data/*.jsonl"))
               for line in f.read_text(encoding="utf-8").splitlines() if line.strip()]
    meta = json.loads((args.kokuho_dir / "meta.json").read_text(encoding="utf-8"))
    readings = json.loads((REGISTRY.parent / "kana_supplement.json").read_text(encoding="utf-8"))
    previous = load_registry()
    kept = {v["designation_id"]: k for k, v in previous.items() if v.get("designation_id")}
    colbase = colbase_index()
    colbase_map = json.loads((REGISTRY.parent / "colbase_map.json").read_text(encoding="utf-8"))

    new: list[tuple[str, dict]] = []  # (ローマ字, 中身)  ID が未定のもの
    items: dict[str, dict] = {}
    for r in sorted(records, key=lambda r: int(r["managed_id"])):
        mid = r["managed_id"]
        reading = readings.get(mid) or {}
        kana = r.get("name_kana") or reading.get("kana")
        v = {
            "title": r["name"],
            "kana": kana,
            "kana_source": "kunishitei" if r.get("name_kana") else reading.get("confidence"),
            "holder": r.get("owner"),
            "storage": r.get("storage_facility"),
            "designation": "national-treasure",
            "quantity": r.get("quantity"),
            "designation_id": f"201/{mid}",
            "source_url": r["url"],
        }
        key = kept.get(v["designation_id"])
        if not key and r.get("owner") == NICH:
            key = colbase_map.get(mid) or find_colbase(colbase, r, items)
        if key:
            items[key] = v
        elif kana:
            new.append((slug(kana), v))
        else:
            print(f"読みがないので未登録: {mid} {r['name']}")

    for m in json.loads((REGISTRY.parent / "mahoroba.json").read_text(encoding="utf-8")):
        v = {
            "title": m["title"], "kana": m.get("kana"),
            "kana_source": "source" if m.get("kana_source") else ("inferred" if m.get("kana") else None),
            "holder": m.get("holder"),
            "storage": m.get("deposit"), "original": m.get("original"),
            "quantity": f"{m['volumes']}巻" if m.get("volumes") else None,
            "holder_confirmed": m.get("holder_confirmed"),
            "collection": "まほろばコレクション", "source_url": m.get("url"),
        }
        same = next((k for k, x in items.items()
                     if set(title_keys(x["title"])) & set(title_keys(m["title"]))
                     and m.get("holder") and m["holder"] in (x.get("holder") or "")), None)
        if same:
            items[same]["collection"] = v["collection"]
        elif m.get("kana"):  # 模本・原本か不明のものも、所蔵先と読みから work: を付ける
            new.append((slug(m["kana"]), v))
        else:  # 読みが無いものだけ仮ID（AGENT.md 4.2）
            items[f"ext:{m.get('holder') or '所蔵者不明'}:{m['title']}:作者不詳:0"] = v

    # 手動で登録する作品（模本など、国宝一覧・まほろばに無いもの）。ID は指定どおりに固定する
    for key, v in json.loads((REGISTRY.parent / "manual_works.json").read_text(encoding="utf-8")).items():
        items[key] = v

    count = collections.Counter(s for s, _ in new)
    for s, v in new:
        key = f"work:{s}"
        if count[s] > 1 or key in items:  # 同じ読みは指定の管理番号で区別する
            # 巻番号（-数字）と紛れないよう _ でつなぐ
            key = f"work:{s}_{int(v['designation_id'].split('/')[1]) if v.get('designation_id') else 'm'}"
        items[key] = v

    REGISTRY.parent.mkdir(parents=True, exist_ok=True)
    REGISTRY.write_text(json.dumps({
        "note": "国宝（美術工芸品）とまほろばコレクション掲載絵巻の所蔵先。事実情報のみ。"
                "国宝の出典：「国指定文化財等データベース」（文化庁）"
                f"（https://kunishitei.bunka.go.jp/）（{meta['source']['accessed_date']} に利用）を加工して作成",
        "items": {k: {a: b for a, b in v.items() if b is not None} for k, v in sorted(items.items())},
    }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    kinds = collections.Counter(k.split(":")[0] for k in items)
    print(f"登録 {len(items)} 件: {dict(kinds)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
