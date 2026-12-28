"""Tests for Sorare amount -> EUR conversion and reference-currency handling."""

from __future__ import annotations

import pytest

from sorare_agent.api.money import (
    amount_to_eur,
    extract_exchange_rates,
    reference_currency,
)

RATES = {
    "eth": {"eur": 1456.26, "gbp": 1218.59, "sol": 26.3377, "usd": 1555.38},
    "wei": {"eur": 1.45626e-15},
}


def test_eur_cents_used_directly() -> None:
    assert amount_to_eur({"eurCents": 1250}, RATES) == pytest.approx(12.50)


def test_usd_and_gbp_only_reference_field_convert_via_eth_rates() -> None:
    usd = amount_to_eur(
        {"eurCents": None, "usdCents": 155538, "gbpCents": None, "wei": None, "lamport": None, "referenceCurrency": "USD"},
        RATES,
    )
    assert usd == pytest.approx(1456.26)

    gbp = amount_to_eur(
        {"eurCents": None, "usdCents": None, "gbpCents": 121859, "wei": None, "lamport": None, "referenceCurrency": "GBP"},
        RATES,
    )
    assert gbp == pytest.approx(1456.26)


def test_wei_and_lamport_use_documented_units() -> None:
    assert amount_to_eur({"wei": 10**18}, RATES) == pytest.approx(1456.26)
    # 1 SOL = 1e9 lamport, rates.eth.sol is SOL per ETH
    expected_eur_per_sol = 1456.26 / 26.3377
    assert amount_to_eur({"lamport": 10**9}, RATES) == pytest.approx(expected_eur_per_sol)
    assert amount_to_eur({"lamport": 5 * 10**9}, RATES) == pytest.approx(5 * expected_eur_per_sol)


def test_returns_none_when_not_convertible_never_guesses() -> None:
    assert amount_to_eur(None, RATES) is None
    assert amount_to_eur({}, RATES) is None
    assert amount_to_eur({"eurCents": None, "usdCents": 1000}, None) is None
    assert amount_to_eur({"usdCents": 1000}, {"eth": {"eur": 1456.26}}) is None
    assert amount_to_eur({"lamport": 100}, {"eth": {"eur": 1456.26, "usd": 1555.38}}) is None
    assert amount_to_eur({"wei": "not-a-number"}, RATES) is None
    assert amount_to_eur({"eurCents": 0}, RATES) is None


def test_extract_exchange_rates_accepts_config_payload_and_json_string() -> None:
    cfg = {"config": {"exchangeRate": {"id": "er-1", "rates": RATES}}}
    assert extract_exchange_rates(cfg) == RATES
    import json

    cfg_str = {"config": {"exchangeRate": {"id": "er-1", "rates": json.dumps(RATES)}}}
    assert extract_exchange_rates(cfg_str) == RATES
    assert extract_exchange_rates({}) == {}


def test_reference_currency_detection() -> None:
    assert reference_currency({"eurCents": None, "usdCents": 100, "referenceCurrency": "USD"}).value == "USD"
    assert reference_currency({"wei": 10}) .value == "WEI"
    assert reference_currency({}) is None
