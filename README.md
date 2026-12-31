# Sorare Autonomous Trading & Gameplay AI Agent Platform

Sorare Football（初期対象: **Limited**）の「二次流通の実データに裏付けられた売買（taker / maker）」と「ゲームプレイ（スカッド診断・MILP 最適ラインアップ構築・補強提案）」を安全に検証・運用するための **Python 3.12 + Google Antigravity ネイティブ基盤** です。

> [!WARNING]
> **利益は保証されません。** 優位性を実データで示せない場合に取引しないことも正しい結果です。`readiness` が GO になるまで実資金での自動売買は行えません。

> [!IMPORTANT]
> 本リポジトリはデフォルトで **`SORARE_MODE=paper`（仮想売買のみ・実取引物理ブロック）** で動作します。
> GraphQL の型・フィールド・Mutation は取得済みスキーマと [docs/sorare_api_notes.md](docs/sorare_api_notes.md) に基づいて実装しています。
>
> **2026-12-28 に実サーバーで確認したこと**: マーケット読み取り（`tokenPrices` は `from` なしだと `first` 件までだが `from` ありで窓全体を返すこと、`deal { __typename ... on TokenOffer { type } }` が受理され `SINGLE_SALE_OFFER` / `SINGLE_BUY_OFFER` が観測できたこと、`liveSingleSaleOffers(..., updatedAfter: ISO8601DateTime)` が受理されること、直販価格は二次流通中央値の 1.2〜4.6 倍で出口価値に使えないこと、シーズン区分別価格差、Gameweek クエリ）。
>
> **実サーバーで未検証のこと**: **ライブ署名の受理、注文送信（`acceptOffer` / `bid` / `createSingleSaleOffer`）、ラインアップ提出（`createOrUpdateSo5Lineup` / `confirmSo5Lineups`）**。これらは公式テストベクターとモック API でのみ検証済みです。

---

## アーキテクチャ概要

- **決定的エンジン層 (`src/sorare_agent/`)**:
  - **API / 監視**: `SorareGraphQLClient`（`APIKEY` ヘッダー、Depth/413 ペイロード検査、Token Bucket レート制限、429 `Retry-After` バックオフ、サーキットブレーカー）、`ActionCableWatcher`（`wss://ws.sorare.com/cable` 自動再接続・重複排除）。
  - **永続化**: SQLite WAL（価格スナップショット、特定 type 付き成約履歴、所持カード、ニュースシグナル、注文意図、仮想/実注文台帳、paper 出品・maker 指値・約定済み成約の一対一管理、P&L、agent 判断記録、backtest 結果、不変監査ログ）。
  - **証拠優先の売買評価**: `SINGLE_SALE_OFFER` のみを売却根拠にし、同一シーズン区分の直近成約の加重中央値と「自分以外の競合フロア（小幅アンダーカット）」の小さい方を出口価値とする `evaluate_listing`。手数料（ライブ `marketFeeRateBasisPoints` 優先、なければ設定値）・FX バッファ・スリッページを控除し、薄商い・下落トレンド・価格ばらつき・古いデータを拒否します。ニュースは価値を小幅に上下させますが、拒否理由を単独で覆して購入にはできません。デフォルト `min_net_profit_eur=0.30` / `min_expected_roi=0.15`（設定可能）。出品自体が最安フロアで競合が不明な場合は、taker 候補が他条件を通過してもその選手の live listings を追加取得して同一シーズン Limited の最安ライバルを確認し、特定できなければ拒否します。
  - **2 戦略（同一インターフェース）**: `taker`（割安な出品を買う）と `maker`（直近成約中央値未満の指値を置き、後から観測された同一選手・同一シーズン区分の `SINGLE_BUY_OFFER` が指値以下なら約定）。**maker は paper 専用**で、approval/auto では executor と guardrails が拒否し、送信 Mutation を追加しません。指値は設定時間で期限切れになり、オープン中は paper 予算を予約します。
  - **リアルなペーパー約定**: 通常の利益確定は、出品後に観測された同一選手・同一シーズン区分の `SINGLE_SALE_OFFER` が出品価格以上の場合にのみ約定します（1 成約で 1 ポジションのみ）。フロア到達による即時約定は廃止し、損切り・最大保有日数の強制 exit は保守的な価格（フロア×ビッドディスカウント）を使います。割引クレジット購入は 14 日間再販不可（`sellable_after`）。
  - **Exit agent / Backtest / Readiness**: 全オープンポジションに `LIST_FOR_SALE` 判断（目標価格、時間ベースの値下げ、損切り、最大保有、誤出品ガード、重複アクティブ出品の回避、`asset_id` とポジション自身の戦略を使用）を記録します。重複判定は pending intent に加え `submitting`/`unknown`/`open` の live listing order も参照します。`backtest` は保存済み二次成約を strict walk-forward で検証し、**すべてのエントリーを target / stop_loss / max_holding / end_of_data のいずれかで閉じ**（強制 exit はグローバル時計で処理、保守的価格×手数料）、queue=1/3、時間前半/後半、選手別、player-week ブロックの bootstrap 95% CI、EUR100 予算（重複ポジション）、戦略と同じ exit ルール・目標式を使う buy-at-random ベースライン、データ末尾 `max_holding_days` 以内のエントリー除外と skipped 件数、履歴出品が無いため成約をエントリー代理とする限界を出力します。`readiness` は戦略別に GO/NO-GO を判定し、**保存済み EDGE は使わず現在の成約から毎回再計算**し、オープン paper ポジションもフロア×（1−exit_bid_discount）−手数料で評価して CI とドローダウンに含めます。`MODE=auto` のライブ買いは GO がなければ `HardGuardrails` が阻止します。
