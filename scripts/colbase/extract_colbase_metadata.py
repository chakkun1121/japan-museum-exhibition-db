#!/usr/bin/env python3
"""ColBase 全作品一覧（TSV）から機関ごとの metadata.json を生成する。

AGENT.md 5.0 に準拠し、客観的事実のみを保存する。
- 作品解説文・画像・音声などの著作権が発生しうる情報は TSV に含まれていても出力しない。
- 出力先: {outdir}/{機関コード}/metadata.json（既定 outdir = data）
- 既存の metadata.json に公式サイト由来（sources に official_site）の項目がある機関は上書きせずスキップする（統合済みデータを消さないため）。
- キーは entity_key（`{機関コード}:{organization_item_key}`）。
  organization_item_key は ColBase の詳細URL末尾（URLデコード済み）で、機関管理番号と一致する。

TSV は行内に改行を含むフィールドがあるため、行単位ではなく
「ColBase 作品URLで始まる行」を先頭とするレコード単位で読み直す。

使い方:
    python3 scripts/colbase/extract_colbase_metadata.py <colbase.tsv> [--outdir data] [--only tnm kyohaku]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

JST = timezone(timedelta(hours=9))
URL_PREFIX = "https://colbase.nich.go.jp/collection_items/"
EXPECTED_COLUMNS = 14

# TSV の列インデックス（0 始まり）。ヘッダ: URL, 機関管理番号, 文化財指定, 作品名, 作品名かな, 員数,
# 作者, 時代世紀, 品質形状, 法量, 銘文等, 寄贈者, 所蔵者, 機関識別子
COL = {
    "url": 0,
    "catalog_id": 1,
    "bunkazai": 2,
    "title": 3,
    "insuu": 5,
    "sakusha": 6,
    "jidai_seiki": 7,
    "hinshitu_keijo": 8,
    "houryo": 9,
    "meibun": 10,
    "kizousha": 11,
    "shozousha": 12,
    "institution": 13,
}

# schema の facts に対応する列（作品名かな等、schema にないものは含めない）
FACT_COLUMNS = [
    "title", "bunkazai", "insuu", "sakusha", "shozousha", "jidai_seiki",
    "hinshitu_keijo", "houryo", "kizousha", "meibun",
]


def iter_records(path: Path):
    """URL 行を先頭とするレコードを順に返す（改行を含むフィールドに対応）。"""
    with path.open(encoding="utf-8", newline="") as f:
        header = f.readline()
        if not header.startswith("URL\t"):
            raise SystemExit(f"想定外のヘッダです: {header[:80]!r}")
        buf: list[str] = []
        for line in f:
            line = line.rstrip("\r\n")
            if line.startswith(URL_PREFIX):
                if buf:
                    yield "\n".join(buf)
                buf = [line]
            else:
                buf.append(line)
        if buf:
            yield "\n".join(buf)


def parse_record(raw: str):
    """1レコードを列に分解する。列数が想定と違う場合は None と理由を返す。

    一部レコードは作品名などのセル内に生のタブ・引用符が混入しており列がずれるため、
    自動補正はせず除外し、理由を報告する（件数は少数）。
    """
    cols = raw.split("\t")
    if len(cols) != EXPECTED_COLUMNS:
        return None, f"列数不一致({len(cols)})"
    return cols, None


def organization_item_key(url: str) -> str:
    path = urlparse(url).path  # /collection_items/{org}/{key}
    return unquote(path.rsplit("/", 1)[-1])


def build(tsv: Path, outdir: Path, only: set[str] | None, skip: set[str]) -> dict:
    fetched_at = datetime.now(JST).isoformat(timespec="seconds")
    per_inst: dict[str, dict[str, dict]] = defaultdict(dict)
    stats = Counter()
    anomalies: list[str] = []

    for raw in iter_records(tsv):
        cols, note = parse_record(raw)
        if cols is None:
            stats["skipped"] += 1
            anomalies.append(f"{note}: {raw[:100]!r}")
            continue

        url = cols[COL["url"]].strip()
        inst = cols[COL["institution"]].strip()
        if not inst:
            # 機関識別子が空の行は URL の機関セグメントで補う
            inst = urlparse(url).path.split("/")[2]
            stats["institution_from_url"] += 1
        if only and inst not in only:
            continue
        if inst in skip:
            stats["skipped_institution"] += 1
            continue

        okey = organization_item_key(url)
        entity_key = f"{inst}:{okey}"
        if entity_key in per_inst[inst]:
            stats["duplicate"] += 1
            anomalies.append(f"重複 {entity_key}")
            continue

        facts = {}
        for name in FACT_COLUMNS:
            value = cols[COL[name]].strip()
            facts[name] = value if value else None

        per_inst[inst][entity_key] = {
            "organization_item_key": okey,
            "facts": facts,
        }
        stats["kept"] += 1

    outdir.mkdir(parents=True, exist_ok=True)
    written = {}
    for inst, items in sorted(per_inst.items()):
        target = outdir / inst
        target.mkdir(parents=True, exist_ok=True)
        payload = {
            "note": "ColBase 全作品一覧 TSV 由来の事実情報のみ（作品解説文・画像・音声は除外）。キーは entity_key。",
            "fetched_at": fetched_at,
            "items": dict(sorted(items.items())),
        }
        out = target / "metadata.json"
        if out.exists() and "official_site" in out.read_text(encoding="utf-8"):
            print(f"skip {inst}: {out} contains official_site data (merge manually)")
            continue
        with out.open("w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
            f.write("\n")
        written[inst] = len(items)

    return {"written": written, "stats": dict(stats), "anomalies": anomalies}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("tsv", type=Path, help="ColBase 全作品一覧 TSV")
    ap.add_argument("--outdir", type=Path, default=Path("data"))
    ap.add_argument("--only", nargs="*", default=None, help="対象機関コードを限定する")
    ap.add_argument("--report", type=Path, default=None, help="除外レコードの一覧を書き出すファイル")
    ap.add_argument(
        "--skip", nargs="*", default=["shozokan"],
        help="除外する機関コード（既定: shozokan。既存ファイルは API 由来の詳細情報を持つため上書きしない）",
    )
    args = ap.parse_args()

    result = build(args.tsv, args.outdir, set(args.only) if args.only else None, set(args.skip))
    print(json.dumps({"written": result["written"], "stats": result["stats"]}, ensure_ascii=False, indent=2))
    if result["anomalies"]:
        print(f"異常レコード {len(result['anomalies'])} 件を除外:", file=sys.stderr)
        for a in result["anomalies"][:20]:
            print("  " + a, file=sys.stderr)
        if args.report:
            args.report.write_text("\n".join(result["anomalies"]) + "\n", encoding="utf-8")
            print(f"除外一覧: {args.report}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
