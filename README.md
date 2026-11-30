# Analytics MCP Bridge

GA4とBigQueryを、同じリモートMCP接続から分析するためのセルフホスト型プロトタイプです。技術検証・デモ用に配布しています。

- 利用者はGoogleアカウントでログインします。管理者が分析対象を選んで公開し、データソースへの接続権限はサーバー側で管理します。
- GA4では公開プロパティの集計とメタデータ取得、BigQueryでは公開済みの定型SQLと公開ビューへの限定的な自由SQLを使えます。
- 管理者が登録した業務用語や指標定義を、AIクライアントがMCP経由で参照できます。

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

Cloud Run、Firestore、Google OAuth、対象データを読むサービスアカウントを設定します。操作・権限モデルは製品仕様、セットアップと動作確認の手順は構築ガイドに記載しています。 [製品仕様](docs/specification.md)・[導入・構築ガイド](docs/deployment-guide.md)

## ライセンス

このリポジトリの自作コードと文書はMITライセンスです。Google Analytics MCPはビルド時に固定コミットを取得するApache-2.0の依存です。上流との互換性確認に使う `upstream-manifest.json` は、同コミットのツール契約から取得したメタデータを含みます。 [MITライセンス](LICENSE)・[Google Analytics MCP](https://github.com/googleanalytics/google-analytics-mcp/tree/7df9ffe45ded970ed5d3950cc035b6556ad31a9f)・[上流のライセンス](licenses/google-analytics-mcp.txt)
