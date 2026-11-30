# Analytics MCP Bridge AI向け導入・構築ガイド

GA4とBigQueryを公開範囲に絞って提供する固定4ツールのRemote MCPを、配布済みのソースから新規に配置する。実行にはソース一式と対象GCP環境が必要。ファイル名は配布物内の位置を示す。

## 1. 入力と作業範囲を確定する

- 導入する配布ソースのバージョンを決め、作業ディレクトリに展開する。対象のGCP project、region、Cloud Runサービス名、固定HTTPS origin、固定namespace UUID、Terraform stateと操作principalを特定する。既存環境から新規環境へ導入する場合はstate、namespace、Secret、Firestoreの対象を明示して照合する。
- 初期管理者、招待対象、公開してよいGA4プロパティ、対象クライアント、Google OAuthの公開・テスト範囲を確認する。BigQueryを使う場合は実行先、データ所有者、データセット・ロケーション、ビュー、用途別SA、処理量上限、試験データを確認する。
- アプリと依存の実行にはPython 3.12・`uv`、インフラ操作はTerraform 1.13系・`gcloud` を使う。クラウド変更の対象が不明な間は、ソース照合、ローカル検証、設定案の作成を進める。OAuth同意やGA4側Viewer付与など、操作者の権限が必要な操作は担当者と確認する。実アカウントの識別子やSecret本文は成果物やチャットへ貼らない。

## 2. ビルド・基盤導入

### 固定ツール・クライアント登録設定

適用前に `deployment.mcp_profile = "fixed"` を設定する。限定試験は `fixed_profile_user_ids` に対象の内部ユーザーIDを列挙する。全利用者に固定ツールを公開する場合はキーを省略する。空配列では対象がいない。`deployment.enable_codex` と `deployment.enable_chatgpt` は導入するクライアントに合わせる。Codexの登録プロファイルは `codex_cli_loopback_iss_v1`。ChatGPTは公開クライアントとして `https://chatgpt.com/connector_platform_oauth_redirect` と完全一致するテンプレートを使う。ここで扱うMCPクライアント登録と、Google Auth Platformに登録する `/auth/google/callback` は別の設定。

ビルド前にソースルートで製品テストを実行する。

```sh
uv run --locked --project spikes/m2-connectivity pytest -c spikes/m2-connectivity/pyproject.toml spikes/m2-connectivity/tests -q
terraform -chdir=infra/cloud-run fmt -check
```

### 基盤を作る

1. 導入用GCPプロジェクト、課金、リージョン、運用者の権限を確認する。組織やフォルダに属する場合は集約sinkと外部転送先を含め、OAuth callbackのqueryを持つCloud Runのrequest logが保存されない構成にする。プロジェクトの `_Default` に対する本サービス専用の除外はTerraformで設定する。
2. Terraform 1.13系とGoogle Cloud CLIを用意する。利用するTerraform stateは環境ごとに分離し、組織で承認されたアクセス制御・バックアップ・ロックのあるbackendで管理する。手元の検証用stateもGitに含めない。デプロイを操作するprincipalには後述の実行用・ビルド用・Scheduler用SAへの必要なactAs権限を付ける。
3. `infra/cloud-run/bridge.tfvars.example` を同ディレクトリの `bridge.tfvars` にコピーし、実際の値で上書きする。環境UUIDは `uuidgen | tr '[:upper:]' '[:lower:]'` などで作り、固定する。基盤構築時は `deployment` を省略する。以下のコマンドはソースルートで実行し、`PROJECT`、`REGION`、`ENVIRONMENT` に変数ファイルの `project_id`、`region`、`environment` と同じ値を設定する。後続作業でも同じstateと変数ファイルを使う。

```sh
gcloud services enable serviceusage.googleapis.com cloudresourcemanager.googleapis.com --project="$PROJECT"
gcloud auth application-default login
terraform -chdir=infra/cloud-run init
terraform -chdir=infra/cloud-run validate
terraform -chdir=infra/cloud-run plan -input=false -var-file=bridge.tfvars -out=bridge.tfplan
terraform -chdir=infra/cloud-run apply bridge.tfplan
```

