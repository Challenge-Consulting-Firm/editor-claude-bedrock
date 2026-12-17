# 利用者プロファイル管理 Web UI（EntraID 認証）

利用者ごとのコスト配賦用アプリケーション推論プロファイル（国内: `cc-<user>-opus` /
`cc-<user>-sonnet` / `cc-<user>-haiku`、global: `cc-<user>-opus-5`。タグ `user` / `app=claude-code` /
`model` / `residency` 付き）を、ブラウザから
**表示・作成・削除**するための管理 UI。従来 [setup-claude-code.md](setup-claude-code.md) §0.5 の
AWS CLI 手動作成だった運用を置き換える（列挙・タグ規約は [lambda/rotate_key.py](../lambda/rotate_key.py) と同一）。

**利用者向けの単一ハブ**でもある: 現行 Bedrock API キー・自分のモデル ARN（国内6モデル）・
各エディタのセットアップ手順リンクをここに集約した。週次 Teams 通知はこのポータル URL の案内のみを投稿する
（キー本文・ARN 対応表は通知に載せない）。

## 構成

```
  ブラウザ (MSAL.js)                        AWS（東京）
  ── EntraID サインイン ──▶ login.microsoftonline.com
        │ アクセストークン(JWT)
        ▼
  API Gateway (HTTP API・$default) ──▶ Lambda editor-claude-bedrock-profile-ui
    ├ GET  /            SPA(HTML) を返す（無認証）
    ├ GET  /api/config  MSAL 用の tenantId/clientId（無認証）
    ├ /api/profiles     GET/POST/DELETE。Authorization: Bearer <JWT> 必須
    │    │ entra_auth が JWKS 署名検証（tid=テナント一致で認可）
    │    ▼
    │  bedrock:CreateInferenceProfile / DeleteInferenceProfile / ListInferenceProfiles
    ├ GET /api/apikey   現行キー本文(SSM) + 新旧クレデンシャルのメタ一覧(IAM)。Bearer <JWT> 必須
    └ GET /api/cost     利用者別コスト(Cost Explorer)。既定=今月／?range=weekly で過去4週間。Bearer <JWT> 必須
```

- **認証**: SPA が EntraID からアクセストークンを取得し、API 呼び出しの `Authorization: Bearer` で送る。
  Lambda（[lambda/entra_auth.py](../lambda/entra_auth.py)）が Entra の JWKS 公開鍵で RS256 署名を検証し、
  `iss` / `aud` / `exp` / `nbf` / `tid` を確認する。**認可は「同一テナントのサインインユーザー全員」**
  （`tid` 一致）。特定グループに絞りたくなったら claims の `groups` / `roles` を追加検証する
- **公開経路は API Gateway HTTP API**。API Gateway 側では認証をかけず（HTTP API の JWT オーソライザは
  ステージ全体に効き HTML/`/api/config` の無認証配信ができないため）、認可は Lambda 内トークン検証に一本化。
  HTML と `/api/config` のみ無認証で返す（`/api/config` はテナント ID とクライアント ID の公開値のみ）
- ⚠️ **実測（2026-08-05）で判明**: 当初 Lambda Function URL（authtype=NONE）で作ったが、この
  アカウント/組織では**匿名 Function URL が一律 403（AccessDeniedException）でブロック**される
  （リソースポリシー・SCP/RCP・ネットワークいずれも問題なし。AuthType=AWS_IAM + SigV4 なら通ることで
  切り分け済み）。SigV4 はブラウザに置けないため、パブリック公開が既定の HTTP API に切り替えた
  （[infra/profile_ui.tf](../infra/profile_ui.tf)）。README の「書類上できるはずを信用しない」教訓どおりの実測ずれ
- JWT 検証は**標準ライブラリのみ**で実装（既存 Lambda と同じく依存ゼロ。PyJWT/cryptography の
  ネイティブ依存クロスビルドを避けるため）

## 1. EntraID アプリ登録（SPA）

Microsoft Entra 管理センター → **アプリの登録** → **新規登録**:

1. 名前: 任意（例 `editor-claude-profile-ui`）
2. サポートされるアカウントの種類: **この組織ディレクトリのみ**（シングルテナント）
3. リダイレクト URI: **必ずプラットフォーム「シングルページ アプリケーション (SPA)」で登録する**
   （「Web」ではない — 後述の実測落とし穴を参照）。URI は `terraform apply` 後の `profile_ui_url`。
   初回は URL 未確定なので後で登録・更新してよい。**末尾スラッシュの有無まで一致**させること
   （本 UI の SPA は `redirectUri = origin + pathname`。ルートアクセスなら `https://.../` の形）
4. 登録後、**概要**の以下を控える:
   - アプリケーション (クライアント) ID → `.env` の `ENTRA_CLIENT_ID`
   - ディレクトリ (テナント) ID → `.env` の `ENTRA_TENANT_ID`

> ⚠️ **リダイレクト URI は「SPA」プラットフォームで登録する（実測 2026-08-05 で 2 回踏んだ）**:
> - 未登録だと `AADSTS500113: No reply address is registered for the application.`
> - 「Web」プラットフォームで登録すると、サインインは通るがトークン交換で
>   `AADSTS9002326: Cross-origin token redemption is permitted only for the 'Single-Page Application' client-type.`
>   になる。MSAL.js は PKCE + `Origin` ヘッダで交換するため、**SPA 型でないと拒否される**。
>   アプリ マニフェストの `replyUrlsWithType` が当該 URL で `"type": "Spa"` になっていること
>   （ポータルで「SPA プラットフォーム」から追加すれば自動でそうなる）

