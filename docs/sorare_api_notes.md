# Sorare API 調査・仕様確定メモ（Phase 0 実測 + 2026-12-28 追加検証）

- **調査日時（UTC）**: 2026-12-27
- **追加実サーバー検証日（UTC）**: 2026-12-28（マーケット読み取りのみ）
- **追加実サーバー検証日（UTC）**: 2027-01-01（`liveSingleSaleOffers` の逆方向ページング、read-only）
- **スキーマ取得元**: `https://api.sorare.com/graphql/schema`（HTTP 200 / `text/plain; charset=utf-8` / 989,017 bytes ≈ 966 KB）
- **ローカル保存先**: `schema/schema.graphql`（`.gitignore` 対象）
- **SHA-256 チェックサム**: `9adfe065259358998b5872d9504d9dd292441ea6b32c434ee1405a8bb9ae85dc`（`schema/schema.sha256` に記録・Git 管理）
- **照合ドキュメント**: `https://github.com/sorare/api`（`README.md`, `web3/README.md`, `examples/solanaKeyPair.js`, `examples/solanaTokenTransfer.js`, `examples/solanaBankTransfer.js`, `examples/baseBankTransfer.js`）

## 0. 検証済み範囲と未検証範囲（重要）

**2026-12-28 に実サーバーで確認したこと**
- `tokenPrices` に `deal { __typename ... on TokenOffer { type } }` を付けたクエリが受理され、`TokenOffer.type` として `SINGLE_SALE_OFFER`（通常の出品成約）と `SINGLE_BUY_OFFER`（売り手が買い手の指値に応じた成約、通常出品の中央値で約 0.75 倍）が観測された。
- `tokenPrices` は `from` なしだと `first` 件程度しか返らないが、`from` を付けると指定期間全体を返す。**常に `from` を送信する**。また同一クエリに同じ root field を複数回置けないため、`tokenPrices` は (選手, シーズン区分) ごとに 1 リクエストとする。
- **2027-01-01 実サーバー確認（read-only）**: `tokens.liveSingleSaleOffers` は昇順（`first` が最古）で返る。`last: N` は最新 N 件を返し、`pageInfo { hasPreviousPage startCursor }` と `before: startCursor` で古い方向へ重複なく連続ページングでき、`updatedAfter` と併用できる。ページ内の nodes は依然として昇順（最新は末尾）。ページサイズ 50 は API Key ありで動作し、匿名は複雑度上限により 8 以下（`offer_page_size`）。
- `liveSingleSaleOffers(..., updatedAfter: ISO8601DateTime)` が受理される。scout は `last` / `before` で最新の出品から遡って取得し、`updatedAfter` には永続化した `last_scan_at` と `now - scout_first_lookback_minutes` の遅い方を渡す（`last_scan_at` が欠落・不正なら直近ルックバック）。`limit` や `scan_max_pages` で打ち切る場合は新しい出品を優先して保持し、未読の古い出品が残るときのみ `coverage_partial=True` とする。旧 `resume_cursor` / `resume_updated_after` は無視して次回成功時にクリアし、バックログを次サイクルへ持ち越さない。`last_scan_at` は partial でも毎回成功時に現在時刻で保存する。`fetch_rival_floor` は従来どおり `first` / `after` で進む。
- 価格 evidence の鮮度は最新成約日時ではなく **取得時刻**（`market_fetch_state` の sales/floor fetch time）で判定する。TTL 超過の古い evidence は EvidenceAgent が黙ってフォールバック利用しない。
- 在籍シーズン（In-Season）Limited の直販 `TokenPrimaryOffer` の中央値は二次流通中央値の 1.2〜4.6 倍で、直販価格を出口価値には使えない。典型カードは EUR 0.7〜7 程度。
- 同一選手でも In-Season と Classic の中央値は大きく異なるため、成約・フロアは `(player_slug, rarity, in_season)` 単位で扱う。
- `marketFeeRateBasisPoints` は `Config` から取得できる。取得できない場合は設定値のフォールバックを使う。
- Gameweek クエリは `canCompose { value }` を含めて受理される。`liveSingleSaleOffers` は匿名の複雑度上限 500 のためページサイズを 8 以下に抑える（API Key ありでは 50 で動作確認済み）。

