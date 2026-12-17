#!/usr/bin/env python3
"""紐解く絵巻物（emakimono）のキーと work: の対応（mappings/site_keys.json）に足す候補を表示する。

使い方: python3 scripts/holdings/suggest_site_keys.py [emakimono のパス]
既定のパスは /home/ubuntu/emakimono。ファイルは書き換えない（候補の表示だけ）。

サイト側: src/content/emakimono/*.md の versions の id / holderId と、
src/content/museum/{holderId}.md の name（所蔵先の表示名）。
候補の作り方:
- キーは「{holderId}/{版の id}」と「{holderId}/{作品の id（ファイル名）}」の2通り（build_index.py が両方引く）。
- 所蔵先名の holder_key が works.json の holder・storage と一致し、題名（title_keys）が重なるものを候補にする。
  題名の一致は緩い（「絵巻」「絵詞」を落として比べる）ので、採用前に必ず確認する。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import yaml

from common import ROOT, holder_key, load_registry, title_keys

SITE_KEYS = ROOT / "mappings" / "site_keys.json"
DEFAULT_EMAKIMONO = Path("/home/ubuntu/emakimono")


def frontmatter(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        return {}
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)  # 行頭の --- だけを区切りにする（値の中の [1---] などに惑わされない）
    head = m.group(1) if m else ""
    try:
        return yaml.safe_load(head) or {}
    except yaml.YAMLError as e:  # 壊れた md は警告して飛ばす（emakimono 側の修正が必要）
        print(f"警告: frontmatter を読めない（飛ばす）: {path}: {type(e).__name__}", file=sys.stderr)
        return {}


def main() -> int:
    emakimono = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_EMAKIMONO
    content = emakimono / "src" / "content"
    if not (content / "emakimono").is_dir():
        print(f"emakimono の内容が見つからない: {content}", file=sys.stderr)
        return 1

    site_keys = json.loads(SITE_KEYS.read_text(encoding="utf-8"))
    registered = {k for k in site_keys if not k.startswith("_")}
    registry = load_registry()

    names = {p.stem: str(frontmatter(p).get("name") or p.stem)
             for p in (content / "museum").glob("*.md")}

    # 所蔵先（holder・storage）の holder_key → 作品 ID の一覧
    by_holder: dict[str, list[str]] = {}
    for key, v in registry.items():
        for h in {holder_key(x) for x in (v.get("holder"), v.get("storage")) if x}:
            by_holder.setdefault(h, []).append(key)

    pending = unmatched = 0
    for path in sorted((content / "emakimono").glob("*.md")):
        work_id = path.stem
        meta = frontmatter(path)
        title = str(meta.get("title") or work_id)
        for ver in meta.get("versions") or []:
            holders = ver.get("holderId")
            for holder_id in (holders if isinstance(holders, list) else [holders]):
                ver_id = str(ver.get("id") or "")
                if not holder_id or not ver_id:
                    continue
                if any(c in registered for c in (f"{holder_id}/{ver_id}", f"{holder_id}/{work_id}")):
                    continue
                pending += 1
                museum = names.get(str(holder_id), "")
                hits = find(museum, title, str(ver.get("title") or ""), by_holder, registry)
                if not hits:
                    unmatched += 1
                    continue
                print(f"{holder_id}/{ver_id}  （作品: {work_id} / {title} / 版: {ver.get('title') or ''}）")
                print(f"    所蔵先: {museum or '(museum/' + str(holder_id) + '.md なし)'}")
                for key in hits:
                    print(f"    候補: {key}  「{registry[key]['title']}」")
    print(f"\n未登録のキー: {pending} 件（site_keys.json に既にあるものは除外）。"
          f"works.json に一致する作品が無いもの: {unmatched} 件（表示省略）")
    return 0


_COPY = re.compile(r"模(?!様)|写本")  # 模本・模写・（模）・写本。「源氏香模様」は除く


def find(museum: str, work_title: str, ver_title: str, by_holder: dict, registry: dict) -> list[str]:
    """模本・写本は模本・写本どうしだけ候補にする（原本の ID に結び付けない。common.Matcher と同じ方針）。"""
    if not museum:
        return []
    copy = bool(_COPY.search(ver_title)) or bool(_COPY.search(work_title))
    tks = set(title_keys(work_title)) | set(title_keys(ver_title))
    out = []
    for key in by_holder.get(holder_key(museum), []):
        main = re.split(r"[〈（(【]", registry[key]["title"], maxsplit=1)[0]  # 併記の括弧の中は見ない
        if bool(_COPY.search(main)) != copy:
            continue
        if tks & set(title_keys(registry[key]["title"])):
            out.append(key)
    return out


if __name__ == "__main__":
    raise SystemExit(main())
