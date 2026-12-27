"""Three-mode order execution dispatcher (paper / approval / auto) enforcing hard guardrails."""

from __future__ import annotations

import secrets as py_secrets
from typing import Any

from sorare_agent.api.graphql_client import SorareGraphQLClient
from sorare_agent.api.queries import (
    ACCEPT_OFFER_MUTATION,
    BID_MUTATION,
    CONFIG_QUERY,
    CREATE_SINGLE_SALE_OFFER_MUTATION,
    PREPARE_ACCEPT_OFFER_MUTATION,
    PREPARE_BID_MUTATION,
    PREPARE_OFFER_MUTATION,
)
from sorare_agent.config import AgentConfig, ExecutionMode
from sorare_agent.execution.signer import build_authorization_approvals
from sorare_agent.models import SupportedCurrency, TradeAction, TradeIntent, utc_now
from sorare_agent.safety.audit import AuditLogger
from sorare_agent.safety.guardrails import HardGuardrails
from sorare_agent.secrets import EnvSecretProvider, SecretProvider
from sorare_agent.storage.db import Database
from sorare_agent.trading.paper_broker import PaperBroker


class OrderExecutor:
    """Single choke point for all order execution; separates LLM intent from signing/sending."""

    def __init__(
        self,
        config: AgentConfig,
        db: Database,
        guardrails: HardGuardrails,
        audit: AuditLogger,
        paper_broker: PaperBroker,
        secrets: SecretProvider | None = None,
        exec_client: SorareGraphQLClient | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.guardrails = guardrails
        self.audit = audit
        self.paper_broker = paper_broker
        self.secrets = secrets or EnvSecretProvider()
        self.exec_client = exec_client

    async def process_intent(
        self,
        intent: TradeIntent,
        *,
        human_approved: bool = False,
        actor: str = "strategy",
    ) -> dict[str, Any]:
        mode = self.config.mode

        # MODE=paper: NEVER touches live signing or GraphQL mutations
        if mode == ExecutionMode.PAPER:
            if intent.action in (TradeAction.BUY_OFFER, TradeAction.BID_AUCTION):
                return self.paper_broker.submit_paper_buy(intent)
            # For LIST_FOR_SALE / CANCEL_OFFER in paper mode, still validate guardrails & record intent
            decision = self.guardrails.evaluate_trade(intent, is_live_send=False, actor=actor)
            status = "executed_paper" if decision.allowed else "blocked"
            self.db.save_trade_intent(intent, status=status, mode="paper")
            return {"executed": decision.allowed, "status": status, "reasons": decision.reasons}

        # MODE=approval without human confirmation -> stage pending approval only
        if mode == ExecutionMode.APPROVAL and not human_approved:
            decision = self.guardrails.evaluate_trade(intent, is_live_send=False, human_approved=False, actor=actor)
            if not decision.allowed:
                self.db.save_trade_intent(intent, status="blocked", mode="approval")
                return {"executed": False, "status": "blocked", "reasons": decision.reasons}
            self.db.save_trade_intent(intent, status="pending_approval", mode="approval")
            return {
                "executed": False,
                "status": "pending_approval",
                "intent_id": intent.intent_id,
                "summary": {
                    "action": intent.action.value,
                    "card_slug": intent.card_slug,
                    "price_eur": intent.price_eur,
                    "expected_profit_eur": intent.expected_profit_eur,
                    "expected_roi": intent.expected_roi,
                    "fee_eur": intent.fee_eur,
                    "reason": intent.reason,
                },
            }

        # Live execution path (MODE=approval with human_approved=True, OR MODE=auto with double lock)
        decision = self.guardrails.evaluate_trade(
            intent,
            is_live_send=True,
            human_approved=human_approved,
            actor=actor,
        )
        if not decision.allowed:
            self.db.save_trade_intent(intent, status="blocked", mode=mode.value)
            return {"executed": False, "status": "blocked", "reasons": decision.reasons}

        if self.exec_client is None:
            return {"executed": False, "status": "error", "reasons": ["Authenticated exec GraphQL client is not configured"]}

        eth_priv = self.secrets.get("SORARE_ETH_PRIVATE_KEY")
        if not eth_priv:
            return {"executed": False, "status": "error", "reasons": ["SORARE_ETH_PRIVATE_KEY is missing in secret store"]}

        return await self._execute_live_mutation(intent, eth_priv)

    async def _execute_live_mutation(self, intent: TradeIntent, eth_priv: str) -> dict[str, Any]:
        assert self.exec_client is not None
        cfg_data = await self.exec_client.execute(CONFIG_QUERY)
        exchange_rate_id = cfg_data["config"]["exchangeRate"]["id"]
        client_mutation_id = py_secrets.token_hex(8)
        eur_cents = str(int(round(intent.price_eur * 100)))

        if intent.action == TradeAction.BUY_OFFER and intent.offer_id:
            settlement = {
                "currency": intent.currency.value,
                "paymentMethod": "WALLET",
                "exchangeRateId": exchange_rate_id,
            }
            prep = await self.exec_client.execute(
                PREPARE_ACCEPT_OFFER_MUTATION,
                {"input": {"offerId": intent.offer_id, "settlementInfo": settlement}},
            )
            auths = prep["prepareAcceptOffer"]["authorizations"]
            approvals = build_authorization_approvals(eth_priv, auths)
            res = await self.exec_client.execute(
                ACCEPT_OFFER_MUTATION,
                {
                    "input": {
                        "approvals": approvals,
                        "offerId": intent.offer_id,
                        "settlementInfo": settlement,
                        "clientMutationId": client_mutation_id,
                    }
                },
            )
            external_id = (res["acceptOffer"].get("tokenOffer") or {}).get("id")

        elif intent.action == TradeAction.BID_AUCTION and intent.auction_id:
            settlement = {
                "currency": intent.currency.value,
                "paymentMethod": "WALLET",
                "exchangeRateId": exchange_rate_id,
            }
            prep = await self.exec_client.execute(
                PREPARE_BID_MUTATION,
                {"input": {"auctionId": intent.auction_id, "amount": eur_cents, "settlementInfo": settlement}},
            )
            auths = prep["prepareBid"]["authorizations"]
            approvals = build_authorization_approvals(eth_priv, auths)
            res = await self.exec_client.execute(
                BID_MUTATION,
                {
                    "input": {
                        "approvals": approvals,
                        "auctionId": intent.auction_id,
                        "amount": eur_cents,
                        "settlementInfo": settlement,
                        "clientMutationId": client_mutation_id,
                    }
                },
            )
            external_id = (res["bid"].get("tokenBid") or {}).get("id")

        elif intent.action == TradeAction.LIST_FOR_SALE and intent.asset_id:
            receive_amount = {"amount": eur_cents, "currency": SupportedCurrency.EUR.value}
            prep = await self.exec_client.execute(
                PREPARE_OFFER_MUTATION,
                {
                    "input": {
                        "sendAssetIds": [intent.asset_id],
                        "receiveAssetIds": [],
                        "receiveAmount": receive_amount,
                        "clientMutationId": client_mutation_id,
                    }
                },
            )
            auths = prep["prepareOffer"]["authorizations"]
            approvals = build_authorization_approvals(eth_priv, auths)
            res = await self.exec_client.execute(
                CREATE_SINGLE_SALE_OFFER_MUTATION,
                {
                    "input": {
                        "approvals": approvals,
                        "dealId": py_secrets.token_hex(8),
                        "assetId": intent.asset_id,
                        "receiveAmount": receive_amount,
                        "clientMutationId": client_mutation_id,
                    }
                },
            )
            external_id = (res["createSingleSaleOffer"].get("tokenOffer") or {}).get("id")
        else:
            return {"executed": False, "status": "error", "reasons": [f"Unsupported or incomplete live action: {intent.action}"]}

        self.db.save_trade_intent(intent, status="executed_live", mode=self.config.mode.value)
        self.audit.log(
            "live_order_executed",
            self.config.mode.value,
            "order_executor",
            "executed",
            {"intent_id": intent.intent_id, "external_id": external_id, "action": intent.action.value},
        )
        return {"executed": True, "status": "executed_live", "external_id": external_id, "ts": utc_now().isoformat()}
