# Analytics MCP Bridge 製品仕様

Analytics MCP Bridgeは、管理者が公開したGA4とBigQueryのデータを、AIクライアントから分析するためのリモートMCPです。Googleアカウントで利用者を確認し、データへの権限と組織固有の分析定義をサーバー側で管理します。

## 提供する利用体験

- 利用者は管理者の招待を受け、対応するAIクライアントへリモートMCP URLを登録し、Googleアカウントで本人確認・同意する。利用者側でGA4の閲覧権限、GCPプロジェクト、サービスアカウント鍵、上流用OAuthクライアントを用意する必要はない。Google OAuth設定と上流のデータ権限は導入者が管理する。
- 管理者は利用者、データ接続と公開範囲、会社共通・GA4プロパティ別の公開定義を中央で管理する。1環境1組織で、公開データは有効な登録利用者に共有する。会社とリソースの関連づけは検索用の分類であり、閲覧権限を付与しない。定義の公開範囲もこの共有モデルに従う。
- AIクライアントは接続と操作を実行時に探索できる。固定ツールの下に接続や操作を追加した場合、同じ接続先・会話から追加分を再探索できる。クライアントはリモートMCPのStreamable HTTPと、サーバーが許可するOAuthクライアント登録方式に対応する必要がある。

## 認証・認可・データ経路

```mermaid
flowchart LR
    C["AIクライアント"] -->|"Bridge OAuth / MCP"| G["公開Gateway"]
    A["管理者ブラウザ"] -->|"/admin"| G
    G <-->|"Google OIDCで本人確認"| I["Google"]
    G <-->|"利用者・公開状態・定義・監査outbox"| F["Firestore"]
    G -->|"GA読取SAの短期token / loopback"| S["公式Analytics MCP sidecar"]
    S --> GA["GA4"]
    G -->|"GA Admin API補完"| GA
    G -->|"用途別SAの短期token"| B["BigQuery"]
    T["Cloud Scheduler"] -->|"OIDC / 内部flush"| G
    G --> L["Cloud Logging"]
```

Google OIDCは `openid email` で本人を確認し、招待記録と検証済みのissuer・subjectを紐付ける。Googleがメールを権威的に検証できない外部メールは管理者承認を経る。MCP用にはGatewayが認可コード・PKCEとリソースの束縛を検証してBridge資格情報を発行する。クライアント登録も許可済み規則に従う。管理画面は別の管理セッションとCSRF検証を使う。

一覧・検索・実行・結果取得で現時点の利用資格と公開状態を適用する。実行は操作キー・版・引数・対象をサーバーで検証してから受け付ける。停止は既存資格情報を失効させ、利用再開後は再ログインを要する。公開解除は以後の要求に反映される。最後の有効な管理者は停止・降格できない。

上流アクセスは短期のサーバー側資格情報に限る。GA4のアクセス範囲は読取SAのViewer権限とBridgeの明示公開の積集合。BigQueryは接続ごとに実行先プロジェクト、ロケーション、処理量上限、定型クエリ用SA、自由SQL用SAを固定する。

## MCPインターフェース

| ツール | 契約 |
| --- | --- |
| `bridge_list_connections` | 公開中で利用可能な接続を列挙。検索語・ページ指定は任意。 |
| `bridge_search_operations` | 接続内の操作を検索。操作キー、版、説明、入力スキーマなどを取得。 |
| `bridge_run_operation` | 発見した接続ID・操作キー・版、引数を指定。非同期ジョブには要求キーも必要。同期結果または非同期結果の参照を返す。 |
| `bridge_get_result` | 同じ利用者・接続で保存済みの結果参照を取得し、必要に応じてページを読む。 |

各接続の共通操作では公開リソースを列挙し、会社別または未分類で検索できる。操作が無効・更新済みの場合は現行カタログを再検索する。期限切れ・利用範囲変更は結果取得にも適用する。APIの部分結果やデータ品質の警告は回答へ引き継ぎ、空行を指標値ゼロと解釈しない。

