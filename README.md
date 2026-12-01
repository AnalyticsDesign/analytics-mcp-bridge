# Analytics MCP Bridge

GA4とBigQueryを、同じリモートMCP接続から分析するためのセルフホスト型プロトタイプです。技術検証・デモ用に配布しています。

- 利用者はGoogleアカウントでログインします。管理者が分析対象を選んで公開し、データソースへの接続権限はサーバー側で管理します。
- GA4では公開プロパティの集計とメタデータ取得、BigQueryでは公開済みの定型SQLと公開ビューへの限定的な自由SQLを使えます。
- **セマンティックレイヤー**をデータソースごとに持たせられます。GA4プロパティのイベント・指標の意味や、BigQueryの公開ビュー・定型SQLの粒度、キー、集計ルールなどを公開できます。AIクライアントは同じMCP接続から対象の定義を取得し、集計条件の選択や結果の解釈に使えます。

## 管理者ができること

| 項目 | 操作 |
| --- | --- |
| 利用者 | Googleアカウントで招待し、一般利用者・管理者の役割を設定する。本人確認の候補を承認・拒否し、利用を停止・再開できる。停止時は既存の接続資格情報も失効する。 |
| GA4 | 読取権限のあるプロパティから対象を選び、登録利用者に公開する。公開解除は以後のMCP要求に反映される。 |
| BigQuery | 構成済みの接続を登録し、有効化・無効化する。自由SQLで参照できるビューを選んで公開・解除できる。 |
| 定型SQL | SQLと型付きパラメータを登録し、ドラフトを試行してから公開する。公開したクエリは、AIクライアントから再利用できる。 |
| セマンティックレイヤー | 会社共通、接続別、GA4プロパティ別、BigQueryの公開ビュー・定型SQL別の定義書を取り込み、差分を確認して公開する。公開履歴を確認し、過去版への切り戻しや公開解除もできる。 |
| 分類・取得記録 | リソースを会社別に分類して検索できるようにする。GA4のカスタム定義や観測イベントの取得結果は、共有定義とは別に保存できる。 |

公開したデータソースは、同じ環境の有効な登録利用者全員が利用できます。運用者は、適切な権限でCloud Loggingから実行・管理操作の監査記録を確認できます。

## 既存のサーバーに接続する

1. 管理者にGoogleアカウントの招待と、サーバーのHTTPS MCP URLを依頼します。
2. Streamable HTTPとOAuthに対応したMCPクライアントに、受け取ったURLを登録します。URLはサーバーの固定originに `/mcp` を付けたものです。
3. ブラウザでGoogleアカウントを確認して同意します。接続後、公開されているデータソースをAIに尋ねて動作を確認します。

Codex CLIでの設定例。環境変数 `ORIGIN` を管理者から受け取ったサーバーのHTTPS originに設定して実行します。

```sh
codex mcp add analytics-bridge --url "$ORIGIN/mcp"
codex mcp login analytics-bridge --oauth-client-registration dcr
```

ChatGPT Webでは、MCP Appを追加できる環境で同じMCP URLとOAuthを指定します。

## 自分の環境に構築する

Cloud Run、Firestore、Google OAuth、対象データを読むサービスアカウントを設定します。操作・権限モデルは製品仕様、セットアップと動作確認の手順は構築ガイドに記載しています。 [製品仕様](docs/specification.md)・[導入・構築ガイド](docs/deployment-guide.md)・[セマンティックレイヤーの設定と利用](docs/semantic-layer.md)

## ライセンス

このリポジトリの自作コードと文書はMITライセンスです。Google Analytics MCPはビルド時に固定コミットを取得するApache-2.0の依存です。上流との互換性確認に使う `upstream-manifest.json` は、同コミットのツール契約から取得したメタデータを含みます。 [MITライセンス](LICENSE)・[Google Analytics MCP](https://github.com/googleanalytics/google-analytics-mcp/tree/7df9ffe45ded970ed5d3950cc035b6556ad31a9f)・[上流のライセンス](licenses/google-analytics-mcp.txt)
