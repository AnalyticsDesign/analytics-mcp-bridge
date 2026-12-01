# セマンティックレイヤーの設定と利用

Analytics MCP Bridgeのセマンティックレイヤーでは、業務用語や計測・集計のルールをデータソースに紐付けられます。管理者が定義を公開すると、AIは集計する前に同じMCP接続から対象の定義を取得し、適切なイベント、列、期間、集計方法を選べます。

## 定義する対象を選ぶ

| 対象 | 定義する内容 | 形式 |
| --- | --- | --- |
| 会社共通 | 業務背景、用語、指標の解釈に共通する注意 | v1.0 |
| GA4プロパティ | イベント・ディメンション・指標の意味、API名、適用期間 | v1.0 |
| 接続 | タイムゾーンや通貨の既定値 | v2.0 |
| BigQueryの公開ビュー | 行の粒度、キー、日付列、集計軸、集計ルール、公開ビュー同士の関係 | v2.0 |
| BigQueryの公開定型SQL | 対象のクエリ版、引数の型、結果行の粒度、指標の意味と集計方法 | v2.0 |

必要な対象から1件ずつ登録できます。会社共通の定義は、登録利用者全員と共有できる内容にします。リソース別の定義を登録する前に、その対象がBridgeで公開されていることを確認します。

## 定義書を作る

以下は架空の例です。1対象につきUTF-8のJSONファイルを1件作成します。ファイルの上限は256 KiBです。対象IDは公開接続・リソース一覧や操作カタログで確認してください。

### 会社共通とGA4

会社共通の業務用語の例です。

```json
{
  "schema_version": "1.0",
  "document_kind": "company",
  "company": {
    "name": "架空ストア",
    "business_context": "オンラインで商品を販売する。",
    "terminology": [
      {
        "term": "資料請求完了",
        "meaning": "資料請求フォームの送信が完了したこと。"
      }
    ]
  }
}
```

GA4では、対象プロパティのIDを `properties/<ID>` の形式で指定します。以下の例では、業務用語に対応するイベント名を記録します。ディメンションや指標には、GA4のレポートで使用するAPI名を記載します。

```json
{
  "schema_version": "1.0",
  "document_kind": "resource",
  "target": {
    "connector_id": "ga4-main",
    "kind": "ga4_property",
    "external_id": "properties/123456789"
  },
  "definitions": [
    {
      "id": "request_complete",
      "kind": "event",
      "selector": {
        "event_name": "request_complete"
      },
      "meaning": "資料請求フォームの送信が完了したときに記録する。"
    }
  ]
}
```

### BigQuery接続と公開ビュー

接続共通の例です。`connection_id` をBridgeに登録した接続IDに置き換えます。

```json
{
  "schema_version": "2.0",
  "scope": "connection",
  "connection_id": "sales",
  "defaults": {
    "time_zone": "Asia/Tokyo",
    "currency": "JPY"
  }
}
```

公開ビューの例です。`target.external_id` にはビューの完全修飾名を指定します。

```json
{
  "schema_version": "2.0",
  "scope": "resource",
  "connection_id": "sales",
  "target": {
    "kind": "bigquery_view",
    "external_id": "demo-project.sales.items"
  },
  "grain": "注文明細1件",
  "keys": [
    "order_id",
    "line_id"
  ],
  "date_field": "order_date",
  "dimensions": [
    "product_id"
  ],
  "metrics": [
    {
      "id": "product_sales",
      "meaning": "商品別税抜売上",
      "field": "line_amount",
      "aggregation": "sum",
      "unit": "JPY",
      "effective_period": {
        "start": "2026-01-01",
        "end": null
      }
    }
  ]
}
```

`grain` は1行が何を表すか、`keys` はその行を識別する列、`date_field` は集計期間を判定する列です。例えば1行が注文明細なら、商品別の売上には明細金額を合計します。注文全体の金額が各明細に入っている場合、それを足すと二重計上になります。

平均注文単価のような比率は `aggregation` に `ratio_of_sums` を使い、`numerator` と `denominator` に加算できる列を指定します。期間の売上合計を注文数合計で割って求めます。適用期間はデータ上の日付で両端を含み、終了未定なら `end` を `null` にします。

### BigQueryの公開定型SQL

`target.external_id` はカタログにある操作名から `query.` を除いたIDです。`target.version` と `parameters` は、公開中の操作から取得した版と引数の型に合わせてください。例の版は仮の値です。

```json
{
  "schema_version": "2.0",
  "scope": "resource",
  "connection_id": "sales",
  "target": {
    "kind": "bigquery_query",
    "external_id": "product_sales",
    "version": "2"
  },
  "grain": "商品1件・指定期間",
  "keys": [
    "product_id"
  ],
  "parameters": {
    "start_date": "DATE",
    "end_date": "DATE"
  },
  "dimensions": [
    "product_id"
  ],
  "metrics": [
    {
      "id": "product_sales",
      "meaning": "指定期間の各商品の税抜売上。注文日で両端を含む。",
      "field": "sales_jpy",
      "aggregation": "sum",
      "unit": "JPY",
      "effective_period": {
        "start": "2026-01-01",
        "end": null
      }
    }
  ]
}
```

## 管理画面で公開する

1. 管理者として `/admin` にログインし、「定義書」を開きます。
2. JSONを選び、「取り込んで確認する」を押します。取り込みが成功すると版IDが発行されます。
3. 対象と公開中の版との差分を確認します。更新は対象の定義書全体を置き換えるため、残したい定義が削除に含まれていないか確認します。
4. 「この版を公開する」で確定します。「現在の公開版」と「公開履歴」で、取り込んだ版IDが公開されたことを確認します。

以前の定義に戻す場合は公開履歴から「切り戻し内容を確認」して確定します。「定義書の公開を解除」で共有を停止できます。GA4の観測結果を保存する場合は、別の画面にある「取得記録」を使います。

## AIから取得して確認する

例えば、次のようにAIに依頼します。

> 売上分析の接続を選び、注文明細ビューの公開定義を取得してください。定義版、1行の粒度、商品別売上の集計に使う列と集計方法を示してください。

MCPの固定ツールを直接確認する場合は、`bridge_list_connections` で接続を選び、`bridge_search_operations` から `semantic_context.get` を探し、`bridge_run_operation` で実行します。公開ビューを指定する入力例です。

```json
{
  "connection_id": "sales",
  "operation_key": "semantic_context.get",
  "version": "1",
  "arguments": {
    "target": {
      "kind": "bigquery_view",
      "external_id": "demo-project.sales.items"
    }
  }
}
```

応答の `data.company`、`data.connection`、`data.resource` に各対象の公開版が入ります。GA4の対象には `kind: ga4_property` と `properties/<ID>`、定型SQLの対象には `kind: bigquery_query` とクエリID・現行版を使います。対象指定を省略して `arguments: {}` にすると、会社と接続の定義を取得できます。

| 症状 | 確認すること |
| --- | --- |
| 対象の定義が見つからない | 接続、公開対象、定義書の公開状態を確認する。他の枠に定義がある場合、応答全体は `ok` でも `resource` が `null` になることがある。 |
| 定義の期間が重複している | `OVERLAPPING_PERIODS` を確認し、どの定義が対象期間に適用されるかを確認する。意図しない重複は元のJSONを修正して再公開する。 |
| 定型SQLを更新した | `QUERY_VERSION_MISMATCH` が返ったら、操作カタログで現行版と引数を確認し、定義書を取り込み直して公開する。 |