Terraformの `reader_email` のSAを分析対象のGA4にViewerとして追加する。既存の専用Viewerを使う場合は `existing_reader_email` に指定する。実行用SAに付与するGA用の偽装権限は、専用読取SAに対する短期アクセストークン発行に限る。ユーザー管理SA鍵は発行しない。Firestoreのクライアントアクセスを許可するルールを導入せず、Gatewayは名前付きDBに条件付きIAMでアクセスする。

### イメージとGoogle OAuthを準備する

```sh
python3 infra/cloud-run/build-images.py
python3 infra/cloud-run/build-images.py --apply
```

ビルドコマンドが返した `build_id` を `BUILD_ID` に設定する。次の結果が `SUCCESS` になったら、同じビルドの `gateway` と `upstream` の名前とdigestを `deployment` に設定する。参照形式は `<image>@sha256:<digest>`。既存ビルドが失敗し、同じソースを再試行する場合は `python3 infra/cloud-run/build-images.py --attempt 2 --apply` のように未使用の試行番号を指定する。ビルド内では固定依存、主要モジュールのimport、実行UIDをネットワークなしで検査する。タグのsource SHA-256は送信する許可リスト内のファイルから計算する。ローカル未コミット変更も反映されるため、リリース時は承認済みのソースとの差分を確認する。

```sh
gcloud builds describe "$BUILD_ID" --project="$PROJECT" --region="$REGION" \
  --format='yaml(status,results.images)'
```

Google Auth PlatformでOAuth Webクライアントを構成し、`terraform -chdir=infra/cloud-run output -raw google_redirect_uri` を完全一致で追加する。初期管理者の本人確認には同じクライアントに `http://127.0.0.1:8765/auth/google/callback` も追加する。Googleログインで要求するscopeは `openid email`。検証中のOAuthクライアントでは対象GoogleアカウントもGoogle側のテストユーザー設定に従う。さらに本製品側で個別招待を行う。

信頼できるローカルOIDCのAuthorization Codeフローで初期管理者のメールとGoogle `sub` を検証する。署名、issuer、audience、expiry、nonce、`email_verified` を確認した結果だけ使う。OAuthクライアント秘密は `<environment>-google-oauth` に格納する。検証済みメールとsubは組として `<environment>-admin-identity` の1バージョンに格納する。管理値・秘密本文をGit、Terraform変数、監査ログ、コマンドの引数に入れない。OAuthクライアント秘密は承認済みの保管元から標準入力で渡す。

```sh
gcloud secrets versions add "${ENVIRONMENT}-google-oauth" --project="$PROJECT" --data-file=-
```

OAuth秘密のバージョン番号を `GOOGLE_SECRET_VERSION`、WebクライアントIDを `GOOGLE_CLIENT_ID` に設定し、ソースルートから本人確認する。`uv` と固定されたPython 3.12環境を使う。秘密本文はSecret Managerからプロセスメモリーに読む。

```sh
uv run --locked --project spikes/m2-connectivity python infra/cloud-run/bootstrap_admin.py \
  --project "$PROJECT" --environment "$ENVIRONMENT" --client-id "$GOOGLE_CLIENT_ID" \
  --secret-version "$GOOGLE_SECRET_VERSION"
```

指定管理者のメールを入力し、同じ端末のブラウザで `http://127.0.0.1:8765/` を開いてGoogleで本人確認する。画面が `verified=true` になったら端末でCtrl+Cを押す。コマンドが出力する本人確認結果のSecretバージョン番号を `deployment.admin_identity_version` に指定する。起動設定JSONはTerraformがSecretに置き、番号付きの読み取り専用ファイルとしてマウントする。初期管理者の登録はDBごとに一度実行される。

番号とdigestを実値に置き換え、`bridge.tfvars` に次を追記する。CLIから渡すOAuthの秘密本文と本人確認結果はSecret Managerに格納したままにする。

```hcl
deployment = {
  gateway_image          = "<gateway-image>@sha256:<digest>"
  upstream_image         = "<upstream-image>@sha256:<digest>"
  google_client_id       = "<web-client>.apps.googleusercontent.com"
  google_secret_version  = 1
  admin_identity_version = 1
  mcp_profile            = "fixed"
  public_access          = false
}
```

### 公開し、導入結果を照合する