**2026-12-28 時点で実サーバー未検証のこと**
- **ライブ署名の受理**（Solana / Base の署名が実サーバーで受け入れられるか）。テストベクターとモック API でのみ検証済み。
- **注文送信**（`prepareAcceptOffer` → `acceptOffer`、`prepareBid` → `bid`、`prepareOffer` → `createSingleSaleOffer` の実送信・約定）。
- **ラインアップ提出**（`createOrUpdateSo5Lineup` → `confirmSo5Lineups` の実送信・受理）。
- 自動売買の収益性・優位性。**利益は保証されない**。バックテストは保存成約をエントリー代理とする仮説検証であり、実約定を保証しない。

---

## 1. 認証方式・レート制限・ペイロード制限（確認済）

### 1.1 認証方式の比較
| 方式 | 取得方法 | HTTP ヘッダー | 有効期限 / 制約 | 推奨用途 |
| :--- | :--- | :--- | :--- | :--- |
| **API Key** | `sorare.com/settings/developer` でセルフサービス発行 | `APIKEY: <key>` | レート上限・Depth/Complexity 上限引き上げ用。認証トークンと併用可能 | 全リクエスト（読み取り・監視・実行すべてで併用） |
| **OAuth 2.0** | `sorare.com/settings/developer`（Authorization Code / Client Credentials） | `Authorization: Bearer <access_token>` | `expires_in: 7200`（リフレッシュ可）。**単一スコープかつ読み取り専用制限あり**：メール、**将来のラインアップ・報酬**、報酬請求、入札・出品・オファー作成・承認、出金は **不可** | 読み取り専用の公開プロフィール・カード・オファー閲覧 |
| **GraphQL `signIn` JWT** | `GET /api/v1/users/<email>` で `salt` 取得 → bcrypt ハッシュ → `signIn` Mutation | `Authorization: Bearer <jwt>` + `JWT-AUD: <aud>` | **30日間有効・現在失効（revoke）不可**。全操作（将来ラインアップ取得・提出、売買 Mutation）に対応 | 実行用（`MODE=approval`/`auto`）および将来ラインアップ取得 |

### 1.2 2FA と IP 変更時の制約（確認済）
- 2FA 有効アカウントで `signIn` を呼ぶと `currentUser: null`, `errors: []`, `otpSessionChallenge: "<hex>"` が返り、2回目の `signIn(input: { otpSessionChallenge, otpAttempt })` が必要になる。
- **別 IP アドレスから JWT を再発行しようとすると自動的にメール 2FA が発動する**（`github.com/sorare/api/README.md` 明記）。
- **Terms & Conditions 更新時**: `must_accept_tcus` エラーとともに `tcuToken` が返るため、最新規約を確認したうえで `acceptTerms` が必要になる（自動承諾は禁止し人間確認を挟む設計とする）。
- **推奨アカウント分離**:
  - 市場スキャン・価格監視（`MODE=paper` / 常駐監視）は **読み取り専用別アカウント＋API Key**（または匿名＋API Key）を推奨。
  - 実売買・ラインアップ提出用 JWT とエクスポート秘密鍵は `MODE=approval` / `MODE=auto` 専用に隔離する。

### 1.3 レート制限・Depth / Complexity・413 対策（確認済）
| 区分 | Rate Limit | Depth Limit | Complexity Limit |
| :--- | :--- | :--- | :--- |
| Anonymous API calls | 20 calls / min | 7 | 500 |
| Anonymous subscription | — | 7 | 500 |
| Authenticated (JWT / OAuth) | 60 calls / min | 12 | 30,000 |
| Authenticated subscription | — | 9 | 1,500 |
| **API Key 付き** | **200 calls / min**（40 inflight queries） | 上記引き上げ適用 | 上記引き上げ適用 |

