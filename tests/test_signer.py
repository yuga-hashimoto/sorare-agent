"""Cryptographic verification tests against official Sorare 2026 Solana & Base test vectors."""

from __future__ import annotations

import pytest

from sorare_agent.execution.signer import (
    UnsupportedAuthorizationError,
    build_authorization_approvals,
    derive_solana_keypair_from_eth_key,
    sign_ethereum_bank_transfer,
    sign_solana_bank_transfer,
    sign_solana_token_transfer,
)

# Official test vector key from github.com/sorare/api/examples/solanaKeyPair.js & baseBankTransfer.js
OFFICIAL_EXAMPLE_ETH_KEY = "0xa9405b77d085276e4b6e35cf494e83f0533d4751fc13e2fdceb6229330ef5146"
OFFICIAL_EXPECTED_SOLANA_ADDR = "8ixw6XQW2tuZhc1xgbhh6bq6YvL5K5nXLsN9LjrzMrxq"


def test_slip10_solana_key_derivation_matches_official_vector() -> None:
    kp = derive_solana_keypair_from_eth_key(OFFICIAL_EXAMPLE_ETH_KEY)
    assert kp.address == OFFICIAL_EXPECTED_SOLANA_ADDR


def test_solana_bank_transfer_signature_matches_official_vector() -> None:
    req = {
        "authority": "C2C7r9XqyTUTQEgeEtuyxsjdTRQ88Hn5sFRdTzmhmPTz",
        "amount": "25000000",
        "bankProgramAddress": "8JbCYE7Zobe45cbbHZYKF87bbJQ54oCowuAbB9QzSUxh",
        "expirationTimestamp": 1763476014,
        "feeAmount": "0",
        "nonce": "2",
        "originator": "Dv8A8XKBz5QARFKZ5Kewdk8myCDcne9wiD7ULTanHKU",
        "receiverAddress": "2kW2HNBKLtvexM8mTX4r5UqT1Hsn1k5XTvYxq9LfzD1g",
        "senderAddress": OFFICIAL_EXPECTED_SOLANA_ADDR,
    }
    approval = sign_solana_bank_transfer(OFFICIAL_EXAMPLE_ETH_KEY, "75c29086c8535042f74030ceef7be72d", req)
    assert (
        approval["solanaBankTransferApproval"]["signature"]
        == "4dEdXR9D5Pp6QEdQX5uHRYPouWUqZPmRUoSsTjgxXt2FuzN4X5NsvTNAEDoofjgWshg4jisDaxhFEpy5Q97EsLxA"
    )


def test_base_ethereum_bank_transfer_signature_matches_official_vector() -> None:
    req = {
        "contractAddress": "0xC887caC5924033340bdd4dd97812738824bCf989",
        "deadline": "1763474595",
        "amount": "1000000000000000",
        "feeAmount": "0",
        "proxyAddress": "0x0000000000000000000000000000000000000000",
        "receiverAddress": "0xABd4c585d69Fe6fC7380Ad0bE9a9D932Ba74F709",
        "salt": "0x1b6de9fc32e321756431d71322b1c4ed7e45ea1199b7e278dcbc8547bdc7235f",
        "senderAddress": "0xB1a1ed82d0C7DC3f3bA7e2b2613328c64e9d9dA3",
    }
    approval = sign_ethereum_bank_transfer(OFFICIAL_EXAMPLE_ETH_KEY, "982b3760a853eaa1eb3b356ff6431f24", req)
    assert (
        approval["ethereumBankTransferApproval"]["signature"]
        == "0xc503f3f479dfc8c2a76ca8cdf336b0a270cda0ae407fe5270a87b7cdacd2efb8046ccb6e31a7853e22a7541b67f2c49a6ae8cf006673ed17d6995aeb3e624fbf1c"
    )


def test_solana_token_transfer_validates_sender_address() -> None:
    req = {
        "assetId": "0x04002c8934c7fadd5a832a693b8a9d295a915fb1d0c2250d824ae18e7c5bba7a",
        "leafIndex": 5,
        "merkleTreeAddress": "CS7kYFjkSW9iPmCZpmNv5jwyE9FmLzR95ag2bpwtM8uF",
        "originator": "Dv8A8XKBz5QARFKZ5Kewdk8myCDcne9wiD7ULTanHKU",
        "receiverAddress": "cZq5d4nCqUJoysDh49TPRBSXgFx5dsP9Ho4PVJgYEDY",
        "senderAddress": OFFICIAL_EXPECTED_SOLANA_ADDR,
        "expirationTimestamp": 1763482762,
        "nonce": "3",
        "transferProxyProgramAddress": "Gz9o1yxV5kVfyC53fFu7StTVeetPZWa2sohzvxJiLxMP",
    }
    approval = sign_solana_token_transfer(OFFICIAL_EXAMPLE_ETH_KEY, "d4d0f9558d2f58cad7ebbed5a92edc49", req)
    assert approval["fingerprint"] == "d4d0f9558d2f58cad7ebbed5a92edc49"
    assert len(approval["solanaTokenTransferApproval"]["signature"]) > 60

    bad_req = dict(req, senderAddress="11111111111111111111111111111111")
    with pytest.raises(ValueError, match="does not match"):
        sign_solana_token_transfer(OFFICIAL_EXAMPLE_ETH_KEY, "fp", bad_req)


def test_unsupported_authorization_type_is_safely_rejected() -> None:
    with pytest.raises(UnsupportedAuthorizationError):
        build_authorization_approvals(
            OFFICIAL_EXAMPLE_ETH_KEY,
            [{"fingerprint": "fp-1", "request": {"__typename": "StarkexTransferAuthorizationRequest"}}],
        )