1. `deployment.public_access = false` で再度plan・applyし、Google Cloud IAMで保護したまま起動する。Terraformの作成結果とCloud Runの `Ready` 状態を確認する。Gatewayの8080、上流のstartup/liveness 9002、起動依存、各image digest、実行用SA、Secretのversion、Firestore DB、max 3・concurrency 8・timeout 180秒を読み戻す。
2. `_Default` の対象request log除外、および組織・フォルダ・プロジェクトの他sinkが対象request logを保存しないことを確認する。アプリ監査log IDと専用bucketの90日保持、FirestoreのPITRと日次7日、TTLと索引除外を読み戻す。
3. `deployment.public_access = true` でplan・applyする。アプリのOAuthが公開入口を認証し、Schedulerから監査flushを1分ごとに送る。固定の `public_origin` で `/health`、OAuth metadata、匿名MCPと匿名監査flushの拒否を確認し、`/admin` で初期管理者のGoogleログインを確認する。Cloud Runの別名URLはMCPに登録しない。

planとapplyは上記の基盤構築と同じコマンドを使う。`ENVIRONMENT` はCloud Runのサービス名でもある。Cloud Runを呼び出せる運用者で、非公開時と公開後を以下のように確認する。

```sh
ORIGIN="$(terraform -chdir=infra/cloud-run output -raw public_origin)"
gcloud run services describe "$ENVIRONMENT" --project="$PROJECT" --region="$REGION" \
  --format='yaml(status.conditions,status.traffic,spec.template.spec)'

# 非公開時。公開入口の403と、IAMを通したヘルスの200を確認する。
curl -sS -o /dev/null -w '%{http_code}\n' "$ORIGIN/health"
curl -fsS -H "X-Serverless-Authorization: Bearer $(gcloud auth print-identity-token)" "$ORIGIN/health"
curl -sS -o /dev/null -w '%{http_code}\n' \
  -H "X-Serverless-Authorization: Bearer $(gcloud auth print-identity-token)" "$ORIGIN/mcp"
```

公開後は次を実行する。ヘルスとmetadataは200、アプリ認証なしのMCPと監査入口は401。

```sh
curl -fsS "$ORIGIN/health"
curl -fsS "$ORIGIN/.well-known/oauth-protected-resource"
curl -sS -o /dev/null -w '%{http_code}\n' "$ORIGIN/mcp"
curl -sS -o /dev/null -w '%{http_code}\n' -X POST "$ORIGIN/internal/audit-flush"
```

## 3. データと定義を公開する

1. GA読取SAに試験プロパティのViewerを付与する。匿名から到達可能な入口が必要な場合は、対象環境の公開設定を適用し、アプリ認証なしのMCPと監査flushが401であることを確認する。管理画面でGoogleログインし、対象プロパティを公開台帳で明示公開する。比較用に読取SAが読める未公開対象も用意する。
2. 管理画面で利用者を招待し、必要な外部メール紐付けを承認する。会社共通・GA4個別のJSONを取り込んで差分を確認し、公開する。下記のJSON例のプロパティIDを、公開対象に置き換える。
3. BigQueryを有効にする場合は、以下の手順で別途構成する。基盤TerraformのGA4用IAMだけではBigQueryの操作権限は揃わない。

### BigQueryの追加設定

- 実行プロジェクトで2つの専用SAにジョブ作成を許可する。定型用SAは承認済みの参照元だけを読み、自由SQL用SAは専用ビュー側を読む。自由SQL用SAに基表の読取権限を付与しない。実行用SAにはこの2つのSAに限定した短期token発行と、公開操作に必要な対象ソースデータセットのACL読取・変更を付与する。既存のACLは保持する。
- 承認済みの論理ビューを作成し、`deployment.connection_profiles` を設定する。プロファイルのキーは `execution_project`、`source_project`、`source_dataset`、`location`、`maximum_bytes_billed`、`views`（完全修飾名の配列）、`free_account`、`fixed_account`。2つのSAは別々にし、自由SQL用ビューと参照元データセットは同じロケーションに揃える。起動設定に反映された値を確認する。
- 管理APIの基点は `/api/admin/v1`。管理者Cookieを使い、変更には同一origin、`X-CSRF-Token`、UUIDの `Idempotency-Key` を付ける。CookieとCSRF値はログへ出さない。次表のパスは基点からの相対パス。各変更の前にGETし、現行revisionを使う。