- **429 Too Many Requests**: `Retry-After: <seconds>` ヘッダーが付与されるため、必ず尊重してバックオフする。
- **413 Request Entity Too Large**: クエリ文字列＋`variables`＋`extensions` の合計ペイロードサイズ上限を超えると発生。対策として **フィールド選択を最小化**し、大量の `slugs` / `assetIds` はチャンク分割（例: 25〜50 件単位）する。
- **Complexity 計算注意**: `first: 50` を指定すると結果が 1 件でも 50 件分の Complexity が加算される。ページサイズを必要最小限（例: 20〜30）に抑える。
- **NBA / MLB クエリ**: 150 calls/min の固定上限（本プロジェクトは Football 対象）。

---

## 2. マーケット監視・取引系仕様（実スキーマ照合済）

### 2.1 確認できた Query（`schema/schema.graphql`）
- **設定・手数料・為替レート**:
  - `Query.config: Config!`
    - `exchangeRate { id time rates ethRates { ... } }`（取引 Mutation の `settlementInfo.exchangeRateId` に必須）
    - `marketFeeRateBasisPoints: Int!`
    - `secondaryMarketMinimumFee(receiverSlug: String): MonetaryAmount!`
    - `secondaryMarketPaymentFeeRates: [PaymentMethodFeeRate!]!`
    - `primaryMarketPaymentFeeRates: [PaymentMethodFeeRate!]!`
    - `baseBankAddress`, `solanaBankAuthority`
- **マーケット検索・フロア・成約履歴**:
  - `Query.tokens: TokenRoot!`
    - `liveSingleSaleOffers(after, before, first, last, playerSlug, sport, updatedAfter): TokenOfferConnection!`
    - `liveAuctions(after, before, first, last, sport, updatedAfter): TokenAuctionConnection!`
    - `tokenPrices(first, from, includePrivateSales, playerSlug!, printBatch, rarity!, season, seasonEligibility, to): [TokenPrice!]!`
      - `TokenPrice` には `id`, `date`, `amounts { eurCents usdCents gbpCents wei lamport referenceCurrency }`, `card`, `deal` が含まれる。
      - **2026-12-28 実サーバー確認**: `deal { __typename ... on TokenOffer { type } }` が受理される。`TokenOffer.type` は `SINGLE_SALE_OFFER` / `SINGLE_BUY_OFFER` 等。`SINGLE_SALE_OFFER` のみを出口価値・フロア・paper exit・backtest の根拠に使う。`SINGLE_BUY_OFFER` は maker paper 指値の約定判定にのみ使う。`TokenPrimaryOffer` は出口根拠に使わない。
      - `from` を省略すると `first` 行程度しか返らない実測挙動があるため、同期・スキャンは常に `from` を送信する。同一 root field は 1 クエリ 1 回だけ記述する。
      - 既存 SQLite に曖昧な `'TokenOffer'` として保存された行は除外し、再同期時に具体的な type へ更新する（重複としてスキップしない）。
    - `allCards(after, before, first, last, playerSlug, rarities, sport)`
  - `Query.football: FootballRoot!`
    - `allCards(...)`, `cards(...)`, `card(slug!)`, `cardByAssetId(assetId!)`
    - `Card` の価格関連フィールド: `liveSingleSaleOffer`, `latestEnglishAuction`, `lowestPriceCard`, `lowestPriceCardAnySeason`, `publicMinPrices`, `priceRange`, `blockchain`, `assetId`, `rarityTyped`（`Rarity`: `common | custom_series | limited | rare | super_rare | unique`）, `seasonYear`, `inSeasonEligible`, `power`, `xp`, `grade`, `sealed`
  - `Player` の価格・市場関連フィールド: `lowestPriceAnyCard`, `tokenPrices`, `cardSupply`

### 2.2 ActionCable リアルタイム購読（確認済）
- **URL**: `wss://ws.sorare.com/cable`
- **サブプロトコル**: `actioncable-v1-json`（Rails ActionCable / `{"channel": "GraphqlChannel"}`）
- **購読手順**:
  1. `{"command": "subscribe", "identifier": "{\"channel\":\"GraphqlChannel\"}"}` 送信、`confirm_subscription` 待機
  2. `{"command": "message", "identifier": "...", "data": "{\"query\":\"...\",\"variables\":{},\"operationName\":\"...\",\"action\":\"execute\"}"}` 送信
