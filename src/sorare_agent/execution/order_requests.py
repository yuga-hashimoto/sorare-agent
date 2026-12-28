"""Per-action GraphQL prepare/final builders and pre-signing authorization checks."""

from __future__ import annotations

import secrets as py_secrets
from typing import Any

from sorare_agent.api.money import amount_to_eur
from sorare_agent.api.queries import (
    ACCEPT_OFFER_MUTATION,
    BID_MUTATION,
    CREATE_SINGLE_SALE_OFFER_MUTATION,
    PREPARE_ACCEPT_OFFER_MUTATION,
    PREPARE_BID_MUTATION,
    PREPARE_OFFER_MUTATION,
)
from sorare_agent.models import SupportedCurrency, TradeAction, TradeIntent

BANK_TYPENAMES = {
    "SolanaBankTransferAuthorizationRequest": "lamport",
    "EthereumBankTransferAuthorizationRequest": "wei",
}
TOKEN_TRANSFER_TYPENAME = "SolanaTokenTransferAuthorizationRequest"
BUY_ACTIONS = (TradeAction.BUY_OFFER, TradeAction.BID_AUCTION)


class AuthorizationCheckError(ValueError):
    """Raised when prepared authorizations do not match the signed intent."""


def prepare_request(
    intent: TradeIntent,
    settlement: dict[str, Any],
    client_mutation_id: str,
    eur_cents: str,
) -> tuple[str, dict[str, Any], str] | None:
    """Return (prepare_mutation, variables, response_key) for the intent action."""
    if intent.action == TradeAction.BUY_OFFER and intent.offer_id:
        variables = {"input": {"offerId": intent.offer_id, "settlementInfo": settlement}}
        return PREPARE_ACCEPT_OFFER_MUTATION, variables, "prepareAcceptOffer"
    if intent.action == TradeAction.BID_AUCTION and intent.auction_id:
        variables = {
            "input": {
                "auctionId": intent.auction_id,
                "amount": eur_cents,
                "settlementInfo": settlement,
            }
        }
        return PREPARE_BID_MUTATION, variables, "prepareBid"
    if intent.action == TradeAction.LIST_FOR_SALE and intent.asset_id:
        variables = {
            "input": {
                "sendAssetIds": [intent.asset_id],
                "receiveAssetIds": [],
                "receiveAmount": {"amount": eur_cents, "currency": SupportedCurrency.EUR.value},
                "clientMutationId": client_mutation_id,
            }
        }
        return PREPARE_OFFER_MUTATION, variables, "prepareOffer"
    return None


def final_request(
    intent: TradeIntent,
    approvals: list[dict[str, Any]],
    settlement: dict[str, Any],
    client_mutation_id: str,
    eur_cents: str,
) -> tuple[str, dict[str, Any], str, tuple[str, ...]] | None:
    """Return (final_mutation, variables, response_key, external_id_path)."""
    if intent.action == TradeAction.BUY_OFFER and intent.offer_id:
        variables = {
            "input": {
                "approvals": approvals,
                "offerId": intent.offer_id,
                "settlementInfo": settlement,
                "clientMutationId": client_mutation_id,
            }
        }
        return ACCEPT_OFFER_MUTATION, variables, "acceptOffer", ("tokenOffer", "id")
    if intent.action == TradeAction.BID_AUCTION and intent.auction_id:
        variables = {
            "input": {
                "approvals": approvals,
                "auctionId": intent.auction_id,
                "amount": eur_cents,
                "settlementInfo": settlement,
                "clientMutationId": client_mutation_id,
            }
        }
        return BID_MUTATION, variables, "bid", ("tokenBid", "id")
    if intent.action == TradeAction.LIST_FOR_SALE and intent.asset_id:
        variables = {
            "input": {
                "approvals": approvals,
                "dealId": py_secrets.token_hex(8),
                "assetId": intent.asset_id,
                "receiveAmount": {"amount": eur_cents, "currency": SupportedCurrency.EUR.value},
                "clientMutationId": client_mutation_id,
            }
        }
        return CREATE_SINGLE_SALE_OFFER_MUTATION, variables, "createSingleSaleOffer", ("tokenOffer", "id")
    return None


def _parse_units(value: Any, field_name: str) -> int:
    if value is None or isinstance(value, bool):
        raise AuthorizationCheckError(f"Authorization {field_name} is missing")
    try:
        units = int(str(value))
    except (TypeError, ValueError) as exc:
        raise AuthorizationCheckError(f"Authorization {field_name} is unparsable: {value!r}") from exc
    if units < 0:
        raise AuthorizationCheckError(f"Authorization {field_name} is negative: {value!r}")
    return units


def _bank_transfer_eur(auth: dict[str, Any], rates: dict[str, Any]) -> float:
    req = auth.get("request") or {}
    typename = str(req.get("__typename") or "")
    unit = BANK_TYPENAMES[typename]
    amount = _parse_units(req.get("amount"), "amount")
    fee = _parse_units(req.get("feeAmount"), "feeAmount")
    eur = amount_to_eur({unit: amount + fee}, rates)
    if eur is None:
        raise AuthorizationCheckError(
            f"Cannot convert authorization {unit} amount+fee to EUR (missing rates or unusable amount)"
        )
    return eur


def verify_authorizations(
    action: TradeAction,
    intent: TradeIntent,
    authorizations: list[dict[str, Any]],
    rates: dict[str, Any],
    tolerance_ratio: float,
) -> None:
    """Verify prepared authorization requests before any signing occurs."""
    if action in BUY_ACTIONS:
        if not authorizations:
            raise AuthorizationCheckError(f"{action.value} prepare returned no authorizations to sign")
        total_eur = 0.0
        for auth in authorizations:
            req = auth.get("request") or {}
            if str(req.get("__typename") or "") in BANK_TYPENAMES:
                total_eur += _bank_transfer_eur(auth, rates)
        max_allowed = intent.price_eur * (1.0 + tolerance_ratio)
        if total_eur > max_allowed + 1e-9:
            raise AuthorizationCheckError(
                f"Authorization total €{total_eur:.4f} exceeds intent price €{intent.price_eur:.2f} "
                f"by more than tolerance {tolerance_ratio:.1%}"
            )
        return

    if action == TradeAction.LIST_FOR_SALE:
        for auth in authorizations:
            req = auth.get("request") or {}
            typename = str(req.get("__typename") or "")
            if typename in BANK_TYPENAMES:
                raise AuthorizationCheckError("Listing authorization must not include a bank transfer")
            if typename == TOKEN_TRANSFER_TYPENAME:
                asset_id = req.get("assetId")
                if not asset_id or str(asset_id) != str(intent.asset_id):
                    raise AuthorizationCheckError(
                        f"Token transfer assetId {asset_id!r} does not match intent asset_id {intent.asset_id!r}"
                    )