| 用途 | 管理APIと入力 |
| --- | --- |
| 登録 | `POST /connections` に `id`、`profile`。新規接続は無効で、公開ビューは空。 |
| ビュー公開 | `PUT /connections/{id}/views` に `view`、`published: true`、`expected_revision`（同経路GETの `scope_revision`）。ACLの読み戻しと公開状態を確認する。 |
| 定型SQL | `PUT /connections/{id}/queries/{query_id}` に `sql`、`description`、`parameters`（名前と型の対応）、`expected_revision`。初回の期待版は0。 |
| 定型SQL確認・公開 | 同じquery配下の `POST /preview` に `version` と `values`。試験ジョブの処理量と結果を確認後、`POST /publish` に `version`、`expected_revision`。 |
| 接続の有効化 | `PUT /connections/{id}` に `enabled: true`、`expected_revision`。有効化後に利用者側で探索する。 |

## 4. クライアント試験と引き渡し

1. Codex CLIでは `codex mcp add ga4-bridge --url "$ORIGIN/mcp"` と `codex mcp login ga4-bridge --oauth-client-registration dcr` を実行する。ChatGPT WebではMCP App追加が可能なアカウントで同じMCP URLとOAuthを指定する。Google本人確認とMCPクライアントへの同意をブラウザで完了する。
2. 4ツールの名前・スキーマ、GA4の公開・未公開対象、通常集計とデータ品質、`context.get` の公開版・対象期間、一般利用者の管理権限拒否を確認する。公開定義に固有の用語を持たせ、ツール実行記録から、その版を参照して集計対象を選んだことを検証する。
3. BigQueryを導入した場合は定型SQL・自由SQL、非公開ビューの拒否、再送時のジョブ件数、結果取得と別利用者の拒否を確認する。同じ会話で承認済みの接続またはクエリを追加・停止し、ツール一覧を変えずに再探索できることを確認する。
4. 管理者による利用停止と再認証、未公開対象への上流アクセスがないこと、Schedulerからの監査配送と本文の除外を照合する。検証環境を使う期間だけ監査配送を有効にし、開始時・再デプロイ後・終了時の状態を確認する。終了時は新規試験要求を止め、受理中の操作と未配送outboxを排出し、Cloud Loggingで終端を照合してからSchedulerを一時停止する。再開時はジョブ状態と配送成功を読み戻す。
5. 使用したソースのバージョン、機密を含まない環境情報、アプリrevision・イメージdigest、クライアント版、各試験の期待・観測・合否、未実施と理由、復旧の手順を引き渡す。ローカル試験・クラウド配置・実クライアント試験は別々の観測として記録する。

### 分析の受入例

検証用プロパティの公開定義に、架空の業務用語「資料請求完了」と、その期間に対応するイベント名を登録する。AIには「先月の資料請求完了数を教えて」と尋ね、ツール名やイベント名は質問に書かない。接続一覧 → 操作検索 → `context.get` → 公開定義で選んだイベント条件の `report.run` の順に履歴を確認する。基準値は同じプロパティ・期間・イベント条件の対照集計で確認し、部分取得や欠損があれば回答にも明示されることを確認する。期間に該当する定義が複数ある場合は、AIに候補と適用期間を示させ、確認なしで集計対象を選ばせない。

## 定義書の入力例

会社共通の例。

```json
{
  "schema_version": "1.0",
  "document_kind": "company",
  "company": {
    "name": "サンプル株式会社（架空）",
    "business_context": "B2Bサービスの問い合わせ獲得を扱う架空の例。売上とは区別する。",
    "terminology": [
      {
        "term": "有効問い合わせ",
        "meaning": "営業担当が対象条件を確認した問い合わせ。GA4のイベント件数だけでは確定しない。",
        "cautions": [
          "GA4とCRMの定義は異なる。"
        ]
      }
    ]
  },
  "sources": [
    {
      "type": "human",
      "reference": "社内で合意した業務定義（架空）"
    }
  ]
}
```

プロパティ別の例。各ファイルを管理画面で個別に取り込み、差分と対象を確認して公開する。