- **`type Subscription` に実在する主要購読**:
  - `anyCardWasUpdated(ages, cardEditions, events, owned, playerSlugs, positions, rarities, seasonStartYears, serialNumbers, shirtNumbers, slugs, sports): AnyCardSubscription`
    - `CardWasUpdatedEvent` 列挙値（実測）: `auction_event_bid`, `auction_event_bid_increased`, `auction_event_cancelled`, `auction_event_closed`, `auction_event_flagged`, `auction_event_successfull`（※スキーマ上の綴りが `successfull` である点に注意）, `offer_event_opened`, `offer_event_accepted`, `offer_event_cancelled`, `offer_event_flagged`, `card_event_revealed`, `card_event_sealed`, `card_event_unsealed`, `card_event_xp_event_added`, `so5_fixture_event_cards_leveled_up`
  - `tokenAuctionWasUpdated(sports: [Sport!]): TokenAuction`
  - `tokenOfferWasUpdated(sports: [Sport!]): TokenOffer`
  - `primaryOfferWasUpdated(sports: [Sport!]): TokenPrimaryOffer`
  - `gameWasUpdated: Game`
  - `currentUserWasUpdated: CurrentUser`（要認証）
- **運用上の注意点（公式 README 記載）**: サーバー側が一定時間後にイベント送信を停止する既知挙動があるため（`sorare/api#236`）、ping タイムアウト監視＋定期的な自動再接続（指数バックオフ）とイベント重複排除を必須実装とする。

### 2.3 2026年時点の Solana 移行後・取引 Mutation & 署名仕様（スキーマ確認済・実送信は未検証）
Player Cards は Solana 上で **Metaplex Bubblegum v2 compressed NFT** としてミントされ、Sorare の Transfer Proxy プログラム（`Gz9o1yxV5kVfyC53fFu7StTVeetPZWa2sohzvxJiLxMP`）経由で移転される。
暗号資産決済は **SOL（Solana Bank: `8JbCYE7Zobe45cbbHZYKF87bbJQ54oCowuAbB9QzSUxh`）** と **ETH（Base chain Bank: `0x7473899213aa6A3d321eCC2259F567EF1Af2acb8`）**、さらに法定通貨（EUR/USD/GBP ウォレット＝Mangopay 等）に対応している。`SupportedCurrency` は `EUR | GBP | LAMPORT | USD | WEI`。

#### スキーマ上確認できた取引 Mutation（2段階 Prepare → Sign → Execute。実サーバーでの署名受理・注文送信は未検証）
1. **オークション入札**: `prepareBid(input: prepareBidInput!)` → 署名 → `bid(input: bidInput!)`
2. **出品・ダイレクトオファー作成**: `prepareOffer(input: prepareOfferInput!)` → 署名 → `createSingleSaleOffer(input: createSingleSaleOfferInput!)` / `createDirectOffer(input: createDirectOfferInput!)`
3. **出品・オファー承諾（即決購入）**: `prepareAcceptOffer(input: prepareAcceptOfferInput!)` → 署名 → `acceptOffer(input: acceptOfferInput!)`
4. **オファー取消**: `cancelOffer(input: cancelOfferInput!)`（`blockchainId` 指定）

#### `AuthorizationRequest.request` の `__typename` 分岐と署名仕様（重要）
`@sorare/crypto` は旧 StarkEx 専用であり、**Solana / Base には使用できない**。返却される `AuthorizationRequest` ごとに `request.__typename` で分岐し、`AuthorizationApprovalInput`（`fingerprint` 必須）を組み立てる。

1. **Solana 鍵ペア導出（`examples/solanaKeyPair.js` 照合済）**:
   - エクスポートした Sorare（Ethereum）秘密鍵の 32 バイトをマスターシードとして **SLIP-0010 HD 導出**（パス `m/44'/501'/0'/0'`）→ Ed25519 鍵ペアを生成。
   - 導出アドレスが `request.senderAddress` と完全一致することを署名前に必ず検証する。
