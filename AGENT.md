# AGENT.md - 博物館展示履歴データベース（`museum-exhibition-db`）実装・運用仕様書

本リポジトリは、博物館（まずは東京国立博物館から開始し、他館・特別展へ拡張）の展示履歴および展示予定を収集・構造化し、オープンデータとして公開するためのデータ基盤である。
Webサイト「紐解く絵巻物」をはじめとする外部アプリケーションから、機関管理番号や名寄せキーを用いて高速に展示履歴を逆引きできるようにすることを目的とする。

## 1. ディレクトリ構成

本リポジトリは「追記型の生レコード保存（`data/{機関コード}/`）」と「自動生成される逆引き配信JSON（`dist/`）」を完全に分離する。

```text
museum-exhibition-db/
├── AGENT.md                        # 本仕様書（エージェントへの実装・運用指示）
├── README.md                       # データセット概要・CC0ライセンス表記
├── data/                           # 【人間・スクレイパーが書き込み】機関ごとの展覧会・会期単位のJSON（Append-only）
│   ├── tnm/
│   │   ├── exhibitions/7000.json   # 東博 展示履歴（controller=item&id=7000 等）
│   │   └── scan_status.json        # スキャン状況（git追跡対象外）
│   └── shozokan/
│       ├── exhibitions/grand-opening-2026.json  # 皇居三の丸尚蔵館 特別展（出品目録PDFから抽出）
│       └── metadata.json           # ColBase・公式サイト由来の事実情報（entity_key をキー。作品解説文は含めない）
├── mappings/
│   └── aliases.json                # 【人間・AIが保守】名寄せ辞書（枝番統合・所有者変更の吸収）
├── scripts/
│   ├── tnm/                        # 東博展示リストのクローラー＆パーサー（scrape_tnm.py, tnm_core.py ほか）
│   └── build_index.py              # data/ + aliases から dist/ を生成する集計スクリプト
├── .github/workflows/
│   ├── update_{tnm,narahaku,kyuhaku,kyohaku,fujita}.yml  # 週1回の館ごとのデータ更新
│   ├── check_special.yml           # 未収録の特別展を issue にする
│   └── weekly.yml                  # 定期実行。更新→特別展チェック→公開
│   ├── build_publish.yml           # dist/ の生成＆Pages公開（weekly.yml から呼び出す）
└── dist/                           # 【自動生成専用・手動編集禁止】CDN/Pages配信用JSON
    ├── by_id/tnm/
    │   └── A-11871-1.json          # 枝番統一後の1巻（1アイテム）単位の展示履歴
    ├── by_base_id/tnm/
    │   └── A-11871.json            # セット全体の全巻集約履歴
    ├── by_ext/
    │   └── {hash12}.json           # 管理番号なし（個人蔵・寺社蔵）作品の展示履歴
    └── by_alias/
        └── {alias_group}.json      # 名寄せグループ単位の統合展示履歴
```

## 2. コンプライアンス・権利クリーン性（厳守事項）

本リポジトリの生成物を最終的に CC0 などのライセンスで安全に公開するため、以下のルールを**例外なく**遵守すること。

1. **著作権が発生するテキストの除外:**
HTML内の「作品解説文」「見どころ」「学芸員コメント」等は絶対に抽出・保存しないこと。抽出対象は客観的事実（管理番号、作品名、巻名、作者、時代、所蔵者、展示館、展示室、会期、出典URL、事務的な備考文字列 `raw_note`）のみとする。
2. **元HTML・PDFのコミット禁止:**
スクレイピングした生HTMLや特別展の出品目録PDFは、公開リポジトリに絶対にコミットしないこと（ローカル一時ディレクトリで処理し、`.gitignore` に含める）。
3. **スクレイピングマナー:**
* 対象サイトの `robots.txt` を確認・遵守する。
* 同じサイトへのHTTPリクエスト間には、並列処理や別プロセスを含めて必ず **5秒以上** あける（ユーザー指示）。
* 専用のChrome風 `User-Agent` ヘッダを付与する。

### 2.3 収録する年代

対象は明治より前の作品。**ただし模本・模写・写本・復元模写・模造は、制作年代が明治以降でも（年代が読めなくても）収録する**（2027-01-02 ユーザー指示）。写真などによる複製・レプリカは含めない。取得スクリプトの判定は `scripts/copies.py` の `is_copy()` を使い、手作業の収録も同じ基準にする。

