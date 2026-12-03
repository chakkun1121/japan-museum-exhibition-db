#!/usr/bin/env python3
"""皇居三の丸尚蔵館: 公式サイト由来の事実情報を data/shozokan/metadata.json に統合する。

方針:
- 既存の ColBase 由来の値は上書きしない（両方にある項目は ColBase の値を残す）。
  ただし ColBase 側が null / 空文字の項目は公式サイトの値で埋める。
- 公式サイトにしかない項目（時代・年代、世紀、作品名かな、付属品等、関連地、伝来等、備考、最終更新日）は追加する。
- 各 item の sources に出典（colbase / official_site）を入れ、公式側の出典URLを official_source_url に入れる。
- 入力: data/shozokan/official_site_metadata.json（build_official_metadata.py の出力）
"""
import datetime as dt
import json
from pathlib import Path

ROOT = Path("/home/ubuntu/japan-museum-exhibition-db")
COLBASE = ROOT / "data/shozokan/metadata.json"
OFFICIAL = ROOT / "data/shozokan/official_site_metadata.json"

# 公式側の保存キー -> 統合後のキー（ColBase と同名のものは同じキーに入る）
SHARED = {
    "title": "title",
    "sakusha": "sakusha",
    "insuu": "insuu",
    "houryo": "houryo",
    "hinshitu_keijo": "hinshitu_keijo",
    "meibun": "meibun",
    "seisakuchi": "seisakuchi",
    "shutudochi": "shutudochi",
    "bunrui": "bunrui",
    "bunkazai": "bunkazai",
}
OFFICIAL_ONLY = {
    "jidai": "jidai",
    "seiki": "seiki",
    "furigana": "furigana",
    "fuzokuhin": "fuzokuhin",
    "kanren_chi": "kanren_chi",
    "denrai": "denrai",
    "bikou": "bikou",
    "saishu_koushin": "saishu_koushin",
}


def empty(v):
    return v is None or (isinstance(v, str) and v.strip() == "")


def main():
    colbase = json.loads(COLBASE.read_text(encoding="utf-8"))
    official = json.loads(OFFICIAL.read_text(encoding="utf-8"))

    items = colbase["items"]
    for it in items.values():
        it.setdefault("sources", ["colbase"])

    added = filled = 0
    for key, off in official["items"].items():
        ofacts = off["facts"]
        if key in items:
            it = items[key]
            it["sources"] = ["colbase", "official_site"]
            facts = it["facts"]
            for okey, ukey in SHARED.items():
                if empty(facts.get(ukey)) and not empty(ofacts.get(okey)):
                    facts[ukey] = ofacts[okey]
                    filled += 1
        else:
            facts = {}
            for okey, ukey in SHARED.items():
                facts[ukey] = ofacts.get(okey)
            it = {
                "organization_item_key": off["organization_item_key"],
                "sources": ["official_site"],
                "facts": facts,
            }
            items[key] = it
            added += 1
        for okey, ukey in OFFICIAL_ONLY.items():
            if not empty(ofacts.get(okey)):
                it["facts"][ukey] = ofacts[okey]
        it["official_source_url"] = off["source_url"]

    # 旧 ColBase 項目に後から追加されたキーで null のものは残す（スキーマ上の欄を揃えるため）
    colbase["note"] = (
        "ColBase と皇居三の丸尚蔵館公式サイトの事実情報を統合したもの（作品解説文・画像・音声は除外）。"
        "キーは entity_key。sources は出典（colbase / official_site）。"
        "両方ある項目は ColBase の値を優先し、空の項目のみ公式サイトの値で補完する。"
    )
    colbase["official_site_fetched_at"] = official["fetched_at"]
    colbase["items"] = dict(sorted(items.items()))
    COLBASE.write_text(json.dumps(colbase, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "items_total": len(items),
        "added_from_official_only": added,
        "filled_empty_from_official": filled,
        "generated_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).isoformat(timespec="seconds"),
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
