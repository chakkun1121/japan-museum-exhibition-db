#!/usr/bin/env python3
"""fetch_official.py で取得した詳細表JSON群から data/shozokan/official_site_metadata.json を作る。

入力: --src DIR（fetch_official.py の --out と同じ。DIR/detail/*.json を読む）
出力: data/shozokan/official_site_metadata.json（事実情報のみ。解説文・画像は含まない）
"""
import argparse
import datetime as dt
import glob
import json
import os

# 公式サイトの詳細表ラベル -> 保存キー。ここに無いラベル（キーワード、検索カテゴリ、パーマリンク）は保存しない。
LABEL_MAP = {
    "作品名": "title",
    "ふりがな": "furigana",
    "作者": "sakusha",
    "時代・年代": "jidai",
    "世紀": "seiki",
    "員数": "insuu",
    "寸法": "houryo",
    "材質・技法": "hinshitu_keijo",
    "銘文等": "meibun",
    "付属品等": "fuzokuhin",
    "制作地": "seisakuchi",
    "出土地": "shutudochi",
    "関連地": "kanren_chi",
    "伝来等": "denrai",
    "分類": "bunrui",
    "文化財指定": "bunkazai",
    "備考": "bikou",
    "最終更新日": "saishu_koushin",
}
REQUIRED_LABELS = ("管理番号", "作品名")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--dst", default="/home/ubuntu/japan-museum-exhibition-db/data/shozokan/official_site_metadata.json")
    args = ap.parse_args()

    items = {}
    problems = []
    for path in sorted(glob.glob(os.path.join(args.src, "detail", "*.json"))):
        with open(path, encoding="utf-8") as f:
            rec = json.load(f)
        fields = rec["fields"]
        for label in REQUIRED_LABELS:
            if not fields.get(label):
                problems.append(f"{path}: {label} missing")
        mgmt = rec["management_no"]
        if not mgmt.startswith("SZK"):
            problems.append(f"{path}: unexpected management_no {mgmt}")
        key = f"shozokan:{mgmt}"
        if key in items:
            problems.append(f"duplicate key {key} ({path})")
            continue
        facts = {}
        for label, out_key in LABEL_MAP.items():
            v = fields.get(label, "")
            facts[out_key] = v if v else None
        items[key] = {
            "site_id": rec["site_id"],
            "organization_item_key": mgmt,
            "source_url": rec["source_url"],
            "facts": facts,
        }

    if problems:
        raise SystemExit("validation problems:\n" + "\n".join(problems))

    out = {
        "note": "皇居三の丸尚蔵館 公式収蔵品サイトの詳細表（事実情報のみ）。作品解説文・画像は保存しない（AGENT.md 2.1）。キーは entity_key（shozokan:{管理番号}）。",
        "fetched_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).isoformat(timespec="seconds"),
        "count": len(items),
        "items": dict(sorted(items.items())),
    }
    os.makedirs(os.path.dirname(args.dst), exist_ok=True)
    with open(args.dst, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"wrote {len(items)} items -> {args.dst}")


if __name__ == "__main__":
    main()
