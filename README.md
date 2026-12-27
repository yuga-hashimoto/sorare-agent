# Sorare Autonomous Trading & Gameplay AI Agent Platform

Sorare Football（初期対象: **Limited**）の「マーケットでのスイング転売（目利き・情報戦）」と「ゲームプレイ（スカッド診断・MILP 最適ラインアップ構築・補強提案）」を安全に自動化・運用するための **Python 3.12 + Google Antigravity ネイティブ基盤** です。

> [!IMPORTANT]
> 本リポジトリはデフォルトで **`SORARE_MODE=paper`（仮想売買のみ・実取引物理ブロック）** で動作します。
> すべての GraphQL クエリ・購読・Mutation・Solana/Base 署名仕様は、実際に取得した `https://api.sorare.com/graphql/schema` および `github.com/sorare/api` 公式ドキュメントと照合済みです（詳細は [docs/sorare_api_notes.md](docs/sorare_api_notes.md)）。

---

## アーキテクチャ概要

- **決定的エンジン層 (`src/sorare_agent/`)**:
  - **API / 監視**: `SorareGraphQLClient`（`APIKEY` ヘッダー、Depth/413 ペイロード検査、Token Bucket レート制限、429 `Retry-After` バックオフ、サーキットブレーカー）、`ActionCableWatcher`（`wss://ws.sorare.com/cable` 自動再接続・重複排除）。
  - **永続化**: SQLite WAL（価格スナップショット、成約履歴、所持カード、ニュースシグナル、注文意図、仮想/実注文台帳、P&L、不変監査ログ）。
  - **売買評価 & ペーパートレード**: 手数料・為替/暗号資産スプレッド・30日流動性・フロア/中央値乖離・上限クリップ付きニュースシグナルを織り込む `evaluate_listing`、スリッページ・未約定リスク・買値フロア売却を含む `PaperBroker`、保有期限/集中度/損切り監視の `audit_inventory`。
  - **ゲームプレイ最適化**: `scipy.optimize.milp` による複数コンペ同時最適化（カード重複割当を厳密禁止）、`find_upgrade_targets`（「あと1枚」補強提案）、`LineupSubmitter`（実提出 Mutation または Pre-Set Lineups コピー用 Markdown フォールバック）。
  - **ハードガードレール & 署名隔離**: LLM 出力に依らず拒否できる `HardGuardrails`、および公式テストベクターとビット完全一致する純 Python の Solana（SLIP-0010 Ed25519）＆ Base（EIP-191）署名モジュール `execution/signer.py`。
- **Google Antigravity ネイティブ層 (`.agents/` & `AGENTS.md`)**:
  - **Rules**: `AGENTS.md`, `.agents/rules/sorare-safety.md`
  - **Skills**: `sorare-schema-sync`, `sorare-market-scan`, `sorare-lineup-optimize`, `sorare-trade-review`
  - **MCP Servers（読取/書込の物理分離）**: `sorare-read`（既定有効）と `sorare-exec`（`.agents/plugins/sorare-exec/plugin.json` で **`"disabled": true` 既定無効**）
  - **Hooks**: `.agents/hooks.json` + `.agents/hooks/safety_guard.py`（`.env`/秘密鍵読取および `MODE=auto` 無断起動を `deny`、`sorare-exec` 呼出を `force_ask`）

---

## 1. セットアップ手順

### 1.1 仮想環境と依存関係のインストール
```bash
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -e ".[dev]"
```

### 1.2 最新 GraphQL スキーマの取得（初回・定期同期）
```bash
curl -fsSL https://api.sorare.com/graphql/schema -o schema/schema.graphql
sha256sum -c schema/schema.sha256
```