## 3. クローリング・取得制御仕様（`scripts/scrape_tnm.py`）

東博の展示一覧ページは展覧会・会期ごとに一意の `id` パラメータ（例：`https://www.tnm.jp/modules/r_exhibition/index.php?controller=item&id=8445`）が発行される。毎回全ページを再取得せず、以下の差分取得ロジックを実装すること。

1. **IDの発見:**
東博の展示予定一覧（総合文化展トップ等）を取得し、リンク先URLから `controller=item&id=(\d+)` の `id` 一覧を抽出する。
2. **取得対象のフィルタリング:**
* **新規 `id`（`data/tnm/exhibitions/{id}.json` が未存在）:** 必ず取得・パースして新規保存する。
* **会期終了済み（既存JSONの `default_end_date < 実行日`）:** 過去の展示内容が変わることはないため、**HTTPリクエスト自体をスキップ**する。
* **会期前〜会期中（既存JSONの `default_end_date >= 実行日`）:** 展示替え直前に備考欄（「〇月〇日より場面替え」や展示変更）が追記されることがあるため、再取得して `{id}.json` を上書き更新する。


3. **定期実行スケジュール（`.github/workflows/`）:**
* 東博は原則月曜休館・火曜展示替えのため、**毎週水曜 12:00 JST（`cron: '0 3 * * 3'`）** に親ワークフロー `weekly.yml` から定期実行する（各館の `update_*.yml` を `workflow_call` で呼び、続けて `check_special.yml` と`build_publish.yml`。個別の `workflow_dispatch` も有効）。ビルド時間の制限を避けるため、ワークフローは館・役割ごとに分ける。
* 差分がある場合のみ自動コミット＆プッシュし、完了後に `weekly.yml` から呼び出す `build_publish.yml` が `build_index.py` を実行して公開する。
* **取りに行く頻度（2026-12-23 ユーザー指示）:** 取得は原則毎週。寺院など作品の情報が年に数回しか出ない所だけ、`scripts/schedule.json` で `season` にして間隔を空ける（`scripts/due.py` が判定。手動実行では常に取る）。自動化できる所はすべて自動化を狙う。

### 起動の仕組みは勝手に変えない（2026-12-23 ユーザー指示）

**GitHub Actions で定期実行を発火させるファイルは `.github/workflows/weekly.yml` のまま変えない。** 発火させるファイルを別のものに移す・分ける・増やすことや、`on:`（起動条件）の変更は、了解なしにしない（新しいワークフローは初回扱いになり、定時実行が期待どおりに動かないことがある）。
`weekly.yml` に各館の取得ジョブなど、他の処理の呼び出しを書き足すのはしてよい。
ワークフローは、実行に失敗しただけでは削除しない（2026-12-23 ユーザー指示）。

## 4. データ正規化・パースルール

### 4.1 機関管理番号（列品番号）の「枝番統一」ルール

複数巻セットの表記揺れ（親番号のみ／枝番付き）を吸収するため、**複数巻作品はすべて「1巻＝1レコード（枝番付き）」に統一して展開**する。

* まず、全角英数字・ハイフン（`－`, `ー`, `―` 等）を半角に正規化する。
* **ケースA：すでに枝番がついている（例：`A-11871-2`）**
* `base_catalog_id`: `"A-11871"`
* `normalized_catalog_id`: `"A-11871-2"`
* `volume_index`: `2`

* **ケースB：親番号のみで、単一の巻が指定されている（例：`A-11871` ＋ 巻表記「巻中」や「下巻」）**
* 巻表記（上中下、一二三、甲乙丙丁、1〜99）を1始まりの連番に変換（例：`巻上`→`1`、`巻中`→`2`、`巻下`→`3`）。
* `normalized_catalog_id`: `"A-11871-2"`、`volume_index`: `2` とする。

* **ケースC：親番号のみで、複数巻がまとめて展示されている（例：`A-11871` ＋ 「巻上・巻中」や「全3巻」）**
* **指定された巻数分だけアイテムレコードを複製・展開**し、それぞれに連番の枝番（`A-11871-1`, `A-11871-2`...）と個別の `volume_or_part` を付与して出力する。

* **ケースD：単巻作品（もともと1巻のみの作品）**
* ColBaseのURL構造と一致させるため、枝番は付与せず親番号のまま（`normalized_catalog_id`: `"A-12345"`, `volume_index`: `null`）とする。

