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
   - Update `docs/sorare_api_notes.md` with the new SHA-256, date, and verified changes.
   - Run `.venv/bin/pytest` to verify all unit and dry-run tests pass.
