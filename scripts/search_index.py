"""HTTP 版（worker/）用の分割した検索索引と、大きい履歴のページ分割を dist/ に書く。

Cloudflare Workers の無料枠は CPU 時間が短いので、Worker が小さいファイルだけを読めばよい形にする。

  dist/search/meta.json       版・分割数・大きい履歴の一覧
  dist/search/gram/{n}.json   1文字・2文字ごとの出現作品番号（前の番号との差を36進で並べる）
  dist/search/rows/{n}.json   作品の行（番号順 = 展示の多い順）
  dist/pages/{path}/{n}.json  大きい履歴を分割したもの

fold と shard_of は worker/src/index.js と同じ規則にする。
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from pathlib import Path

SHARDS = 1024        # gram/ のファイル数
CHUNK = 256          # rows/ 1ファイルの行数
PAGE = 200           # pages/ 1ファイルの展示件数
LARGE_BYTES = 150_000


def fold(s: str | None) -> str:
    """表記の揺れをそろえる（全角半角、空白と記号、カタカナ→ひらがな）。"""
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = re.sub(r"[\s・･,、。「」『』()\[\]〈〉【】\-]", "", s)
    return "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in s)


def shard_of(gram: str) -> int:
    h = 0x811C9DC5  # FNV-1a（コードポイント単位）
    for c in gram:
        h = ((h ^ ord(c)) * 0x01000193) & 0xFFFFFFFF
    return h % SHARDS


def base36(n: int) -> str:
    s = ""
    while True:
        n, r = divmod(n, 36)
        s = "0123456789abcdefghijklmnopqrstuvwxyz"[r] + s
        if not n:
            return s


def dump(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def paginate(dist: Path) -> dict[str, int]:
    large = {}
    for kind in ("by_id", "by_base_id", "by_ext"):
        for f in (dist / kind).rglob("*.json"):
            if f.stat().st_size <= LARGE_BYTES:
                continue
            data = json.loads(f.read_text(encoding="utf-8"))
            path = f.relative_to(dist).as_posix()
            items = data["exhibitions"]
            large[path] = len(items)
            for n in range(0, len(items), PAGE):
                dump(dist / "pages" / path.removesuffix(".json") / f"{n // PAGE}.json",
                     {"title": data.get("title"), "holder": data.get("holder"), "exhibitions": items[n:n + PAGE]})
    return large


def write_index(dist: Path, rows: list[list]) -> None:
    """rows は [path, title, holder, artist, kana, 展示件数]。"""
    rows = sorted(rows, key=lambda r: -r[5])  # 同数は元の順（stdio 版と同じ）
    version = hashlib.sha1(json.dumps(rows, ensure_ascii=False).encode()).hexdigest()[:10]
    postings: dict[str, list[int]] = {}
    lines = []
    for i, r in enumerate(rows):
        title = fold(r[1])
        text = fold("".join(x or "" for x in r[1:5]))
        lines.append([title, text, r])
        grams = set(text) | {text[j:j + 2] for j in range(len(text) - 1)}
        if title:
            grams |= {"=" + title, "^" + title[:1], "^" + title[:2]}
        for g in grams:
            postings.setdefault(g, []).append(i)

    shards: list[dict[str, str]] = [{} for _ in range(SHARDS)]
    for g, ids in postings.items():
        shards[shard_of(g)][g] = " ".join(base36(b - a) for a, b in zip([0] + ids, ids))
    for n, grams in enumerate(shards):
        dump(dist / "search" / "gram" / f"{n}.json", {"v": version, "g": grams})
    for n in range(0, len(lines), CHUNK):
        dump(dist / "search" / "rows" / f"{n // CHUNK}.json", {"v": version, "r": lines[n:n + CHUNK]})
    dump(dist / "search" / "meta.json",
         {"v": version, "shards": SHARDS, "chunk": CHUNK, "page": PAGE, "large": paginate(dist)})