| 接続 | 提供する操作 |
| --- | --- |
| GA4 | 公開プロパティ一覧、プロパティ情報、通常・リアルタイムレポート、キーイベント、カスタム定義、観測イベント、公開コンテキスト。具体的な対象・入力は操作カタログが返す。 |
| BigQuery | 管理者が公開した定型クエリ `query.<id>` と公開ビューに対する `sql.submit`。SQL投入と結果取得を分ける。 |

自由SQLは限定文法の単一SELECTで、列・基本集計、条件、集計順序、最大1つのJOINなどに限る。参照できるのは公開ビューで、上流でも用途別SAとAuthorized Viewの権限を適用する。定型SQLは管理者が型付きパラメータと説明を与えて版を公開し、定型用SAの権限内で動く。定型クエリの公開によって自由SQLの参照先は増えない。BigQueryのクエリは処理量を事前評価し、再送時は同じ要求キーに対応するジョブを照合する。GA4とBigQueryを同じ質問で別々に取得することは可能。データソース横断JOINエンジンは本仕様の対象外。

### 固定ツールの入出力

| ツール | 必須入力 | 任意入力 | 成功結果 |
| --- | --- | --- | --- |
| `bridge_list_connections` | なし | `query, cursor, limit` | `connections, next_cursor` |
| `bridge_search_operations` | `connection_id` | `query, cursor, limit` | `operations, next_cursor` |
| `bridge_run_operation` | `connection_id, operation_key, version, arguments` | `request_key`。ジョブ実行時は必須 | 共通実行結果 |
| `bridge_get_result` | `connection_id, result_ref` | `cursor, limit` | 共通実行結果 |

入力と出力の外側はオブジェクト。未定義キーは拒否する。文字列入力は空文字不可、`limit` は1〜100の整数、`arguments` はオブジェクト。接続一覧の各要素は `connection_id, name, kind, description`。操作一覧の各要素は `connection_id, operation_key, version, description, arguments_schema, example, result_description, mode`。全フィールド必須で、`arguments_schema` と `example` はオブジェクト、`mode` は `inline|job`、他は空でない文字列。一覧の `next_cursor` は文字列またはnull。

共通実行結果では `status`（`pending|complete|partial`）と `warnings`（空でない文字列の配列。警告なしは空配列）が必須。必要に応じて `data`（オブジェクト）、`result_ref`（空でない文字列）、`next_cursor`（文字列またはnull）を返す。ジョブ投入後は返却された参照で経過と結果を確認する。ツールでは読取専用・非破壊・外部通信ありを注釈で表す。操作エラーはMCPの `isError` を使い、無効なBearerはHTTP層で拒否する。

## セマンティックレイヤー

共有できるのは、組織の用語・業務背景と、GA4のイベント・ディメンション・指標の意味、API名、適用期間、注意点など。管理者がJSONを取り込み、差分を確認して不変版を公開する。公開ポインターを変更して版を切り戻せる。GA4から取得した観測値・設定一覧は別の取得記録であり、定義に自動反映しない。

分析時はAIが `context.get` を探索し、対象プロパティの会社共通版・個別版を取得する。対象期間に適用される定義を選んでGA4操作の引数と結果の解釈に使い、定義版と注意点を回答に添える。未設定なら `data.context_status=not_configured` となり、通常のGA4集計は可能。文書は分析用の参照情報であり、自動の指標計算、競合解消、各回答での参照や解釈の正しさは保証しない。BigQueryでは公開ビューと説明・型付き引数付きの定型SQLで再利用可能な集計を提供できる。

## 状態・監査・復旧

Firestoreを共有状態の正本とし、認可・公開状態をインスタンスのメモリーに閉じ込めない。公開変更は期待リビジョンを照合する。実行受付・監査の永続化に失敗した場合は上流へ進まない。監査には操作ID、内部利用者ID、操作・対象と成否を記録し、資格情報・本文を除く。Schedulerの認証付きflushで監査を専用Cloud Loggingバケットへ配送する。PITR・バックアップからの復旧は非公開の状態で行い、旧資格情報を失効させてから入口を戻す。