### API の公開（アクセススコープ）

SPA はスコープ `api://<client_id>/access_as_user` でトークンを要求する（[profile_ui.py](../lambda/profile_ui.py) の JS）:

1. **API の公開** → アプリケーション ID の URI（既定 `api://<client_id>`）を設定
2. **スコープの追加** → `access_as_user`（同意できるのは管理者とユーザー、任意の表示名で可）
3. **API のアクセス許可** → 自分の API の `access_as_user` を追加し、必要なら「管理者の同意」を付与

> - Lambda 側は `aud` を `<client_id>` と `api://<client_id>` の両方許容するので、
>   アクセストークンの `aud` がどちらの形式でも通る。
> - **iss も v2.0（`login.microsoftonline.com/<tid>/v2.0`）と v1.0（`sts.windows.net/<tid>/`）の
>   両形式を許容する**（実測 2026-08-05）。カスタム API 向けアクセストークンは
>   `accessTokenAcceptedVersion` が既定（null=v1）だと **v1.0 形式の iss** で発行されるため。
>   v2.0 に固定したい場合はマニフェストで `accessTokenAcceptedVersion: 2` にできるが、
>   本 UI は設定に依存せず動くよう両対応にしてある。認可の実体は `tid`（テナント）一致

## 2. デプロイ

`.env` に EntraID の値を設定して通常どおりデプロイする（[README](../README.md) の手順）:

```bash
# .env（.gitignore 済み）に追記
ENTRA_TENANT_ID=<ディレクトリ (テナント) ID>
ENTRA_CLIENT_ID=<アプリケーション (クライアント) ID>

./scripts/deploy.sh
```

apply 後、出力 `profile_ui_url`（API Gateway の URL）が UI の URL。
**この URL を手順 1-3 の「SPA」リダイレクト URI に登録**（更新）する。

## 3. 使い方

1. `profile_ui_url` をブラウザで開く → 「EntraID でサインイン」
2. 一覧に既存のプロファイルが利用者別に表示される（`app=claude-code` タグのもの）
3. 利用者名（例 `taro.yamada`。IAM ユーザー名／`user` タグに合わせる）を入れて **作成**
   → Opus 4.8 / Sonnet 4.6 / Haiku 4.5 / Opus 5.5 / Sonnet 5.5 / Haiku 5.5（すべて国内完結）の6本がタグ付きで作られる。
   既存分はスキップするため、既存ユーザーに再度「作成」を実行すれば不足しているモデルだけを追加
4. **「全員にバックフィル」** で、一覧の全利用者に不足モデルをまとめて作成（`POST /api/profiles/backfill`）。
   モデルを増やした後に利用者ごとへ「作成」を押して回らずに追従できる。既存は変更せず、追加した利用者とモデルを結果表示する
5. 行の **削除** で当該利用者の `app=claude-code` プロファイルを全削除
6. **プロファイル ARN はクリックでクリップボードにコピー**できる（利用者への配布・貼り付け用）
7. 上部 **「Bedrock API キー」** に、週次ローテ（[rotate_key.py](../lambda/rotate_key.py)）が保管した
   **現行キー本文**（クリックでコピー）と、IAM 上の**新旧クレデンシャルのメタ一覧**（ID・状態・作成日・
   有効期限）が並ぶ。⚠️ **旧キーの本文は表示されない**（IAM は発行時しか secret を返さず、SSM は
   現行キーのみ上書き保管するため）。本文が「未保管」表示のときは初回ローテ前
8. **「利用者別コスト」** は **月次（今月）** と **週次（過去4週間）** をタブで切り替えられる。
   週次は **◀ 過去 / 未来 ▶** で 1 週ずつスライドして直近 4 週分を確認できる（各週 7 日・新しい週が既定表示）。
   いずれも `app=claude-code` を `user` タグで集計した実コストで、課金反映は最大 24 時間遅れる

> ⚠️ **キー本文は同一テナントのサインインユーザー全員に見える**（認可は tid 一致のみ）。
> Teams の利用者限定チャネル配布より露出範囲が広い点に留意。特定グループに絞るなら
> [entra_auth.py](../lambda/entra_auth.py) で `groups` / `roles` の追加検証を入れる

作成された ARN は**このポータル上で本人がコピーする**（利用者・モデル別の ARN 一覧を表示）。
週次キーローテ通知（Teams）は、キー本文や ARN 対応表を同梱せず**ポータル URL の案内のみ**を投稿する
（[rotate_key.py](../lambda/rotate_key.py)）。キー・ARN・セットアップ手順はすべてポータルに集約した。

## 注意

- **コスト配分タグの有効化**は別途必要（利用者集計は `user` / `app`、国内・globalの切り分けには
  `residency`。[setup-claude-code.md](setup-claude-code.md) §0.5 の手順）。UI はプロファイルを作るだけで、Billing 側のタグ有効化は行わない
- **現在は全モデルが国内完結**（`residency=jp`）のため、ポータルに「国外処理」バッジが出るモデルはない
  （国外ルーティングの Opus 5 は 2026-09-24 に廃止済み）。将来 global モデルを再導入した場合は、
  IAM がシステムプロファイル直指定を拒否し、`user` / `app=claude-code` / `model` / `residency=global` の
  揃ったper-userプロファイルだけを許可する（UI は `residency` タグを見てバッジを出す）
- **未実測**: 本 UI は 2026-08 追加分で、エディタ疎通（検証 3）のような実機確認は未実施。
  Entra アプリ登録・Function URL の CORS 挙動は初回デプロイ時に要確認
