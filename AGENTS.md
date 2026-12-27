# Sorare Agent Safety & Engineering Rules

1. **Secrets Isolation**: NEVER read, print, log, commit, or request `.env`, private keys (`*.pem`, `*.key`, `*keypair*.json`), JWTs, or OAuth secrets in LLM context. Emit only structured JSON intents (`TradeIntent` / `LineupIntent`); signing stays strictly inside deterministic Python code (`src/sorare_agent/execution/signer.py`).
2. **Schema Compliance (No Hallucination)**: NEVER invent Sorare GraphQL types, fields, enums, or mutations from memory. Always verify against `schema/schema.graphql` and `docs/sorare_api_notes.md`.
3. **Paper-First & Mode Separation**: Default to `SORARE_MODE=paper`. Never switch to `SORARE_MODE=auto` or bypass `HardGuardrails` / `STOP` kill switch.
4. **Hard Budget Caps**: Initial Limited Football verification limits are €100 total budget, €20 max single trade, €15 max daily loss, and ≥80% of market median for sale listings.
5. **Detailed Rules**: See `.agents/rules/sorare-safety.md` and `.agents/skills/`.
