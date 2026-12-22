#!/usr/bin/env python3
"""展示履歴を AI から引くための MCP サーバー（stdio、標準ライブラリのみ）。

公開している静的 JSON を読むだけで、独自のデータは持たない。
環境変数 MUSEUM_DB_DIR を指定すると、公開 URL の代わりに手元の dist/ を読む。
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE_URL = "https://japan-museum-exhibition-db.chakkun1121.com"
LOCAL_DIR = os.environ.get("MUSEUM_DB_DIR")
USER_AGENT = "japan-museum-exhibition-db-mcp/1.0"

INSTRUCTIONS = """日本の博物館・美術館・寺社の展示履歴（明治以前の作品が中心）を引くサーバー。
作品の展示履歴や展示予定を聞かれたら、search_works で作品を探し、get_history で履歴を取る。
- 同じ名前の別の作品（模本・別の所蔵者）が複数出ることがある。所蔵者と作者で見分け、絞れなければ利用者に確認する。
- 開始日が今日より後のものは予定。会期や出品は変わることがある。
- 収録は完全ではない。見つからないことは「展示されていない」を意味しないと伝える。
- 回答には出典 URL（source_url）を添える。会期は展覧会全体の期間の場合があるので、raw_note も確認する。"""

TOOLS = [
    {
        "name": "search_works",
        "description": "作品名・読み・所蔵者・作者で作品を探す。空白で区切ると、すべてを含むものに絞る。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "例: 信貴山縁起 / 鳥獣戯画 高山寺 / しぎさんえんぎ"},
                "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_history",
        "description": "作品の展示履歴と展示予定を新しい順に返す。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "work": {"type": "string",
                         "description": "search_works の path。管理番号が分かるときは tnm:A-12353 の形でもよい。"},
                "limit": {"type": "integer", "default": 30, "minimum": 1, "maximum": 200},
                "offset": {"type": "integer", "default": 0, "minimum": 0},
            },
            "required": ["work"],
        },
    },
]

_PATH_RE = re.compile(r"(by_base_id|by_id)/[a-z0-9\-]+/[^/\\]+\.json|by_ext/[0-9a-f]{12}\.json")
_search_cache: list[tuple[str, str, list]] | None = None


def load(path: str) -> dict:
    if LOCAL_DIR:
        return json.loads((Path(LOCAL_DIR) / path).read_text(encoding="utf-8"))
    req = urllib.request.Request(f"{BASE_URL}/{urllib.parse.quote(path)}", headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as res:
        return json.load(res)


def fold(s: str | None) -> str:
    """表記の揺れをそろえる（全角半角、空白と記号、カタカナ→ひらがな）。"""
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = re.sub(r"[\s・･,、。「」『』()\[\]〈〉【】\-]", "", s)
    return "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in s)


def search_works(query: str, limit: int = 20) -> dict:
    global _search_cache
    if _search_cache is None:
        _search_cache = [(fold(r[1]), fold("".join(x or "" for x in r[1:5])), r)
                         for r in load("search.json")["works"]]
    terms = [t for t in (fold(t) for t in query.split()) if t]
    if not terms:
        raise ValueError("query が空です")
    hits = [(title, r) for title, text, r in _search_cache if all(t in text for t in terms)]
    # 題名の一致が強いもの、展示の記録が多いものを先に
    hits.sort(key=lambda h: (h[0] != terms[0], not h[0].startswith(terms[0]), -h[1][5]))
    return {
        "total": len(hits),
        "works": [{"path": r[0], "title": r[1], "holder": r[2], "artist": r[3], "exhibitions": r[5]}
                  for _, r in hits[:limit]],
    }


def get_history(work: str, limit: int = 30, offset: int = 0) -> dict:
    paths = [work]
    if ":" in work and "/" not in work:
        inst, _, cid = work.partition(":")
        paths = [f"by_base_id/{inst}/{cid}.json", f"by_id/{inst}/{cid}.json"]
    for path in paths:
        if not _PATH_RE.fullmatch(path):
            raise ValueError("work は search_works の path か、機関コード:ID の形で指定してください")
        try:
            data = load(path)
            break
        except FileNotFoundError:
            continue
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
    else:
        return {"found": False, "note": "この ID の記録はありません。search_works で探してください。"}
    items = data.get("exhibitions", [])
    keys = ("venue", "gallery", "exhibition_title", "is_special", "volume_or_part",
            "start_date", "end_date", "raw_note", "source_url")
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).date().isoformat()
    return {
        "found": True,
        "title": data.get("title"),
        "holder": data.get("holder"),
        "today": today,
        "total": len(items),
        "offset": offset,
        "exhibitions": [{k: e.get(k) for k in keys if e.get(k) is not None} for e in items[offset:offset + limit]],
    }


def handle(method: str, params: dict) -> dict | None:
    if method == "initialize":
        return {
            "protocolVersion": params.get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "japan-museum-exhibition-db", "version": "1.0.0"},
            "instructions": INSTRUCTIONS,
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        func = {"search_works": search_works, "get_history": get_history}.get(params.get("name"))
        try:
            if not func:
                raise ValueError(f"unknown tool: {params.get('name')}")
            text = json.dumps(func(**params.get("arguments", {})), ensure_ascii=False)
            return {"content": [{"type": "text", "text": text}]}
        except Exception as e:  # ツールの失敗は結果として返し、サーバーは止めない
            return {"content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}], "isError": True}
    return None


def main() -> None:
    for line in sys.stdin:
        if not line.strip():
            continue
        msg = json.loads(line)
        if "id" not in msg or "method" not in msg:  # 通知と応答には返事をしない
            continue
        result = handle(msg["method"], msg.get("params") or {})
        reply = {"jsonrpc": "2.0", "id": msg["id"]}
        if result is None:
            reply["error"] = {"code": -32601, "message": "Method not found"}
        else:
            reply["result"] = result
        sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
