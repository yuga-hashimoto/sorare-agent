---
description: Non-negotiable safety, schema verification, and budget rules for the Sorare trading and gameplay agent.
---

# Sorare Agent Safety Rules

- **Secrets**: Never view, echo, log, or commit `.env`, `SORARE_ETH_PRIVATE_KEY`, JWTs, API keys, or keypair files.
- **Schema Truth**: Only use GraphQL queries, subscriptions, and mutations verified in `schema/schema.graphql` and `docs/sorare_api_notes.md`. Run the `sorare-schema-sync` skill before adding new API operations.
- **Paper-First**: Keep `SORARE_MODE=paper` unless the user explicitly approves `approval` or satisfies the `auto` double-lock (`SORARE_CONFIRM_AUTO_TRADING`).
- **Hard Guardrails**: Never bypass `HardGuardrails` (`€100` budget, `€20` max trade, `€15` daily loss stop, `≥80%` median listing floor, `STOP` kill switch).
- **MCP Discipline**: Use `sorare-read` for all analysis. Keep `sorare-exec` disabled by default and require explicit confirmation for every write call.