- **Agents パイプライン**: `agents/` の scout → evidence → valuation → risk → execution → exit → review が `run-cycle` で順に動作し、各判断（inputs/output/reason）を SQLite の `agent_decisions` に記録します。いずれかの agent が失敗すると買いは停止しますが、exit と review は継続します。
  - paper モードの `run-cycle` は既定で **taker と maker の両方**（`--strategy both|taker|maker`）を実行し、最初にオープンポジション・active paper listing・open maker bid の全 (player, season class) の sales/floor を request budget 優先で更新してから `mark_and_settle` で約定/期限切れ/強制 exit を処理し、その後 scout 以下を実行します。
  - 鮮度は「最新成約日時」ではなく**取得時刻**（`market_fetch_state` の sales/floor fetch time）で判定します。TTL を超えた古い evidence を EvidenceAgent が黙ってフォールバック利用することはありません。scout は `last` / `before` で最新の出品から遡って取得し、`updatedAfter` には永続化した前回スキャン時刻と `now - scout_first_lookback_minutes`（既定 15 分）の遅い方を渡します（`last_scan_at` が欠落・不正なら直近 15 分）。`limit` や `scan_max_pages` で打ち切る場合は新しい出品を優先して保持し、未読の古い出品が残る場合のみ `coverage_partial=True` とします。旧 resume cursor は無視して次回成功時にクリアし、ページングのバックログを次サイクルへ持ち越しません。`last_scan_at` は部分カバレッジでも毎回成功時に現在時刻で更新します。
  - **ゲームプレイ最適化**: `scipy.optimize.milp` による複数コンペ同時最適化（カード重複割当を厳密禁止）、`find_upgrade_targets`（「あと1枚」補強提案）、`LineupSubmitter`（実提出 Mutation または Pre-Set Lineups コピー用 Markdown フォールバック。実提出は実サーバー未検証）。
  - **ハードガードレール & 署名隔離**: LLM 出力に依らず拒否できる `HardGuardrails`、および公式テストベクターとビット完全一致する純 Python の Solana（SLIP-0010 Ed25519）＆ Base（EIP-191）署名モジュール `execution/signer.py`。署名コードはテストベクター・モックでのみ検証され、実サーバーでの受理は未確認です。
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
SQLite にサンプル相場・ニュースシグナル・所持スカッドを投入し、証拠評価 → ペーパー買い → 出品 → 後続の観測成約による約定 → P&L/ドローダウン集計 → MILP ラインアップ最適化 → 「あと1枚」補強提案 → Markdown レポート出力までを一気通貫で実行します。あくまで配線確認用のサンプルであり、優位性の証明ではありません。

### 通常 CLI コマンド
```bash
.venv/bin/sorare-agent status                                  # モード・キルスイッチ・日次リスク状況確認
.venv/bin/sorare-agent scan --limit 25                         # Limited 出品をページングし証拠取得→評価
.venv/bin/sorare-agent run-cycle --limit 25 --dry-run          # agents を順実行（dry-run は発注なし）
.venv/bin/sorare-agent run-cycle --limit 25                    # paper は既定で taker+maker。最初に refresh→settle
.venv/bin/sorare-agent run-cycle --strategy taker --limit 25   # 片方の戦略だけ実行（both|taker|maker）
.venv/bin/sorare-agent backtest --strategy both                # 保存成約で walk-forward 検証（JSON + Markdown）
.venv/bin/sorare-agent readiness                               # 戦略別 GO / NO-GO と理由
.venv/bin/sorare-agent watch                                   # ActionCable リアルタイム監視
.venv/bin/sorare-agent sync-prices                             # 追跡選手の直近成約履歴（tokenPrices, from 必須）同期
.venv/bin/sorare-agent sync-squad                              # 所持カード＋次回 Gameweek コンペ規定同期
.venv/bin/sorare-agent sync-news                               # RSS/Atom ニュース取得＆シグナル自動登録
.venv/bin/sorare-agent paper-settle                            # フロア更新、観測成約による exit、maker 指値の約定/期限切れ
.venv/bin/sorare-agent lineup-check --webhook                  # 締切前 MILP 編成＋補強提案＋通知（MODE=paperは提出しない）
.venv/bin/sorare-agent pending                                 # MODE=approval の承認待ち注文一覧
.venv/bin/sorare-agent approve <ID>                            # 現在の readiness と理由を表示後、対話 TTY で APPROVE:<ID> を入力→承認→署名・実行
.venv/bin/sorare-agent report daily                            # 日次 Markdown レポート生成（--webhook で通知）
.venv/bin/sorare-agent report weekly                           # 週次レビューレポート生成
.venv/bin/sorare-agent stop --reason "確認中"                   # キルスイッチ（STOP ファイル）即時発動
.venv/bin/sorare-agent resume                                  # STOP 解除 & サーキットブレーカーリセット（人間専用）
```
`approve` / `reconcile` / `lineup-check --approved` は対話 TTY と人間入力が必須で、非対話環境では拒否されます。

