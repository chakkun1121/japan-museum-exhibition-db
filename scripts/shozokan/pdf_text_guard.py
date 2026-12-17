#!/usr/bin/env python3
"""PDF から抽出したテキストの文字化け（(cid:NNNN) や置換文字）を検出する。

尚蔵館の出品目録 PDF は、フォントの埋め込みによって抽出時に (cid:NNNN) が混ざることがある。
そのまま取り込むと作品名や作者が壊れたデータになるため、検出したら警告して止める。
黙って壊れたデータを書かないこと。

使い方:
  python3 scripts/shozokan/pdf_text_guard.py 抽出テキストのパス ...   # 見つかったら終了コード 1
取り込み側からは check_garbled(text, source) を呼ぶ。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

_CID = re.compile(r"\(cid:\s*\d+\)")
_REPLACEMENT = "�"  # 文字化けの置換文字（�）


def find_garbled(text: str) -> list[str]:
    """文字化けの箇所（前後を少し含む抜粋）を返す。無ければ空リスト。"""
    out = []
    for m in list(_CID.finditer(text)) + [m for m in re.finditer(_REPLACEMENT, text)]:
        start = max(0, m.start() - 12)
        out.append(text[start:m.end() + 12].replace("\n", " "))
    return out


def check_garbled(text: str, source: str) -> bool:
    """文字化けがあれば警告を標準エラーに出して True を返す（取り込みを止める判断は呼び出し側）。"""
    hits = find_garbled(text)
    if hits:
        print(f"警告: 文字化けを検出（{source}）: {len(hits)} 件。例: {hits[0]!r}", file=sys.stderr)
        return True
    return False


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    bad = False
    for name in argv:
        text = Path(name).read_text(encoding="utf-8", errors="replace")
        bad |= check_garbled(text, name)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
