"""Conversion of Sorare MonetaryAmount payloads into EUR without guessing rates.

Sorare listings and sales populate only the field matching ``referenceCurrency``;
the other amount fields are null.  Conversion prefers ``eurCents`` and uses the
GraphQL ``config.exchangeRate.rates`` snapshot for every other currency.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from sorare_agent.models import SupportedCurrency

WEI_PER_ETH = 10**18
LAMPORTS_PER_SOL = 10**9


def _as_positive_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0.0 else None


def _rate(rates: Mapping[str, Any] | None, *path: str) -> float | None:
    if not isinstance(rates, Mapping):
        return None
    node: Any = rates
    for key in path:
        if not isinstance(node, Mapping):
            return None
        # Accept exact and case-insensitive keys
        if key in node:
            node = node[key]
        else:
            lowered = {str(k).lower(): v for k, v in node.items()}
            if key.lower() not in lowered:
                return None
            node = lowered[key.lower()]
    return _as_positive_float(node)


def _eth_rate(rates: Mapping[str, Any] | None, currency: str) -> float | None:
    """Return units of ``currency`` per 1 ETH from exchangeRate.rates."""
    return _rate(rates, "eth", currency)


def _eur_from_usd_cents(cents: Any, rates: Mapping[str, Any] | None) -> float | None:
    amount = _as_positive_float(cents)
    usd_per_eth = _eth_rate(rates, "usd")
    eur_per_eth = _eth_rate(rates, "eur")
    if amount is None or usd_per_eth is None or eur_per_eth is None:
        return None
    return (amount / 100.0) / usd_per_eth * eur_per_eth


def _eur_from_gbp_cents(cents: Any, rates: Mapping[str, Any] | None) -> float | None:
    amount = _as_positive_float(cents)
    gbp_per_eth = _eth_rate(rates, "gbp")
    eur_per_eth = _eth_rate(rates, "eur")
    if amount is None or gbp_per_eth is None or eur_per_eth is None:
        return None
    return (amount / 100.0) / gbp_per_eth * eur_per_eth


def _eur_from_wei(wei: Any, rates: Mapping[str, Any] | None) -> float | None:
    amount = _as_positive_float(wei)
    if amount is None:
        return None
    eur_per_eth = _eth_rate(rates, "eur")
    if eur_per_eth is not None:
        return amount / WEI_PER_ETH * eur_per_eth
    # Optional direct wei -> EUR rate fallback when eth rates are absent
    direct = _rate(rates, "wei", "eur")
    return amount * direct if direct is not None else None


def _eur_from_lamport(lamport: Any, rates: Mapping[str, Any] | None) -> float | None:
    amount = _as_positive_float(lamport)
    sol_per_eth = _eth_rate(rates, "sol")
    eur_per_eth = _eth_rate(rates, "eur")
    if amount is None or sol_per_eth is None or eur_per_eth is None:
        return None
    sol_amount = amount / LAMPORTS_PER_SOL
    return sol_amount / sol_per_eth * eur_per_eth


def amount_to_eur(amounts: Mapping[str, Any] | None, rates: Mapping[str, Any] | None = None) -> float | None:
    """Convert a Sorare ``amounts`` object to EUR, returning None if not convertible.

    Never guesses: a currency with no populated field or no usable exchange rate
    returns None. ``eurCents`` is preferred whenever present.
    """
    if not isinstance(amounts, Mapping):
        return None

    eur_cents = _as_positive_float(amounts.get("eurCents"))
    if eur_cents is not None:
        return eur_cents / 100.0

    for field, converter in (
        ("usdCents", _eur_from_usd_cents),
        ("gbpCents", _eur_from_gbp_cents),
        ("wei", _eur_from_wei),
        ("lamport", _eur_from_lamport),
    ):
        if amounts.get(field) is None:
            continue
        converted = converter(amounts.get(field), rates)
        if converted is not None:
            return converted
    return None


def reference_currency(amounts: Mapping[str, Any] | None) -> SupportedCurrency | None:
    """Return the currency indicated by a Sorare amounts object, if determinable."""
    if not isinstance(amounts, Mapping):
        return None
    raw_ref = amounts.get("referenceCurrency")
    if isinstance(raw_ref, str) and raw_ref.strip():
        try:
            return SupportedCurrency(raw_ref.strip().upper())
        except ValueError:
            pass
    for field, currency in (
        ("eurCents", SupportedCurrency.EUR),
        ("usdCents", SupportedCurrency.USD),
        ("gbpCents", SupportedCurrency.GBP),
        ("wei", SupportedCurrency.WEI),
        ("lamport", SupportedCurrency.LAMPORT),
    ):
        if amounts.get(field) is not None:
            return currency
    return None


def _lowercase_keys(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k).lower(): _lowercase_keys(v) for k, v in value.items()}
    return value


def normalize_rates(raw: Any) -> dict[str, Any]:
    """Normalize raw exchangeRate.rates (dict or JSON string) to a lower-keyed dict."""
    if raw is None:
        return {}
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return {}
        return _lowercase_keys(parsed) if isinstance(parsed, Mapping) else {}
    if isinstance(raw, Mapping):
        return _lowercase_keys(raw)
    return {}


def extract_exchange_rates(config_data: Mapping[str, Any] | None) -> dict[str, Any]:
    """Extract normalized rates from a ConfigQuery response payload."""
    if not isinstance(config_data, Mapping):
        return {}
    node: Any = config_data
    if isinstance(node.get("config"), Mapping):
        node = node["config"]
    if isinstance(node.get("exchangeRate"), Mapping):
        node = node["exchangeRate"]
    if isinstance(node, Mapping) and "rates" in node:
        return normalize_rates(node.get("rates"))
    return {}


# Backwards-friendly aliases for callers/tests
amounts_to_eur = amount_to_eur
sorare_amount_to_eur = amount_to_eur
to_eur = amount_to_eur
convert_to_eur = amount_to_eur
eur_from_amounts = amount_to_eur