* **ケースE：複数巻セットだが、巻番号が特定不能な場合**
* 暫定で `-0`（`normalized_catalog_id`: `"A-11871-0"`, `volume_index`: `0`）を付与する。


### 4.2 管理番号がない「個人蔵・寺社蔵」の擬似ID生成

寄託品や寺社蔵など `catalog_id` が空欄（または「―」）の場合、決定論的な擬似キーを発行する。

* **`entity_key` 形式:** `ext:{所蔵者名}:{正規化作品名}:{作者名}:{巻番号}`
* 所蔵者名が不明な場合は `"所蔵者不明"`、作者名が不明な場合は `"作者不詳"`、単巻または巻不明の場合は `"0"` を入れる。
* 複数巻が同時記載されている場合は、4.1と同様に巻数分レコードを展開する。


* **配信ファイル名:** `entity_key` 文字列の SHA-256 ハッシュ先頭12桁（小文字16進数）を用い、`dist/by_ext/{hash12}.json` として出力する。

### 4.2.1 所蔵先データにある作品の ID

管理番号のない作品（国宝の本体、模本・写本・復元模写・写しを含む）の ID は、`ext:` の仮 ID ではなく `{所蔵者の識別子}:{キー}`（例 `bunkacho:008196-001-000`、`chionin:hounenshounineden`）にする。作品は `data/holdings/{所蔵者の識別子}.json` に項目として持ち、所蔵者の識別子とメタデータは `data/holdings/_holders.json` にある。

- 所蔵者の識別子は紐解く絵巻物（`src/content/museum/`、`src/content/emakimono/`）の holderId に合わせた英字（無ければ romaji）。
- キーは、公開DBが実際に付けている ID を取得して確認できたもの（`status: verified`。確認したページを `id_source` に書く）だけを使う。確認できなければ読みから作った slug にして（`status: unverified`）、issue に残す。
- **博物館の所蔵品（ユーザー指示）:** 館の公開する収蔵品DB・所蔵品目録などで機関管理番号を優先して確認する。展覧会内の出品番号や、管理番号と確認できないページURLの番号を機関管理番号として扱わない。多数の作品に読み由来の仮IDを機械的に作らず、番号が確認できないものは調査を残す。同じ所蔵者と作品名を基本に照合し、同名作品が複数ある場合は作者・年代・員数などで区別する。
- 巻ごとの ID は `volumes`、巻が特定できない複数巻は `unnumbered`、巻を区別しない作品は `id` に書く。親 ID（by_base_id のキー）は、公開DBの作品ID `NNNNNN-VVV-SSS` なら先頭6桁、仮の巻番号つき `slug-N` なら枝番を除いたもの。
- 派生元との結び付けは行わない（ID を決めるだけ）。割り当て済みの ID は原則変えないが、仮の slug の作品に公開DBの ID が確認できたら、分かり次第その ID に切り替える（2026-12-24 ユーザー指示）。展示データの `entity_key`・`base_catalog_id`・`normalized_catalog_id` と `data/holdings/` を一緒に書き換える。公開DBが幅・巻ごとに ID を持つ作品は1点ずつ分けて登録し、出品の内訳が分からない展示はまとまりの ID のまま残す（推測で全点に展開しない）。文化遺産オンラインの詳細ページ番号も公開IDとして使う。候補どまり（題名が違う・同一と断定できない）のものは切り替えない。
- データを追加・取得した後は `python3 scripts/holdings/apply_ids.py` を実行して仮 ID を置き換える。新しい作品は所蔵者のファイルに項目を足す。
- 公開用の一覧 `dist/holders/{所蔵者}.json`（と `index.json`）は `build_index.py` が `data/holdings/` と各館の `metadata.json` から作る。

### 4.3 備考欄（`raw_note`）と個別展示期間の上書き

東博の展示一覧（例：`id=8430`）では、備考欄に作品ごとの個別会期が記載されることがあるため、以下の処理を必須とする。

1. 備考欄のテキストは再パース検証用に、必ず無加工のまま `raw_note` に保存する。
2. ページ全体の会期（`default_start_date` / `default_end_date`）を初期値としつつ、`raw_note` 内に `M月D日～M月D日`（または `M/D～M/D`）のパターンが含まれる場合は、その日付で `start_date` / `end_date` を上書きし、`date_overridden_by_note: true` にする。
* 年の補完は `default_start_date` の年を基準とし、会期が年を跨ぐ場合（例：`default_start_date` が11〜12月で、備考の日付が1〜3月の場合）は翌年（`+1`）に補正する。


