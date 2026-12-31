---
name: sorare-schema-sync
description: >-
  Use this skill when syncing the latest Sorare GraphQL schema from api.sorare.com,
  verifying SHA-256 checksums, checking for breaking GraphQL changes in queries/mutations,
  or updating docs/sorare_api_notes.md.
---

# Sorare Schema Sync & Diff Check

Never guess Sorare GraphQL field names, enums, or mutations. Always sync and verify against the live schema before modifying `src/sorare_agent/api/queries.py`.

## Steps

1. **Fetch the latest schema and compare SHA-256**:
   ```bash
   mkdir -p schema
   curl -fsSL https://api.sorare.com/graphql/schema -o schema/schema.graphql.new
   sha256sum schema/schema.graphql.new
   cat schema/schema.sha256
   ```
2. **If unchanged**: remove `schema/schema.graphql.new` and report that the schema is up to date.
3. **If changed**:
   - Move `schema/schema.graphql.new` to `schema/schema.graphql` and update `schema/schema.sha256`.
   - Inspect diffs affecting used operations in `src/sorare_agent/api/queries.py` (`Config`, `TokenRoot`, `FootballRoot`, `So5Root`, `Subscription`, `prepareBid`, `bid`, `prepareOffer`, `createSingleSaleOffer`, `prepareAcceptOffer`, `acceptOffer`, `createOrUpdateSo5Lineup`, `confirmSo5Lineups`, `SolanaTokenTransferAuthorizationRequest`, `SolanaBankTransferAuthorizationRequest`, `EthereumBankTransferAuthorizationRequest`).
   - Preserve the 2026-12-28 verified query shapes:
     - `tokenPrices` always sends `from` (without it the server returned at most `first` rows rather than the window).
     - The same root field may appear only once per query, so fetch one `(player, season class)` per request.
     - `liveSingleSaleOffers(..., updatedAfter: ISO8601DateTime)` is accepted. As verified on 2027-01-01, offers are ascending (`first` gives the oldest), `last: N` returns the newest N, and `pageInfo { hasPreviousPage startCursor }` + `before: startCursor` pages backwards contiguously with `updatedAfter` (nodes inside a page stay ascending, newest last). Keep both query callers working when editing it: scout pages newest-first with `last`/`before` and must never send `first`/`after`; `fetch_rival_floor` keeps paging forward with `first`/`after`. Do not put a default on `$first` (it must not apply when the scout sends `last`), and make sure every caller passes a page size explicitly.
     - `deal { __typename ... on TokenOffer { type } }` is accepted; store the specific `TokenOffer.type` (`SINGLE_SALE_OFFER` / `SINGLE_BUY_OFFER`). Only `SINGLE_SALE_OFFER` is exit-value evidence.
     - Never invent fields; report anything missing instead of guessing.
   - Update `docs/sorare_api_notes.md` with the new SHA-256, date, and verified changes.
   - Run `.venv/bin/pytest` to verify all unit and dry-run tests pass.
   - Remember: schema-level checks do not verify live signing, order submission, or lineup submission; those were still untested against the real server as of 2026-12-28. Never claim profit is guaranteed.