2. **`SolanaTokenTransferAuthorizationRequest`**（Solana 上のカード送信・出品時）:
   - メッセージ連結:
     `'TRANSFER:' + transferProxyProgramAddress + ':' + merkleTreeAddress + ':' + str(leafIndex) + ':' + nonce + ':' + str(expirationTimestamp) + ':' + receiverAddress + ':0x:' + originator`
   - **UTF-8 → SHA-256（32バイト）→ Ed25519 署名 → Base58 エンコード**
   - 注意: `assetId` と `senderAddress` は署名対象に含めない。`'0x'` はリテラル文字列。
   - 出力: `solanaTokenTransferApproval: { signature, nonce, expirationTimestamp }`
3. **`SolanaBankTransferAuthorizationRequest`**（SOL 決済時）:
   - **スキーマと公式例の差分確認済**: 公式 `examples/solanaBankTransfer.js` では `programAddress` と記述されているが、最新の `schema/schema.graphql` 上のフィールド名は **`bankProgramAddress`** である（実装時は `bankProgramAddress` を優先し互換参照する）。
   - メッセージ連結:
     `'TRANSFER_SOL:' + bankProgramAddress + ':' + authority + ':' + senderAddress + ':' + receiverAddress + ':' + amount + ':' + feeAmount + ':' + nonce + ':' + str(expirationTimestamp) + ':0x:' + originator`
   - UTF-8 → SHA-256 → Ed25519 署名 → Base58 エンコード。
   - 出力: `solanaBankTransferApproval: { signature, nonce, expirationTimestamp }`
4. **`EthereumBankTransferAuthorizationRequest`**（Base 上の ETH 決済時）:
   - ABI エンコード: `(address senderAddress, address receiverAddress, uint256 amount, uint256 feeAmount, uint64 deadline, bytes32 salt, address proxyAddress, bytes "0x", address contractAddress)`
   - `keccak256(abi_encoded)` を EIP-191 `personal_sign`（`eth_account` の `encode_defunct(primitive=digest)` 相当）で Ethereum 秘密鍵署名。
   - 出力: `ethereumBankTransferApproval: { signature, deadline, salt }`
5. **その他（未自動化・要確認）**:
   - `SolanaBankConditionalTransferAuthorizationRequest` / `EthereumBankConditionalTransferAuthorizationRequest` / `MangopayWalletTransferAuthorizationRequest` / 旧 `Starkex*` は返却時に安全のため自動署名を拒否（未サポート例外で中断）し、ログ記録＋人間確認にフォールバックする。
- **言語選定の確定**: Solana（SLIP-0010 + SHA-256 + Ed25519 + Base58）および Base（ABI + Keccak256 + EIP-191）は **いずれも純 Python で完全に再現・公式テストベクター検証可能** であるため、Node.js ブリッジ不要の **純 Python 3.12 構成** で統一する。

---

## 3. ゲームプレイ（Football / So5）仕様（実スキーマ照合済）

### 3.1 確認できた Query
- **所持カード**: `currentUser.cards(...)` または `football.allCards(ownedByMe: true, rarities: [limited], ...)`
- **選手スコア・試合・怪我/出場停止**:
  - `Player`: `slug`, `age`, `position`, `anyPositions`, `activeClub`, `playingStatus`, `activeInjuries`, `activeSuspensions`, `averageScore`, `lastFiveSo5Appearances`, `lastFifteenSo5Appearances`, `nextGame`, `futureGames`, `so5Scores`, `nextClassicFixtureProjectedScore`, `nextClassicFixturePlayingStatusOdds`
- **Gameweek / コンペティション / 現行ラインアップ**:
  - `Query.so5: So5Root!`
    - `so5Fixture(slug)` / `so5Fixtures(...)` / `featuredSo5Fixtures(...)` / `myOngoingSo5Fixture`
      - `So5Fixture`: `slug`, `gameWeek`, `startDate`, `endDate`, `cutOffDate`, `aasmState`, `canCompose`, `so5Leaderboards`, `mySo5Lineups`
    - `upcomingLeaderboards` / `upcomingLeaderboardsPaginated(rarities: [...])` / `so5Leaderboard(slug)`
      - `So5Leaderboard`: `id`, `slug`, `displayName`, `rarityType`, `mainRarityType`, `powerCap`, `teamsCap`, `cutOffDate`, `rules { ... }`（`So5Rules`: `age`, `rarities`, `rarityLimits`, `leagues`, `competitions`, `activeClubs`, `sameActiveClub`, `seasons`, `sumOfAverageScores`, `captainRarities`, `allowLegend` 等）
    - `myUpcomingLineupsPaginated` / `myOngoingAndRecentSo5Lineups`
      - `So5Lineup`: `id`, `name`, `draft`, `canEdit`, `confirmable`, `deletable`, `updatable`, `so5Appearances`, `so5Leaderboard`

