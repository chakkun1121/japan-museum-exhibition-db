# museum-exhibition-db

博物館の展示履歴を収集・構造化し、外部アプリケーションから **管理番号・名寄せキーで展示履歴を逆引きできる** 静的 JSON API として公開するデータ基盤です。
現在は東京・京都・奈良・九州の国立博物館、皇居三の丸尚蔵館、根津美術館・藤田美術館・五島美術館・徳川美術館などの私立館、寺社の公開（朝護孫子寺の里帰りなど）を対象としています。収録している館と出典は[データの出典](#データの出典)にまとめています。

「紐解く絵巻物」などの Web サイトから、作品の管理番号（なければ所蔵者とキー）を指定して展示履歴を取得する用途を想定しています。AI から使う場合の案内は [llms.txt](https://japan-museum-exhibition-db.chakkun1121.com/llms.txt) にあります。

## 対象とする作品

**明治期以前の作品（日本の美術工芸品・古文書・典籍など）を対象とします。** 模本・模写・写本・復元模写・模造は、明治以降に作られたものも対象です。国宝・重要文化財の絵巻・絵画・書跡・工芸品を中心に、展示履歴（常設展・特別展）を収録しています。

- 基準を決めているのは、「美術館の展示なら何でも」とすると、現代美術・外国美術・写真などまで範囲が広がり、収集も ID の付け方も収拾がつかなくなるためです。
- 東京国立博物館などの展示一覧は自動で収集していて、**明治期以降の作品や外国の作品が混ざります。これらは取り除いていません**（取り除く処理もしていません）。混ざったものは収録対象ではなく、網羅性の保証もありません。
- **寺社などの所蔵先が自ら公開する展示（里帰り展示・宝物館の公開・特別公開）も含めます。** 寺社の公開は、国宝・重要文化財に限らず、公開が確認できた作品を収録します。出品一覧が無い場合は、告知や公的な紹介などで確認できた分だけを収録します。
- 「展示履歴」には、**公式サイトで告知された展示の予定（これから始まる展示）も含めます**。開始日が今日より後のものが予定で、会期や出品が変わることがあります。
- 展覧会の出品目録は、一部の作品に絞らず、公開されている目録の全件を収録することを原則にしています。公式に全件の目録が見つからない展覧会は、確認できた分だけを収録し、未確認の分を GitHub の issue（調査未了）に記録しています。

> [!IMPORTANT]
> **このデータベースはベータ版です。** エンドポイント・レスポンス形式・収録内容は予告なく変わることがあります。
> 展示履歴はできるだけ網羅するようにしていますが、**すべての展示を収録しているわけではありません**。履歴が無い（`404` や空の配列）ことは、その作品が展示されなかったことを意味しません。詳しくは[免責事項](#免責事項)をご覧ください。

## 目次

- [対象とする作品](#対象とする作品)
- [API](#api)
  - [エンドポイント一覧](#エンドポイント一覧)
  - [ID の決め方](#id-の決め方)
  - [レスポンス形式](#レスポンス形式)
  - [利用例](#利用例)
- [MCP サーバー](#mcp-サーバーai-から聞く)
- [データの出典](#データの出典)
- [所蔵先データと ID](#所蔵先データと-id)
- [dist/ の生成方法](#dist-の生成方法)
- [データの検証](#データの検証)
- [データの更新タイミング](#データの更新タイミング)
- [既知の制限](#既知の制限)
- [免責事項](#免責事項)

## API

### 前提

- 配信は GitHub Pages による **静的 JSON** です。認証・クエリパラメータは不要です。
- すべてのレスポンスは `application/json`（UTF-8）です。
- ベース URL は `https://japan-museum-exhibition-db.chakkun1121.com` です。以下のパスはこの URL からの相対パスです。
- ベース URL（ルート）にアクセスすると、GitHub リポジトリへ転送されます。
- 該当する作品がない場合は `404 Not Found` になります。

### エンドポイント一覧

| エンドポイント | 用途 | 例 |
| --- | --- | --- |
| `GET /by_id/{機関コード}/{normalized_catalog_id}.json` | 1巻（枝番）単位の展示履歴 | `/by_id/tnm/A-284.json` |
| `GET /by_base_id/{機関コード}/{base_catalog_id}.json` | 複数巻セット全体の展示履歴（全巻を集約） | `/by_base_id/tnm/A-12353.json` |
| `GET /by_base_id/{所蔵者}/{キー}.json` | 管理番号のない作品（寺社・私立館・模本など）の展示履歴。ID は後述の「所蔵先データと ID」 | `/by_base_id/shigisan/000439.json`（信貴山縁起絵巻、3巻まとめ） |
| `GET /by_ext/{hash12}.json` | 管理番号のない作品（個人蔵・寺社蔵など）の展示履歴 | `/by_ext/0062358018ca.json` |
| `GET /by_alias/{alias_group}.json` | 名寄せグループ単位の統合履歴 | 現在は未生成（後述） |

- 機関コードは、管理番号を付けている所蔵館です：`tnm`（東博）、`kyohaku`（京博）、`narahaku`（奈良博）、`kyuhaku`（九博）、`shozokan`（皇居三の丸尚蔵館）。
- 管理番号のない作品では、機関コードの代わりに**所蔵者の識別子**（`shigisan`＝朝護孫子寺、`bunkacho`＝文化庁、`chionin`＝知恩院など。紐解く絵巻物の `holderId` に合わせています）が入ります。
- `by_id`：1 つの管理番号（巻）に対応します。`TJ-5957-40` のように巻の枝番が付いたものは、その巻だけの履歴になります。
- `by_base_id`：枝番を除いた親番号で、セット全巻の展示履歴をまとめたものです。枝番のない単巻作品は `by_id` と同じ内容になります。
- `by_ext`：どの ID にも当てはまらない作品の履歴です。ファイル名は後述の `hash12` で決まります。
- `by_alias`：`mappings/aliases.json` で定義された複数のキーの履歴を統合したものです。この辞書は現在リポジトリに存在せず、`by_alias` は生成されていません。

#### `by_ext` のファイル名（hash12）

`entity_key` 文字列を UTF-8 で SHA-256 にかけ、先頭 12 桁の小文字 16 進数にしたものです。

```python
import hashlib

entity_key = "ext:KU-a133:西洋婦人像:黒田清輝筆:0"
hash12 = hashlib.sha256(entity_key.encode("utf-8")).hexdigest()[:12]
print(hash12)  # 0062358018ca
```

`entity_key` の形式は `ext:{所蔵者名}:{作品名}:{作者名}:{巻番号}` です。
所蔵者名が不明な場合は `所蔵者不明`、作者が不明な場合は `作者不詳`、単巻または巻が不明な場合は `0` が入ります。

### ID の決め方

API を呼び出す側は、次の手順で ID を組み立ててください。

1. 管理番号の全角英数字・各種ハイフン（`－` `ー` `―` など）を半角の `-` に正規化します。
2. 巻の枝番が付いている（例：`A-12353-2`）場合は、`by_id` で `A-12353-2` を引きます。
   セット全体の履歴が欲しい場合は、枝番を除いた `A-12353` で `by_base_id` を引きます。
3. 枝番のない管理番号（例：`A-284`）は、そのまま `by_id` と `by_base_id` の両方で引けます。
4. 管理番号がない国宝・重要文化財などは、`{所蔵者}/{キー}` で `by_base_id` を引きます（キーは「所蔵先データと ID」を参照）。
5. それでもない作品は、`entity_key` から `hash12` を求めて `by_ext` を引きます。

> 注意：枝番の判定は「末尾が `-数字` かどうか」で行われます。`A-11871` のように枝番を持たない単巻の番号は、そのまま `by_id` のキーになります。

### レスポンス形式

#### 作品単位（`by_id` / `by_base_id` / `by_ext`）

以下は `by_base_id/tnm/A-284.json` の例です。`by_id` は同じ構造で `base_catalog_id` を含みません。

```json
{
  "lookup_key": "tnm:A-284",
  "base_catalog_id": "A-284",
  "alias_group": null,
  "title": "阿弥陀三尊来迎図",
  "holder": "八木信剛氏寄贈",
  "updated_at": "2026-12-03T14:25:39+09:00",
  "exhibitions": [
    {
      "venue": "東京国立博物館",
      "gallery": "本館 3室",
      "hall": "本館（日本ギャラリー）",
      "exhibition_title": null,
      "is_special": null,
      "volume_or_part": null,
      "start_date": "2026-02-17",
      "end_date": "2026-04-05",
      "scene_note": null,
      "raw_note": null,
      "source_url": "https://www.tnm.jp/modules/r_exhibition/index.php?controller=item&id=8033",
      "entity_key": "tnm:A-284",
      "volume_index": null
    }
  ]
}
```

トップレベルのフィールド：

| フィールド | 説明 |
| --- | --- |
| `lookup_key` | 逆引きに使ったキー。`by_id` / `by_base_id` は `{機関コード}:{管理番号}`、`by_ext` は `ext:...` 形式の `entity_key`。 |
| `base_catalog_id` | `by_base_id` のみ。枝番を除いた親番号。 |
| `alias_group` | 名寄せグループ名。現在はすべて `null`。 |
| `title` | 作品名。 |
| `holder` | 所蔵者（寄贈者など）。 |
| `updated_at` | このファイルを生成した日時（JST, ISO 8601）。 |
| `exhibitions` | 展示履歴の配列。`start_date` の降順（新しいものが先頭）で並びます。 |

`exhibitions` の各要素：

| フィールド | 説明 |
| --- | --- |
| `venue` | 展示館名（例：`東京国立博物館`）。 |
| `gallery` | 展示室（例：`本館 3室`）。 |
| `hall` | 展示館内の大区分（例：`本館（日本ギャラリー）`）。 |
| `start_date` / `end_date` | 展示期間（`YYYY-MM-DD`）。 |
| `raw_note` | 展示ページの備考欄を無加工で保存したもの。ない場合は `null`。 |
| `source_url` | 出典となる展示ページの URL。 |
| `entity_key` | 作品の内部キー（`{機関コード}:{管理番号}` または `ext:...`）。 |
| `volume_index` | 巻の番号（`by_id` / `by_base_id` のみ。単巻・巻不明は `null`）。 |
| `exhibition_title` | 展覧会名。特別展のみ。常設の展示一覧由来は `null`。 |
| `is_special` | 特別展は `true`。常設の展示一覧由来は未判定のため `null`。 |
| `volume_or_part` | 巻表記（上巻・中巻など）。特別展のみ。ない場合は `null`。 |
| `scene_note` | 「場面替え」などの注記。特別展のみ。ない場合は `null`。 |

`exhibitions` の重複排除は、`entity_key` + `venue` + `start_date` + `end_date` + `gallery` が同一のものを 1 件にまとめる方式です。

#### 名寄せ（`by_alias`、生成された場合）

```json
{
  "lookup_key": null,
  "alias_group": "bandainagon_mohon_tnm",
  "label": "伴大納言絵巻模本（東博蔵 A-11871）",
  "keys": ["tnm:A-11871-1", "tnm:A-11871-2", "tnm:A-11871-3"],
  "updated_at": "2026-12-03T14:25:39+09:00",
  "exhibitions": [ "...（作品単位と同じ形式）..." ]
}
```

### 利用例

```bash
BASE_URL="https://japan-museum-exhibition-db.chakkun1121.com"

# 1巻の展示履歴
curl -s "$BASE_URL/by_id/tnm/A-284.json"

# セット全体（全巻）の展示履歴
curl -s "$BASE_URL/by_base_id/tnm/A-12353.json"
```

```javascript
const BASE_URL = "https://japan-museum-exhibition-db.chakkun1121.com";

async function fetchExhibitions(normalizedCatalogId) {
  const res = await fetch(`${BASE_URL}/by_id/tnm/${normalizedCatalogId}.json`);
  if (res.status === 404) return null; // 展示履歴なし
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}
```

## 所蔵先データと ID

所蔵者ごとの作品（国宝、まほろばコレクション掲載の絵巻、模本など）は、[data/holdings/](data/holdings/) の `{所蔵者の識別子}.json` にあります。所蔵者の識別子とメタデータ（名前、別名、紐解く絵巻物の `holderId` との対応、URL）は [data/holdings/_holders.json](data/holdings/_holders.json) です。

管理番号のない作品の ID は `{所蔵者の識別子}:{キー}`（`by_base_id` では `/{所蔵者}/{キー}.json`）です。

| 種類 | キー | 例 |
| --- | --- | --- |
| 公開DBに作品IDがあるもの（`status: verified`） | その公開DBの作品ID。確認したページを `id_source` に記録 | `shigisan:000439-000-000`（奈良国立博物館 画像データベースの作品ID） |
| 公開DBで確認できなかったもの（`status: unverified`） | 作品名の読みのローマ字 | `chionin:hounenshounineden` |
| 国立文化財機構などの管理番号 | 管理番号そのもの | `tnm:A-12353` |

- **親 ID**：複数巻の作品は、巻ごとの ID（`volumes`）を持てますが、`by_base_id` では巻をまとめた親 ID で引けます。公開DBの作品ID `NNNNNN-VVV-SSS` は、先頭6桁が親です（`shigisan/000439` は信貴山縁起絵巻の3巻）。確認できていない作品の仮の巻番号つき ID `slug-N` は、`-N` を除いたものが親です。
- **模本・写本・復元模写**も、同じ形式で、それぞれの所蔵者のキーを付けます。どの作品の派生かは、このデータベースでは扱いません（結び付けません）。
- 展示データの仮 ID（`ext:`）は `python3 scripts/holdings/apply_ids.py` で、所蔵者・題名が一意に一致する作品の ID に置き換えます（週次の更新でも実行します）。新しい作品は、所蔵者のファイルに項目を足します。
- 所蔵者の識別子は、紐解く絵巻物サイトの `holderId` に合わせています。未確認のキーは、確認できた時点で実在の ID に置き換わることがあります（その場合、旧 ID は引けなくなります）。

### 所蔵者ごとの作品一覧（`dist/holders/`）

利用側が作品を探すための入口です。作品名による検索は DB では行いません（表記ゆれや同名の派生品が多いため）。所蔵者ごとの一覧から、利用側が読み（`kana`）や題名で探してください。

| パス | 内容 |
| --- | --- |
| `GET /holders/index.json` | 所蔵者の一覧（識別子、名前、作品数、一覧のパス） |
| `GET /holders/{所蔵者}.json` | その所蔵者の作品の一覧。作品ごとに `id`、`lookup`（展示履歴の `by_base_id` のパス）、題名、読み、指定、員数など |

`tnm`、`kyohaku`、`narahaku`、`kyuhaku`、`shozokan`、`nabunken`、`tobunken` は、ColBase などの作品メタデータ（`data/{機関}/metadata.json`）の全件です（東博は約 38 MB）。解説文・画像は含まず、題名・指定・員数・作者・時代・材質・法量・銘文などの事実だけです。

読みのうち `kana_source` が `inferred` のものは、資料で確認していない推定です。

### 出典

国宝の情報は、「国指定文化財等データベース」（文化庁）（https://kunishitei.bunka.go.jp/）（2026年12月7日に利用）を加工して作成しています（[code4heritage/national-treasures-of-fine-arts](https://github.com/code4heritage/national-treasures-of-fine-arts) 経由）。取り込んでいるのは名称・員数・所有者などの事実だけで、解説文や画像は含みません。[文部科学省ウェブサイト利用規約](https://www.mext.go.jp/b_menu/1351168.htm)は、数値データや簡単な表は著作権の対象ではないとしています。出典の表記は残します。

## MCP サーバー（AI から聞く）

AI に「信貴山縁起絵巻の展示履歴は？」のように聞くと答えられるようにする MCP サーバーです。公開している JSON を読むだけで、必要なのは Python 3 だけです（追加のパッケージは不要）。

Claude Code への登録（リポジトリのルートで実行）:

```bash
claude mcp add --scope user museum-exhibitions -- python3 "$PWD/mcp_server/server.py"
```

ほかのクライアントでは、`python3 /path/to/mcp_server/server.py` を stdio の MCP サーバーとして登録します。

| ツール | 内容 |
| --- | --- |
| `search_works` | 作品名・読み・所蔵者・作者で作品を探す |
| `get_history` | 作品の展示履歴と展示予定を新しい順に返す |

手元で生成した `dist/` を読ませる場合は、環境変数 `MUSEUM_DB_DIR` にそのパスを指定します。検索は `dist/search.json`（`build_index.py` が生成）を使います。

### URL で登録する（HTTP 版）

`worker/` は Cloudflare Workers（無料プランを想定）で動く Streamable HTTP 版です。認証は不要です。

- MCP: `/mcp`
- 検索（GET）: `/api/search?q=信貴山縁起&limit=20`
- 履歴（GET）: `/api/history?work=by_base_id/shigisan/000439.json&limit=30&offset=0`

MCP の URL は `https://japan-museum-exhibition-db.chakkun1121.com/mcp`、API は同じホストの `/api/…` です。Cloudflare の Workers Routes（`chakkun1121.com`）で `/mcp` と `/api/*` を Worker に回しています。ほかのパスは静的な公開サイトのままです。

無料プランは CPU 時間が短いので、ビルド時に作る分割索引（`scripts/search_index.py`）を必要な分だけ読みます。データは公開サイトから読むため、データの更新では再デプロイは不要です。該当件数は `total_is_estimate` が付くとき概数です。

`worker/` を変更して main に push すると、`.github/workflows/deploy_worker.yml` がデプロイします。最初の一度だけ、次を設定してください。

1. Cloudflare の Workers & Pages で `japan-museum-exhibition-db` という Worker を作る
2. Manage Account → API Tokens で、「Specified Workers」にこの Worker を選んだ **Editor** のトークンを作る
3. リポジトリの Settings → Secrets and variables → Actions に `CLOUDFLARE_API_TOKEN` と `CLOUDFLARE_ACCOUNT_ID` を登録する

## データの出典

`data/` の各ファイルの `source_url` に、その展覧会の出典ページを記録しています。館ごとの取得元は次のとおりです。取り込むのは作品名・員数・所蔵者・会期などの事実情報だけで、作品解説文・画像は含みません。各サイトの利用条件は、取得元のサイトでご確認ください。

### 展示履歴

| 機関コード | 館 | 収録している展示 | 出典（取得元） | 備考 |
| --- | --- | --- | --- | --- |
| `tnm` | 東京国立博物館 | 総合文化展の展示一覧、特別展・特別企画の出品目録 | [tnm.jp](https://www.tnm.jp/)（展示一覧ページ、特別展の出品目録・作品リスト） | 週次で自動取得 |
| `narahaku` | 奈良国立博物館 | 名品展、特別展・特別陳列 | [narahaku.go.jp](https://www.narahaku.go.jp/)（展覧会ページ、出品目録 PDF） | 名品展は週次で自動取得 |
| `kyohaku` | 京都国立博物館 | 名品ギャラリー、特別展・特集展示 | [kyohaku.go.jp](https://www.kyohaku.go.jp/)（展覧会ページ、月別の展示作品一覧、出品目録 PDF） | 名品ギャラリーは週次で自動取得 |
| `kyuhaku` | 九州国立博物館 | 文化交流展示、特別展 | [kyuhaku.jp](https://www.kyuhaku.jp/)、[collection.kyuhaku.jp](https://collection.kyuhaku.jp/)（収蔵品ギャラリー） | 文化交流展示の一部は [Wayback Machine](https://web.archive.org/) の保存ページから取得（`archived_from_wayback: true`）。週次で自動取得 |
| `shozokan` | 皇居三の丸尚蔵館 | 展覧会（出品目録） | [shozokan.nich.go.jp](https://shozokan.nich.go.jp/)（出品目録 PDF、これまでの展覧会） | 展示替えごとの前期・中期・後期を区別 |
| `osakashibi` | 大阪市立美術館 | 特別展・企画展示のうち、公式サイトに出品目録（作品リスト PDF）が公開されていて取り込めたもの | [osaka-art-museum.jp](https://www.osaka-art-museum.jp/)（展覧会ページ、出品目録 PDF） | 取り込めた展覧会のみ（一部）。展示替えの期間は目録の記載による |
| `moco` | 大阪市立東洋陶磁美術館 | 特別展・企画展・特集展示のうち、出品リスト（PDF）が取り込めたもの | [moco.or.jp](https://www.moco.or.jp/)（過去の展覧会ページ、作品リスト PDF） | 一部。画像だけの作品リストは未取り込み。日本の作品を含む展覧会は目録全体を収録 |
| `rekihaku` | 国立歴史民俗博物館 | 企画展示のうち、展示資料目録・展示替え一覧（PDF）が取り込めたもの | [archive.rekihaku.ac.jp](https://archive.rekihaku.ac.jp/)（過去の企画展示ページ、展示資料目録 PDF） | 一部。展示替え一覧の展覧会は一覧に載った資料のみ |
| `shigisan` | 朝護孫子寺 霊宝館 | 国宝・信貴山縁起絵巻の特別公開（里帰り）。毎年秋に1巻ずつ | [祈りの回廊](https://inori.nara-kankou.or.jp/)（奈良県）、[朝護孫子寺](https://www.sigisan.or.jp/)、[Wayback Machine](https://web.archive.org/) の保存ページ | 2019年以降の確認できた年のみ。年ごとに1ファイル |
| `nezu` | 根津美術館 | 展覧会 | [nezu-muse.or.jp](https://www.nezu-muse.or.jp/) | |
| `fujita` | 藤田美術館 | 展覧会 | [fujita-museum.or.jp](https://fujita-museum.or.jp/)、旧サイトの Wayback 保存ページ | 週次で自動取得。過去分の多くは Wayback |
| `gotoh` | 五島美術館 | 展覧会（源氏物語絵巻などの特別展示を含む） | [gotoh-museum.or.jp](https://www.gotoh-museum.or.jp/)（出品目録 PDF）、国立新美術館アートコモンズ | 2000〜2018年は公式に目録がなく、一部のみ収録（[調査未了](https://github.com/chakkun1121/japan-museum-exhibition-db/issues/25)） |
| `tokugawa` | 徳川美術館 | 展覧会 | [tokugawa-art-museum.jp](https://www.tokugawa-art-museum.jp/)、国立新美術館アートコモンズ | |
| `idemitsu` | 出光美術館 | 展覧会 | 国立新美術館アートコモンズ、Wayback 保存ページ | 2025年1月から休館中。一部の回は目録の全件が未収録（[調査未了](https://github.com/chakkun1121/japan-museum-exhibition-db/issues/25)） |
| `eisei` | 永青文庫 | 展覧会 | [eiseibunko.com](https://www.eiseibunko.com/) | |
| `seikado` | 静嘉堂文庫美術館 | 展覧会 | [seikado.or.jp](https://www.seikado.or.jp/) | |
| `hosomi` | 細見美術館 | 展覧会（作品リスト） | [emuseum.or.jp](https://www.emuseum.or.jp/)（作品リスト PDF） | 収録作業中。一部の展覧会のみ |
| `yamato` | 大和文華館 | 展覧会 | [近鉄グループ（大和文華館のページ）](https://www.kintetsu-g-hd.co.jp/)、国立新美術館アートコモンズ | |
| `okura` | 大倉集古館 | 展覧会 | [shukokan.org](https://www.shukokan.org/)（作品リスト PDF）、国立新美術館アートコモンズ | 2013年以前は公式に目録がなく、一部のみ収録（[調査未了](https://github.com/chakkun1121/japan-museum-exhibition-db/issues/25)） |
| `moa` | MOA美術館 | 展覧会 | [moaart.or.jp](https://www.moaart.or.jp/) | 収録は順次拡充中 |
| `senoku` | 泉屋博古館（京都・東京） | 展覧会 | [sen-oku.or.jp](https://sen-oku.or.jp/) | 収録は順次拡充中 |
| `ryukoku` | 龍谷ミュージアム | 展覧会 | [museum.ryukoku.ac.jp](https://museum.ryukoku.ac.jp/) | 収録は順次拡充中 |
| `bunpaku` | 京都文化博物館 | 特別展・総合展示 | [bunpaku.or.jp](https://www.bunpaku.or.jp/) | 収録は順次拡充中 |
| `fukuda` | 福田美術館 | 展覧会 | [fukuda-art-museum.jp](https://fukuda-art-museum.jp/) | 収録は順次拡充中 |
| `fukuyama` | ふくやま美術館 | 展覧会 | [福山市のサイト](https://www.city.fukuyama.hiroshima.jp/) | 収録は順次拡充中 |
| `ishikawa` | 石川県立美術館 | 展覧会 | [ishibi.pref.ishikawa.jp](https://www.ishibi.pref.ishikawa.jp/) | |
| `geidai` | 東京藝術大学大学美術館 | 展覧会（巡回・共催展を含む） | [museum.geidai.ac.jp](https://museum.geidai.ac.jp/) | 収録は順次拡充中 |
| `ccma` | 千葉市美術館 | コレクション選（常設展示室） | [ccma-net.jp](https://www.ccma-net.jp/)（会期ページ、出品リスト PDF） | 2020年7月以降。明治以前と確認できた作品のみ。週次で自動取得 |
| `hosa` | 名古屋市蓬左文庫 | 展覧会（出品リスト） | [housa.city.nagoya.jp](https://housa.city.nagoya.jp/)（出品リスト PDF） | 一部（[調査未了](https://github.com/chakkun1121/japan-museum-exhibition-db/issues/108)）。徳川美術館との共催展は `tokugawa` に収録し、ここには含めない |
| `fujibi` | 東京富士美術館 | 館蔵品展 | [fujibi.or.jp](https://www.fujibi.or.jp/)（出品リスト PDF） | 一部（[調査未了](https://github.com/chakkun1121/japan-museum-exhibition-db/issues/112)） |
| `kobecity` | 神戸市立博物館 | コレクション展示 | [kobecitymuseum.jp](https://www.kobecitymuseum.jp/) | 一部（[調査未了](https://github.com/chakkun1121/japan-museum-exhibition-db/issues/107)） |
| `sendai` | 仙台市博物館 | 常設展 | [city.sendai.jp/museum](https://www.city.sendai.jp/museum/) | 2026年度の夏・冬のみ（[調査未了](https://github.com/chakkun1121/japan-museum-exhibition-db/issues/106)） |
| `mitsui` `shokokuji` `hayashibara` `edotokyo` `fukuoka` `kochi` | 三井記念美術館、相国寺承天閣美術館、林原美術館、江戸東京博物館、福岡市博物館、高知城歴史博物館 | 展覧会（2026年度の一部。`mitsui` は2022年度以降と予定） | 各館の公式サイト（`source_url`） | `mitsui` 以外は一部の作品のみ。`mitsui` の予定は予告に作品名がある分のみ（開催中の出品目録は週次で取得） |
| `hokkaido` `izura` `yamanashi` `nagasaki` | 北海道立近代美術館、茨城県天心記念五浦美術館、山梨県立美術館、長崎県美術館 | 他館の所蔵品が巡回した展覧会 | 国立新美術館アートコモンズ、皇居三の丸尚蔵館の「これまでの展覧会」 | 他館の所蔵品が巡回した展覧会。確認できた出品を収録（[調査未了](https://github.com/chakkun1121/japan-museum-exhibition-db/issues/25)） |

過去分のうち、館のサイトに目録が残っていない展覧会は、[国立新美術館アートコモンズ](https://www.nact.jp/artcommons/)（展覧会情報）を出典にし、館の公式ページと一致した範囲で収録しています。出典の信頼度は展覧会ごとに異なります。

### 作品の情報（所蔵先・メタデータ・ID）

| データ | 出典 | 備考 |
| --- | --- | --- |
| 国宝の所蔵先（`data/holdings/{所蔵者}.json`） | 「国指定文化財等データベース」（文化庁）（https://kunishitei.bunka.go.jp/）。[code4heritage/national-treasures-of-fine-arts](https://github.com/code4heritage/national-treasures-of-fine-arts) 経由 | 上の[所蔵先データと ID](#所蔵先データと-id)と、下の「出典」を参照 |
| まほろばコレクション掲載の絵巻（`data/holdings/{所蔵者}.json` に統合） | [まほろばコレクション](https://www.nara-wu.ac.jp/aic/gdb/mahoroba/)（奈良女子大学が奈良国立博物館などと共同で公開） | 大学は公開元で、所蔵者ではありません。所蔵者は `holder` の寺社などです |
| 国立文化財機構などの作品メタデータ（`data/*/metadata.json`） | [ColBase](https://colbase.nich.go.jp/) の全作品一覧（東博・京博・奈良博・九博・東文研・奈文研） | 作品解説文・画像・音声は除外 |
| 皇居三の丸尚蔵館の作品メタデータ | ColBase と皇居三の丸尚蔵館の公式サイト | `sources` で出典を区別 |
| 読み（`kana`） | 各項目の `kana`。`kana_source` が `inferred` のものは推定 | |

## dist/ の生成方法

`dist/` は `data/*/exhibitions/*.json` と `data/*/special_exhibitions/*.json`（中止された展覧会と `index.json` を除く。フォルダは自動で検出）から `scripts/build_index.py` で生成する **自動生成物** です。手動で編集しないでください。
`.gitignore` に含まれており、リポジトリにはコミットされません（GitHub Pages のデプロイ時にのみ生成・公開されます）。

```bash
python3 scripts/build_index.py
```

- 標準ライブラリのみで動作します（追加のインストールは不要です）。
- `static/llms.txt` を `dist/llms.txt` にコピーします（AI 向けの案内）。
- 実行のたびに `dist/` を作り直します。
- 生成結果の件数は標準エラー出力に表示されます。

## データの検証

```bash
python3 scripts/validate_schemas.py
```

`data/*/exhibitions/` と `data/*/special_exhibitions/` を形式ごとのスキーマで検証します（東博の旧形式 `data/tnm/exhibitions/` は `schemas/tnm_legacy_exhibition.schema.json`、それ以外は `schemas/raw_exhibition.schema.json`）。違反があれば終了コード 1 です。ID の付け替えは `python3 scripts/holdings/apply_ids.py`（`--dry-run` で確認のみ）です。

## データの更新タイミング

毎週水曜 12:00（JST）に `weekly.yml` が、各館の更新 → 特別展チェック → サイト公開の順に1回で実行します。各ワークフローは単独でも手動実行できます。

| ワークフロー | 内容 |
| --- | --- |
| `weekly.yml` | 週次の親ワークフロー（水曜 12:00）。下の各ワークフローを呼び出し、最後に `build_publish.yml` で `dist/` を再生成して GitHub Pages にデプロイする。`main` への push だけでは公開されない |
| `update_tnm.yml` | 東博の展示一覧を取得して `data/` をコミット |
| `update_narahaku.yml` | 奈良博 名品展の展示品一覧を取得 |
| `update_kyuhaku.yml` | 九博 文化交流展示の展示作品一覧を取得 |
| `update_kyohaku.yml` | 京博 名品ギャラリーの展示作品一覧を取得 |
| `update_fujita.yml` | 藤田美術館の展示一覧を取得 |
| `update_tokugawa.yml` | 徳川美術館 名品コレクション展示室（常設）の出品リストを取得 |
| `update_ccma.yml` | 千葉市美術館 コレクション選（常設）の出品リストを取得 |
| `check_special.yml` | 未収録の展覧会を GitHub issue（`missing-exhibition`）にする |

特別展の出品リストは自動では取得しません（目録の体裁が展覧会ごとに違うため）。`check_special.yml` は各館の展覧会一覧を調べ、会期（開始日・終了日）が一致するデータがないものを issue にします。同じ会期の収録済みデータが追加されると issue は自動で閉じます。`list_status` に部分収録や目録未発見が明記された場合は閉じません。状態が未記載の既存データは収録済みとして扱います。対象は、東博・奈良博・京博・九博の特別展、三の丸尚蔵館の展覧会と、根津・徳川・静嘉堂・永青文庫・大和文華館・泉屋博古館・MOA・大倉集古館・京都文化博物館・細見・龍谷ミュージアム・大阪市立美術館・石川県立美術館の展覧会です（国立以外の一覧の読み方は `scripts/special/listers.py`）。収録対象外（近現代・外国美術）の展覧会も issue になるので、不要なものは閉じてください（閉じた issue は作り直しません）。

## 既知の制限

- **対象：** 明治期以前の作品が対象で（[対象とする作品](#対象とする作品)）、展示会場は[データの出典](#データの出典)の表の館です。館ごとに収録している期間・展覧会の種類（常設・特別展）が違います。東京国立博物館の特別展は、2004年以降のうち作品リストが確認できたものを収録し、確認できなかったものは issue に記録しています。
- **ID の更新：** 管理番号のない作品の ID のうち `unverified` のものは、読みから作った仮のキーです。公開DBの作品IDが確認できた時点で置き換わり、旧 ID は引けなくなります。
- **未実装フィールド：** 常設の展示一覧由来の履歴では `exhibition_title`、`is_special`、`volume_or_part`、`scene_note` が `null` です。
- **名寄せ未適用：** `alias_group` は常に `null` で、`by_alias` は生成されません（`mappings/aliases.json` が未作成）。
- **備考欄の扱い：** `raw_note` は展示ページの備考欄をそのまま保存したものです。`build_index.py` は `raw_note` を解釈せず、各作品の `start_date` / `end_date` をそのまま使います。備考欄から個別会期を読み取る処理は、この API 側では行っていません。
- **著作権：** 作品解説文・学芸員コメントなどの本文は収録していません。収録するのは管理番号・作品名・所蔵者・展示情報などの客観的な事実情報のみです。

## 免責事項

- 本データベースは**ベータ版**です。エンドポイント・レスポンス形式・収録範囲は予告なく変更することがあります。
- 各館の公開情報からできるだけ網羅的に収集していますが、**すべての展示を収録しているわけではありません**。取得できていない展示・会期、取り込みの誤りが含まれる可能性があります。
- 会期（`start_date` / `end_date`）は展示ページに記載された期間です。展示替え・場面替えにより、実際に展示されていた期間と異なる場合があります。
- 正確な情報は、各館の公式サイト（各履歴の `source_url`）でご確認ください。本データの利用によって生じた損害について、作成者は責任を負いません。
- 各館とは関係のない非公式のデータベースです。

## ライセンス

TODO：データのライセンス表記を追記してください（公開方針として CC0 を予定）。
