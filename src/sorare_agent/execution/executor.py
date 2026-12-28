"""Three-mode order execution dispatcher (paper / approval / auto) enforcing hard guardrails."""

from __future__ import annotations

import asyncio
import secrets as py_secrets
from datetime import timedelta
from typing import Any
from uuid import uuid4

from sorare_agent.api.graphql_client import SorareAPIError, SorareGraphQLClient
from sorare_agent.api.money import extract_exchange_rates
from sorare_agent.api.queries import CONFIG_QUERY
from sorare_agent.config import AgentConfig, ExecutionMode
from sorare_agent.execution.order_requests import (
    AuthorizationCheckError,
    final_request,
    prepare_request,
    verify_authorizations,
)
from sorare_agent.execution.signer import (
    UnsupportedAuthorizationError,
    build_authorization_approvals,
)
from sorare_agent.models import TradeAction, TradeIntent, is_maker_intent, utc_now
from sorare_agent.safety.audit import AuditLogger
from sorare_agent.safety.guardrails import BUY_ACTIONS, HardGuardrails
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

        # Maker strategy is PAPER-ONLY: it has no live mutation and is refused in approval/auto.
        if is_maker_intent(intent) and mode != ExecutionMode.PAPER:
            reason = f"maker strategy is paper-only; refused in MODE={mode.value}"
            self.db.save_trade_intent(intent, status="blocked", mode=mode.value)
            self.audit.log(
                "maker_refused_non_paper",
                mode.value,
                actor,
                "blocked",
                {"intent_id": intent.intent_id, "reasons": [reason]},
            )
            return {"executed": False, "status": "blocked", "reasons": [reason]}

        # MODE=paper: NEVER touches live signing or GraphQL mutations
        if mode == ExecutionMode.PAPER:
            if intent.action == TradeAction.LIST_FOR_SALE:
                return self.paper_broker.submit_paper_listing(intent)
            if intent.action in BUY_ACTIONS:
                if is_maker_intent(intent):
                    return self.paper_broker.place_maker_bid(intent)
                return self.paper_broker.submit_paper_buy(intent)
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

        # Live path: claim staged approval atomically if still pending
        existing = self.db.get_trade_intent(intent.intent_id)
        if mode == ExecutionMode.APPROVAL and existing is not None and existing["status"] == "pending_approval":
            outcome, _ = self.db.claim_pending_intent(intent.intent_id, self.config.pending_intent_ttl_minutes)
            if outcome != "claimed":
                return self._claim_failure(outcome, intent.intent_id)
        elif existing is not None and existing["status"] not in ("executing", "pending_approval") or mode == ExecutionMode.APPROVAL and existing is None and not human_approved:
            return self._claim_failure("invalid_state", intent.intent_id)

        decision = self.guardrails.evaluate_trade(
            intent,
            is_live_send=True,
            human_approved=human_approved,
            actor=actor,
        )
        if not decision.allowed:
            self._set_intent_status(intent, existing, "blocked", mode.value)
            return {"executed": False, "status": "blocked", "reasons": decision.reasons}

        if self.exec_client is None:
            self._set_intent_status(intent, existing, "failed", mode.value)
            return {
                "executed": False,
                "status": "error",
                "reasons": ["Authenticated exec GraphQL client is not configured"],
            }

        eth_priv = self.secrets.get("SORARE_ETH_PRIVATE_KEY")
        if not eth_priv:
            self._set_intent_status(intent, existing, "failed", mode.value)
            return {"executed": False, "status": "error", "reasons": ["SORARE_ETH_PRIVATE_KEY is missing in secret store"]}

        self._set_intent_status(intent, existing, "executing", mode.value)
        order_id = f"live-ord-{uuid4().hex[:12]}"
        reservation = self.guardrails.reserve_live_order(intent, order_id=order_id, actor=actor)
        if not reservation.allowed:
            self._set_intent_status(intent, existing, "blocked", mode.value)
            return {"executed": False, "status": "blocked", "reasons": reservation.reasons}

        return await self._execute_live_mutation(intent, eth_priv, order_id)

    def _set_intent_status(
        self,
        intent: TradeIntent,
        existing: dict[str, Any] | None,
        status: str,
        mode_value: str,
    ) -> None:
        if existing is None:
            self.db.save_trade_intent(intent, status=status, mode=mode_value)
        else:
            self.db.update_intent_status(intent.intent_id, status)

    def _claim_failure(self, outcome: str, intent_id: str) -> dict[str, Any]:
        messages = {
            "not_found": f"TradeIntent '{intent_id}' not found",
            "expired": f"TradeIntent '{intent_id}' expired before approval",
            "invalid_state": f"TradeIntent '{intent_id}' is not pending_approval",
        }
        status = outcome if outcome in messages else "invalid_state"
        return {"executed": False, "status": status, "reasons": [messages[status]]}

    def _fail_before_final(
        self, intent: TradeIntent, order_id: str, reasons: list[str], status: str = "failed"
    ) -> dict[str, Any]:
        self.db.mark_order_failed(order_id, "; ".join(reasons))
        self.db.update_intent_status(intent.intent_id, "failed" if status == "failed" else status)
        self.audit.log(
            "live_order_failed",
            self.config.mode.value,
            "order_executor",
            status,
            {"intent_id": intent.intent_id, "order_id": order_id, "reasons": reasons},
        )
        return {"executed": False, "status": status, "order_id": order_id, "reasons": reasons}

    def _unknown_outcome(self, intent: TradeIntent, order_id: str, detail: str) -> dict[str, Any]:
        message = (
            f"Order outcome is unknown after final mutation ({detail}); reservation kept and circuit breaker "
            f"tripped. Reconcile by hand: sorare-agent reconcile {order_id} --outcome filled|failed"
        )
        self.db.mark_order_unknown(order_id, message)
        self.db.trip_circuit_breaker(message)
        self.db.update_intent_status(intent.intent_id, "unknown")
        self.audit.log(
            "live_order_unknown",
            self.config.mode.value,
            "order_executor",
            "unknown",
            {"intent_id": intent.intent_id, "order_id": order_id, "detail": detail},
        )
        return {
            "executed": False,
            "status": "unknown",
            "order_id": order_id,
            "reasons": [message],
            "reconcile_required": True,
        }

    @staticmethod
    def _payload_errors(payload: dict[str, Any] | None) -> list[str]:
        if not payload:
            return []
        return [str(e.get("message", e)) if isinstance(e, dict) else str(e) for e in (payload.get("errors") or [])]

    def _parse_mutation_payload(
        self, data: dict[str, Any] | None, key: str
    ) -> tuple[dict[str, Any] | None, list[str]]:
        payload = data.get(key) if isinstance(data, dict) else None
        if not isinstance(payload, dict):
            return None, []
        return payload, self._payload_errors(payload)

    async def _execute_live_mutation(self, intent: TradeIntent, eth_priv: str, order_id: str) -> dict[str, Any]:
        assert self.exec_client is not None
        try:
            cfg_data = await self.exec_client.execute(CONFIG_QUERY)
            exchange_rate_id = cfg_data["config"]["exchangeRate"]["id"]
        except (SorareAPIError, KeyError, TypeError, ValueError) as exc:
            return self._fail_before_final(intent, order_id, [f"Config query failed before mutation: {exc}"])

        rates = extract_exchange_rates(cfg_data)
        client_mutation_id = py_secrets.token_hex(8)
        eur_cents = str(round(intent.price_eur * 100))
        settlement = {
            "currency": intent.currency.value,
            "paymentMethod": "WALLET",
            "exchangeRateId": exchange_rate_id,
        }
        prepared = prepare_request(intent, settlement, client_mutation_id, eur_cents)
        if prepared is None:
            return self._fail_before_final(
                intent, order_id, [f"Unsupported or incomplete live action: {intent.action}"]
            )
        prepare_query, prepare_variables, prepare_key = prepared

        try:
            prep = await self.exec_client.execute(prepare_query, prepare_variables)
            prep_payload, prep_errors = self._parse_mutation_payload(prep, prepare_key)
            if prep_payload is None:
                return self._fail_before_final(intent, order_id, [f"{prepare_key} payload missing"])
            if prep_errors:
                return self._fail_before_final(
                    intent, order_id, [f"{prepare_key} errors: {'; '.join(prep_errors)}"]
                )
            raw_auths = prep_payload.get("authorizations")
            authorizations = raw_auths if isinstance(raw_auths, list) else []
            verify_authorizations(
                intent.action,
                intent,
                authorizations,
                rates,
                self.config.effective_authorization_tolerance_ratio,
            )
            approvals = build_authorization_approvals(eth_priv, authorizations)
            reasons = self._final_precondition_reasons()
            if reasons:
                return self._block_before_final(intent, order_id, reasons)
            final_spec = final_request(intent, approvals, settlement, client_mutation_id, eur_cents)
            if final_spec is None:
                return self._fail_before_final(
                    intent, order_id, [f"Unsupported or incomplete live action: {intent.action}"]
                )
        except (
            SorareAPIError,
            AuthorizationCheckError,
            UnsupportedAuthorizationError,
            ValueError,
            KeyError,
            TypeError,
        ) as exc:
            return self._fail_before_final(intent, order_id, [f"Prepare/signing failed before final mutation: {exc}"])

        final_query, final_variables, final_key, external_path = final_spec
        return await self._send_final(
            intent, order_id, final_query, final_variables, final_key, external_path
        )

    def _final_precondition_reasons(self) -> list[str]:
        reasons: list[str] = []
        if self.config.is_kill_switch_active:
            reasons.append(f"Kill switch active ({self.config.kill_switch_file} exists)")
        cb = self.db.get_circuit_breaker()
        if int(cb.get("tripped", 0)) == 1:
            reasons.append(f"Circuit breaker tripped: {cb.get('reason') or 'unknown'}")
        return reasons

    def _block_before_final(self, intent: TradeIntent, order_id: str, reasons: list[str]) -> dict[str, Any]:
        # Final mutation must not be sent; reservation is released
        self.db.mark_order_failed(order_id, "; ".join(reasons))
        self.db.update_intent_status(intent.intent_id, "blocked")
        self.audit.log(
            "live_order_blocked_before_final",
            self.config.mode.value,
            "order_executor",
            "blocked",
            {"intent_id": intent.intent_id, "order_id": order_id, "reasons": reasons},
        )
        return {"executed": False, "status": "blocked", "order_id": order_id, "reasons": reasons}

    async def _send_final(
        self,
        intent: TradeIntent,
        order_id: str,
        mutation: str,
        variables: dict[str, Any],
        response_key: str,
        external_id_path: tuple[str, ...],
    ) -> dict[str, Any]:
        assert self.exec_client is not None
        try:
            try:
                res = await self.exec_client.execute(mutation, variables)
            except SorareAPIError as exc:
                return self._classify_final_api_error(intent, order_id, exc)
            return self._finalize_response(intent, order_id, res, response_key, external_id_path)
        except asyncio.CancelledError:
            self._unknown_outcome(intent, order_id, "cancelled after final request")
            raise
        except BaseException as exc:
            result = self._unknown_outcome(intent, order_id, f"{type(exc).__name__}: {exc}")
            if isinstance(exc, Exception):
                return result
            raise

    def _classify_final_api_error(
        self, intent: TradeIntent, order_id: str, exc: SorareAPIError
    ) -> dict[str, Any]:
        status = exc.status_code
        if status is not None and 400 <= status < 500 and status not in (408, 409):
            return self._fail_before_final(intent, order_id, [f"Server rejected final mutation: {exc}"])
        return self._unknown_outcome(intent, order_id, str(exc))

    def _finalize_response(
        self,
        intent: TradeIntent,
        order_id: str,
        res: dict[str, Any],
        response_key: str,
        external_id_path: tuple[str, ...],
    ) -> dict[str, Any]:
        payload, payload_errors = self._parse_mutation_payload(res, response_key)
        if payload is None:
            return self._unknown_outcome(intent, order_id, f"missing {response_key} payload")
        if payload_errors:
            return self._fail_before_final(intent, order_id, [f"{response_key} errors: {'; '.join(payload_errors)}"])

        external_id = self._extract_external_id(payload, external_id_path)
        if not external_id:
            return self._unknown_outcome(intent, order_id, "missing external id")

        order_status = "open"
        position_id: str | None = None
        if intent.action == TradeAction.BUY_OFFER:
            target_exit = round(max(intent.market_median_eur, intent.price_eur * 1.18), 4)
            sellable_after = None
            if intent.sellable_after is not None:
                sellable_after = intent.sellable_after.isoformat()
            elif intent.bought_with_discount_credits:
                sellable_after = (
                    utc_now() + timedelta(days=self.config.discount_credit_lock_days)
                ).isoformat()
            position_id = self.db.finalize_buy_order(
                order_id,
                external_id,
                target_exit_eur=target_exit,
                current_floor_eur=intent.market_floor_eur,
                sellable_after=sellable_after,
                asset_id=intent.asset_id,
            )
            order_status = "filled"
        elif intent.action == TradeAction.BID_AUCTION:
            self.db.mark_order_open(order_id, external_id)
            order_status = "open"
        else:
            self.db.complete_order(order_id, external_id, status="open")
            order_status = "open"

        self.db.update_intent_status(intent.intent_id, "executed_live")
        self.audit.log(
            "live_order_executed",
            self.config.mode.value,
            "order_executor",
            "executed",
            {
                "intent_id": intent.intent_id,
                "order_id": order_id,
                "external_id": external_id,
                "action": intent.action.value,
                "order_status": order_status,
            },
        )
        result: dict[str, Any] = {
            "executed": True,
            "status": "executed_live",
            "order_status": order_status,
            "external_id": external_id,
            "order_id": order_id,
            "ts": utc_now().isoformat(),
        }
        if position_id:
            result["position_id"] = position_id
        return result

    @staticmethod
    def _extract_external_id(payload: dict[str, Any], path: tuple[str, ...]) -> str | None:
        node: Any = payload
        for key in path:
            if not isinstance(node, dict):
                return None
            node = node.get(key)
        return str(node) if node else None