3. 「場面替え」「巻替え」に関する記述がある場合は、その部分文字列を `scene_note` にも抽出する。

---

## 5. JSONスキーマ定義

### 5.0 外部DB・公式サイト由来のメタデータ（`data/{機関}/metadata.json`）

* フィールド定義とキー形式は `schemas/metadata.schema.json` を正とする（各 item の `sources` で出典を区別する）。本仕様書には重複して書かない。
* 解説文・画像・音声などは保存しない（2.1 に準拠）。


### 5.1 `data/` 保存形式（`data/tnm/exhibitions/{id}.json`）

これはあくまでも例である。実際に展示されたものではないので気をつけること。

```json
{
  "schema_version": "1.0.0",
  "institution_code": "tnm",
  "venue": "東京国立博物館",
  "exhibition_title": "総合文化展",
  "is_special": false,
  "default_start_date": "2026-12-01",
  "default_end_date": "2027-01-24",
  "source_url": "https://www.tnm.jp/modules/r_exhibition/index.php?controller=item&id=8430",
  "archived_from_wayback": false,
  "scraped_at": "2026-12-03T13:00:00+09:00",
  "items": [
    {
      "raw_catalog_id": "A-11871",
      "base_catalog_id": "A-11871",
      "normalized_catalog_id": "A-11871-1",
      "volume_index": 1,
      "entity_key": "tnm:A-11871-1",
      "designation": null,
      "title": "伴大納言絵巻模本",
      "volume_or_part": "巻上",
      "artist": "住吉廣行筆",
      "era": "江戸時代・18〜19世紀",
      "holder": "東京国立博物館",
      "gallery": "本館 7室",
      "start_date": "2026-12-01",
      "end_date": "2026-12-25",
      "date_overridden_by_note": true,
      "scene_note": "会期中場面替えあり",
      "raw_note": "12月1日～12月25日展示 会期中場面替えあり"
    }
  ]
}

```

### 5.2 名寄せ辞書（`mappings/aliases.json`）

過去に「個人蔵（IDなし）」で展示されていた作品が寄贈されて列品番号がついた場合や、同一伝本の表記揺れを統合するための手動保守辞書。

```json
{
  "bandainagon_mohon_tnm": {
    "label": "伴大納言絵巻模本（東博蔵 A-11871）",
    "keys": [
      "tnm:A-11871-1",
      "tnm:A-11871-2",
      "tnm:A-11871-3"
    ]
  }
}

```

### 5.3 逆引き配信JSON（`dist/` 出力形式）

`scripts/build_index.py` が `data/*/exhibitions/` 配下の全JSONと `mappings/aliases.json` を走査して自動生成する。

* **重複排除（Deduplication）:** `entity_key + venue + start_date + end_date + gallery` が同一のレコードは1件にマージする。
* **ソート順:** `exhibitions` 配列は `start_date` の降順（新しい展示が先頭）でソートする。
* **出力先:**
1. `dist/by_id/{institution_code}/{normalized_catalog_id}.json`（枝番・単巻ごとの履歴）
2. `dist/by_base_id/{institution_code}/{base_catalog_id}.json`（`base_catalog_id` が存在する全レコードを集約したセット単位の履歴）
3. `dist/by_ext/{sha256_prefix12}.json`（`ext:` で始まるIDなし作品の履歴）
4. `dist/by_alias/{alias_group}.json`（`mappings/aliases.json` に定義された全キーの履歴を統合したもの）



```json
{
  "lookup_key": "tnm:A-11871-1",
  "alias_group": "bandainagon_mohon_tnm",
  "title": "伴大納言絵巻模本",
  "holder": "東京国立博物館",
  "updated_at": "2026-12-03T13:05:00+09:00",
  "exhibitions": [
    {
      "venue": "東京国立博物館",
      "gallery": "本館 7室",
      "exhibition_title": "総合文化展",
      "is_special": false,
      "volume_or_part": "巻上",
      "start_date": "2026-12-01",
      "end_date": "2026-12-25",
      "scene_note": "会期中場面替えあり",
      "raw_note": "12月1日～12月25日展示 会期中場面替えあり",
      "source_url": "https://www.tnm.jp/modules/r_exhibition/index.php?controller=item&id=8430"
    }
  ]
}

```