### 自動テスト（pytest）
```bash
.venv/bin/pytest -v
```
CI（`.github/workflows/ci.yml`）は Python 3.12 で `ruff check --no-cache src tests .agents`、`mypy src`、`pytest -q --cov=sorare_agent --cov-fail-under=80` を実行します。

### 証拠・検証・GO ゲート
- 出口価値の根拠は `SINGLE_SALE_OFFER` のみです。`SINGLE_BUY_OFFER`（売り手が買い手の指値に応じた取引、通常出品の約 0.75 倍）は maker の約定判定以外に使いません。旧データの曖昧な `'TokenOffer'` は除外され、再同期で具体的な type に更新されます。
- 直販（`TokenPrimaryOffer`）は二次流通中央値の 1.2〜4.6 倍程度で、出口価値には使いません。
- `tokenPrices` は常に `from` を送信し、1 クエリに同じ root field を 1 回だけ置くため、リクエストは (選手, シーズン区分) ごとに 1 回です。
- `backtest` の判定は、queue=3 の bootstrap 95% CI 下限 > 0、時間前半・後半の平均利益がどちらも正、queue=3 取引 30 件以上（設定可）、5 選手以上（設定可）、各前半/後半 10 件以上（設定可）をすべて満たす場合のみ EDGE です。履歴出品が無いため成約をエントリーの代理とし、固定 seed の capture probability を適用している限界を必ず出力します。
- `readiness` は戦略ごとに、クローズ済み paper 取引 20 件以上・期間 14 日以上・bootstrap CI 下限 > 0・最大ドローダウン €15 以下（オープン paper ポジションの含み損もフロア×(1−exit_bid_discount)−手数料で評価して算入）・`unknown` 注文なし・現在の sales から再計算した backtest verdict EDGE を要求します。
- **利益は保証されません。** ライブ署名・注文送信・ラインアップ提出は実サーバー未検証です。実資金を扱う前に必ず少額・人間承認で確認してください。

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
  - `deploy/launchd/com.sorare.agent.*.plist` の `/ABSOLUTE/PATH/TO/REPO` を実パスへ置換し、`~/Library/LaunchAgents/` へ配置後 `launchctl load` します。スケジュール内容は 2026-12-28 時点の CLI（`run-cycle`, `sync-prices`, `paper-settle`, `sync-news`, `sync-squad`, `lineup-check`, `backtest`, `readiness`）に合わせています。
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
> 実資金を扱う前に、以下を **すべて** 完了してください。利益は保証されません。

1. [ ] `MODE=paper` で最低 **2〜4 週間・20 トレード以上** を記録し、手数料・スリッページ控除後の純 P&L がプラスかつ最大ドローダウンが予算内（€15 以下）であることを `sorare-trade-review` スキルで確認した。
   - `sorare-agent readiness` が対象戦略で **GO**（CI 下限 > 0、期間 14 日以上、ドローダウン €15 以下、unknown 注文なし、backtest verdict EDGE）であることを確認する。
   - `SINGLE_SALE_OFFER` のみを出口根拠にしたバックテストで queue=3 の CI 下限 > 0、両期間が正、30 取引以上・5 選手以上・各期間 10 取引以上を確認する。強制 exit を含め全エントリーが result に含まれることを確認する。
2. [ ] `schema/schema.graphql` を最新同期し、`docs/sorare_api_notes.md` の型・署名仕様に破壊的変更がないことを確認した。
3. [ ] `MODE=approval` に切り替え、最低 **5〜10 件の実取引** を人間承認フローで完了し、Solana 鍵導出（`senderAddress` 一致）および Base/Solana 署名が実環境で正常受理されることを確認した。**ライブ署名・注文送信・ラインアップ提出は 2026-12-28 時点で実サーバー未検証**であるため、この確認は必須。
4. [ ] 読み取り専用アカウントと実行用アカウントが分離され、`.env` が `chmod 600` かつ `.gitignore` 保護されていることを確認した。
5. [ ] キルスイッチ（`touch STOP`）とサーキットブレーカーの発動・停止を事前テストした。
6. [ ] 上記すべてを確認したうえで、**二重ロック** を明示設定する：
   - `SORARE_MODE=auto`
   - `SORARE_CONFIRM_AUTO_TRADING=I_UNDERSTAND_REAL_FUNDS_AT_RISK`
   - ハード上限（`SORARE_MAX_BUDGET_EUR=100`, `SORARE_MAX_TRADE_EUR=20`, `SORARE_MAX_DAILY_LOSS_EUR=15`）を厳守すること。
   - `MODE=auto` のライブ買いは `HardGuardrails` が戦略別 `readiness` GO を再確認し、GO でなければ拒否する。