### 3.2 確認できたラインアップ提出・更新 Mutation と制約
`schema/schema.graphql` にて以下の Mutation の実在を確認した：
- `createOrUpdateSo5Lineup(input: createOrUpdateSo5LineupInput!): CreateOrUpdateSo5LineupMutationPayload`
  - 主要入力: `so5LeaderboardId: ID!`, `so5LineupId: ID`（更新時）, `draft: Boolean = false`, `name: String`, `so5Appearances: [So5AppearanceInput!]!`（`cardSlug`, `captain: Boolean!`, `boost`, `index`）, `clientMutationId`
- `confirmSo5Lineups(input: confirmSo5LineupsInput!): confirmSo5LineupsPayload`
  - 主要入力: `so5LineupIds: [ID!]`, `so5LeagueIds: [ID!]`, `clientMutationId`
- `deleteSo5Lineup(input: deleteSo5LineupInput!): deleteSo5LineupPayload`
- 補助系（タスク / Pre-Set 関連）: `upsertTaskPreparedLineup`, `updateTaskPreparedLineupsCarryOver`, `loadPreviousLineup`, `loadSuggestedLineup`

#### 制約・未確認事項とフォールバック方針
- **確認できたこと**: `createOrUpdateSo5Lineup` と `confirmSo5Lineups` はスキーマ上に実在し、JWT 認証（OAuth 不可）で呼び出すインターフェースを持つ。
- **確認できなかったこと（実アカウントでの疎通未検証）**:
  - ラインアップ提出 Mutation の実サーバー送信・受理（2026-12-28 時点で未検証）。
  - `composeSessionId` や `entryItemId` / `managerTeamId` が特定のコンペティション（例: Arena や In-Season / Classic 区分）で必須になるかどうかのサーバー側バリデーション詳細。
  - 一部イベントや新形式コンペティションでフロントエンド専用チェックが入る可能性。
- **実装方針**:
  1. 提出アダプタは `createOrUpdateSo5Lineup` + `confirmSo5Lineups` に対応した実装を `paper` / `approval` / `auto` モードで用意する（`MODE=paper` では一切送信せずドライランログのみ記録）。
  2. サーバーバリデーションエラーまたは未認証・フォールバック設定時は自動的に **「締切前通知＋コピーしやすい Markdown 編成提案＋Pre-Set Lineups 運用補助」** へ安全にフォールバックする。

---

## 4. 利用規約・自動化・運用上の注意点

1. **公式 API の利用とスクレイピング禁止**:
   - Web 画面の HTML スクレイピングや非公式エンドポイントへのアクセスは避け、公式 GraphQL API（`https://api.sorare.com/graphql`）と公式 ActionCable（`wss://ws.sorare.com/cable`）のみを使用する。
2. **データセンター IP / WAF / 2FA リスク**:
   - クラウド / データセンター IP からの過剰アクセスは Cloudflare / WAF によるブロックや、IP 変更に伴う強制メール 2FA の原因になる。
   - **ローカル環境（自宅回線上の macOS `launchd` / Docker）での低頻度・API Key 併用運用**を基本とし、レート上限（200 calls/min）に対し安全マージン（例: 60 calls/min 以下）を設定する。
3. **規約改定・自動承諾禁止**:
   - `must_accept_tcus` 発生時は自動 `acceptTerms` を行わず、サーキットブレーカーを作動させて人間による規約確認を促す。
4. **資金・税務・自己責任**:
   - `MODE=paper` で十分な期間（目安 2〜4 週間、数十トレード以上）検証し、期待値モデル・スリッページ・流動性仮定の妥当性を確認するまで `MODE=approval` / `MODE=auto` へ移行しないこと。