```json
{
  "schema_version": "1.0",
  "document_kind": "resource",
  "target": {
    "connector_id": "ga4-main",
    "kind": "ga4_property",
    "external_id": "properties/123456789"
  },
  "measurement": {
    "time_zone": "Asia/Tokyo",
    "currency_code": "JPY",
    "notes": [
      "設定値は記述例。実データの取得結果ではない。"
    ]
  },
  "definitions": [
    {
      "id": "lead-submit-v1",
      "kind": "event",
      "selector": {
        "event_name": "generate_lead"
      },
      "label": "問い合わせ送信",
      "meaning": "フォーム送信完了を示す。営業上の有効問い合わせと一致する保証はない。",
      "usage": [
        "問い合わせ導線の改善"
      ],
      "cautions": [
        "再送信による重複を含む可能性がある。"
      ],
      "effective_period": {
        "start": "2026-01-01",
        "end": null
      },
      "change_note": "初期計測仕様（架空）",
      "sources": [
        {
          "type": "human",
          "reference": "計測仕様書（架空）"
        }
      ]
    },
    {
      "id": "lead-type",
      "kind": "dimension",
      "selector": {
        "api_names": [
          "customEvent:lead_type"
        ],
        "registration_name": "properties/123456789/customDimensions/111",
        "parameter_name": "lead_type",
        "scope": "EVENT"
      },
      "meaning": "問い合わせの種別。登録情報は架空の取得例であり、意味は人が確認したもの。",
      "sources": [
        {
          "type": "ga4_admin_api",
          "reference": "架空の取得例",
          "retrieved_at": "2026-11-17T00:00:00Z"
        },
        {
          "type": "human",
          "reference": "計測担当の確認（架空）"
        }
      ]
    },
    {
      "id": "lead-score",
      "kind": "metric",
      "selector": {
        "api_names": [
          "customEvent:lead_score",
          "averageCustomEvent:lead_score"
        ],
        "parameter_name": "lead_score",
        "scope": "EVENT"
      },
      "meaning": "架空のスコア指標。実際の利用可能なAPI名はmetadataで確認する。"
    }
  ]
}
```

### BigQueryのセマンティック定義を登録する

接続共通の既定値、公開ビュー、公開定型SQLのうち必要な対象から始める。管理画面の「定義書」でJSONを1件ずつ取り込み、対象と公開中の版との差分を確認して公開する。ファイルはUTF-8で1対象につき1件、最大256 KiB。公開対象のIDは接続・リソース一覧と操作カタログで確認する。

- **接続**の `connection_id` は登録済みの接続ID。
- **ビュー**の `target.external_id` は公開ビューの完全修飾名。粒度、キー、日付列、指標の列と集計方法を実データに合わせる。
- **定型SQL**の `target.external_id` はカタログにある操作名から `query.` を除いたID。`target.version` はカタログの現行版を使い、`parameters` を実行引数と一致させる。

接続共通の例。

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

公開ビューの例。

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

公開定型SQLの例。版 `2` は仮の値。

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

公開後は、この接続の操作カタログから `semantic_context.get` を検索して版 `1` で実行する。接続だけを確認する場合の引数は `{}`。公開ビューの定義を読む場合は、例えば `{"target":{"kind":"bigquery_view","external_id":"demo-project.sales.items"}}` を渡す。レスポンスの `data.resource.version_id` が管理画面の公開版と一致し、粒度、指標の列、集計方法が意図どおりか確認する。一般利用者から非公開対象を参照できないことも確認する。

## 運用と復元

- 配送を確認するには、Logs Explorerで `log_id("ga4-bridge-audit-<環境UUID>")` と `jsonPayload.operation_id` を使って絞る。受理と終了の `outcome` を確認する。未着ならFirestoreの対象環境にある `operations` と `audit_outbox` を確認し、SchedulerのOIDC audience、実行SA、Logging権限、sinkを順に照合する。監査配送の保持は90日。
- Google OAuth秘密の更新は番号付きの新バージョンを追加し、非公開または限定したリビジョンでログインを確認して切り替える。旧リビジョンへのトラフィックがないことを確認する。
- Firestore復元時は入口を遮断し、PITRまたはバックアップから別DBへ復元する。同じ環境UUIDを維持し、復元先でgrant・sessionを失効させ、復旧完了マーカーを記録する。復旧時に本人確認した管理者を有効にし、そのほかの利用者は停止状態で再開する。配布ソースの `infra/cloud-run/recovery_reset.py` で対象DB・namespace・復旧IDを確認して実行し、配備設定の `restored_database` と `required_recovery_id` を揃えて非公開で適用する。旧資格情報が使えないことと管理者・公開範囲の維持を確認後、入口を開けて再ログインし、所要時間と復元時点を記録する。