### 1.3 API Key 取得と「読み取り専用アカウント分離」運用
1. **API Key 発行**: [sorare.com/settings/developer](https://sorare.com/settings/developer) で API Key を作成します（レート上限が 60 → **200 calls/min** に引き上げられ、Depth/Complexity 上限も緩和されます）。
2. **読み取り専用アカウントの分離（推奨）**:
   - 市場スキャン・ActionCable 監視・`MODE=paper` 検証には、メイン資産を持たない **読み取り専用 Sorare アカウント**（または匿名＋API Key）を使用してください。
   - OAuth 2.0 トークンは公式仕様上「読み取り専用（将来ラインアップ取得・売買不可）」のため、監視用途には安全ですが、将来 GW のラインアップ確認や売買実行には 30 日有効の `signIn` JWT が必要です（2FA・IP 変更時のメール 2FA 注意点は [docs/sorare_api_notes.md](docs/sorare_api_notes.md) 参照）。
3. **`.env` の作成（Git 除外済）**:
   ```bash
   cp .env.example .env
   chmod 600 .env
   ```
   - 初期検証中は `SORARE_MODE=paper` のままにし、`SORARE_ETH_PRIVATE_KEY` や `SORARE_EXEC_JWT_TOKEN` は空欄にしてください。
   - 本番運用時は macOS Keychain 等の OS セキュアストレージ（`src/sorare_agent/secrets.py` の `MacOSKeychainSecretProvider`）の利用を推奨します。

---

## 2. `MODE=paper` での起動と動作確認

### オフライン E2E ドライラン（アカウント不要）
```bash
.venv/bin/sorare-agent demo-dryrun
```
SQLite にサンプル相場・ニュースシグナル・所持スカッドを投入し、期待値フィルタ → ペーパー買い → フロア上昇決済 → P&L/ドローダウン集計 → MILP ラインアップ最適化 → 「あと1枚」補強提案 → Markdown レポート出力までを一気通貫で実行します。

### 通常 CLI コマンド
```bash
.venv/bin/sorare-agent status                                  # モード・キルスイッチ・日次リスク状況確認
.venv/bin/sorare-agent scan --limit 25                         # Limited Single Sale Offer スキャン
.venv/bin/sorare-agent watch                                   # ActionCable リアルタイム監視
.venv/bin/sorare-agent sync-prices                             # 追跡選手の直近成約履歴（tokenPrices）同期
.venv/bin/sorare-agent sync-squad                              # 所持カード＋次回 Gameweek コンペ規定同期
.venv/bin/sorare-agent sync-news                               # RSS/Atom ニュース取得＆シグナル自動登録
.venv/bin/sorare-agent paper-settle                            # オープン中ペーパーポジションを最新フロアで自動決済
.venv/bin/sorare-agent lineup-check --webhook                  # 締切前 MILP 編成＋補強提案＋通知（MODE=paperは提出しない）
.venv/bin/sorare-agent pending                                 # MODE=approval の承認待ち注文一覧
.venv/bin/sorare-agent approve <ID> --confirm-phrase APPROVE:<ID>  # 明示承認→署名・実行
.venv/bin/sorare-agent report daily                            # 日次 Markdown レポート生成（--webhook で通知）
.venv/bin/sorare-agent report weekly                           # 週次レビューレポート生成
.venv/bin/sorare-agent stop --reason "確認中"                   # キルスイッチ（STOP ファイル）即時発動
.venv/bin/sorare-agent resume                                  # STOP 解除 & サーキットブレーカーリセット
```

### 自動テスト（pytest）
```bash
.venv/bin/pytest -v
```

---

## 3. Google Antigravity 連携（MCP / Plugins / Skills / Hooks）

本リポジトリを Antigravity で開くと、以下が自動認識されます：
- **Rules**: `AGENTS.md` / `.agents/rules/sorare-safety.md`
- **Skills**: `.agents/skills/sorare-*/SKILL.md`
- **Hooks**: `.agents/hooks.json`（`.env`/秘密鍵アクセスと `MODE=auto` を `deny`、`sorare-exec` を `force_ask`）
- **Plugins（推奨 MCP 登録方式）**:
  - `.agents/plugins/sorare-read/` — 既定有効（読取専用 `sorare-read` MCP）
  - `.agents/plugins/sorare-exec/` — **`"disabled": true` で既定無効**（書込用 `sorare-exec` MCP）
- **グローバル MCP 登録（手動で行う場合）**:
  - `.agents/mcp_config.json` を参考に `~/.gemini/config/mcp_config.json` へ `sorare-read` のみを登録してください（Antigravity 公式の `mcp_config.json` スキーマにはサーバー単体の `disabled` フィールドが未定義のため、`sorare-exec` はプラグイン経由でオン/オフ管理することを推奨します）。

---

## 4. ローカル常駐・定期実行とキルスイッチ

- **macOS (`launchd`)**:
  - `deploy/launchd/com.sorare.agent.watcher.plist` と `com.sorare.agent.scan.plist` の `/ABSOLUTE/PATH/TO/REPO` を実パスへ置換し、`~/Library/LaunchAgents/` へ配置後 `launchctl load` します。
- **Docker**:
  ```bash
  docker compose -f deploy/docker/docker-compose.yml up -d --build
  ```
- **cron**: `deploy/cron/crontab.example` を参照。
- **緊急停止（キルスイッチ）**:
  ```bash
  touch STOP   # または .venv/bin/sorare-agent stop
  ```
  `STOP` ファイルが存在する間、全書込・実送信・ActionCable 監視ループは決定的コード側で即時停止します。

---

## 5. `MODE=paper` → `approval` → `auto` 移行チェックリスト

> [!CAUTION]
> 実資金を扱う前に、以下を **すべて** 完了してください。

1. [ ] `MODE=paper` で最低 **2〜4 週間・20 トレード以上** を記録し、手数料・スリッページ控除後の純 P&L がプラスかつ最大ドローダウンが予算内（€15 以下）であることを `sorare-trade-review` スキルで確認した。
2. [ ] `schema/schema.graphql` を最新同期し、`docs/sorare_api_notes.md` の型・署名仕様に破壊的変更がないことを確認した。
3. [ ] `MODE=approval` に切り替え、最低 **5〜10 件の実取引** を人間承認フローで完了し、Solana 鍵導出（`senderAddress` 一致）および Base/Solana 署名が実環境で正常受理されることを確認した。
4. [ ] 読み取り専用アカウントと実行用アカウントが分離され、`.env` が `chmod 600` かつ `.gitignore` 保護されていることを確認した。
5. [ ] キルスイッチ（`touch STOP`）とサーキットブレーカーの発動・停止を事前テストした。
6. [ ] 上記すべてを確認したうえで、**二重ロック** を明示設定する：
   - `SORARE_MODE=auto`
   - `SORARE_CONFIRM_AUTO_TRADING=I_UNDERSTAND_REAL_FUNDS_AT_RISK`
   - ハード上限（`SORARE_MAX_BUDGET_EUR=100`, `SORARE_MAX_TRADE_EUR=20`, `SORARE_MAX_DAILY_LOSS_EUR=15`）を厳守すること。
