"""Deterministic cryptographic signer for Sorare Solana (SLIP-0010 Ed25519) & Base (EVM) requests.

Implements the exact signing specifications verified in Phase 0 against:
- schema/schema.graphql (`AuthorizationApprovalInput`, `SolanaTokenTransferAuthorizationRequest`,
  `SolanaBankTransferAuthorizationRequest`, `EthereumBankTransferAuthorizationRequest`)
- github.com/sorare/api examples (`solanaKeyPair.js`, `solanaTokenTransfer.js`,
  `solanaBankTransfer.js`, `baseBankTransfer.js`)

Private keys are NEVER logged, returned to LLMs, or stored in SQLite.
"""

from __future__ import annotations

import hashlib
import hmac
import struct
from dataclasses import dataclass
from typing import Any

import base58
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from eth_abi import encode as abi_encode
from eth_account import Account
from eth_account.messages import encode_defunct
from eth_utils import keccak

SOLANA_DERIVATION_INDICES = (44, 501, 0, 0)  # m/44'/501'/0'/0'
HARDENED_OFFSET = 0x80000000


class UnsupportedAuthorizationError(RuntimeError):
    """Raised when Sorare returns an AuthorizationRequest type not explicitly supported."""


@dataclass(frozen=True)
class DerivedSolanaKeyPair:
    private_key_bytes: bytes  # 32-byte Ed25519 seed
    public_key_bytes: bytes  # 32-byte Ed25519 public key
    address: str  # Base58 Solana public key


def _slip10_ed25519_derive(seed: bytes, indices: tuple[int, ...]) -> bytes:
    """SLIP-0010 hardened Ed25519 HD key derivation."""
    digest = hmac.new(b"ed25519 seed", seed, hashlib.sha512).digest()
    key, chain_code = digest[:32], digest[32:]
    for idx in indices:
        data = b"\x00" + key + struct.pack(">I", idx | HARDENED_OFFSET)
        digest = hmac.new(chain_code, data, hashlib.sha512).digest()
        key, chain_code = digest[:32], digest[32:]
    return key


def derive_solana_keypair_from_eth_key(eth_private_key_hex: str) -> DerivedSolanaKeyPair:
    """Derive Sorare Solana Ed25519 key pair from exported Sorare Ethereum private key."""
    clean_hex = eth_private_key_hex.strip().removeprefix("0x")
    seed = bytes.fromhex(clean_hex)
    derived_priv = _slip10_ed25519_derive(seed, SOLANA_DERIVATION_INDICES)
    priv_obj = Ed25519PrivateKey.from_private_bytes(derived_priv)
    pub_bytes = priv_obj.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return DerivedSolanaKeyPair(
        private_key_bytes=derived_priv,
        public_key_bytes=pub_bytes,
        address=base58.b58encode(pub_bytes).decode("ascii"),
    )


def _ed25519_sign_sha256_base58(private_key_bytes: bytes, message: str) -> str:
    """Sign SHA-256(UTF-8(message)) with Ed25519 and return Base58 signature."""
    msg_hash = hashlib.sha256(message.encode("utf-8")).digest()
    priv_obj = Ed25519PrivateKey.from_private_bytes(private_key_bytes)
    sig_bytes = priv_obj.sign(msg_hash)
    return base58.b58encode(sig_bytes).decode("ascii")


def sign_solana_token_transfer(
    eth_private_key_hex: str,
    fingerprint: str,
    request: dict[str, Any],
) -> dict[str, Any]:
    """Sign SolanaTokenTransferAuthorizationRequest (cNFT card transfer on Solana)."""
    kp = derive_solana_keypair_from_eth_key(eth_private_key_hex)
    expected_sender = request.get("senderAddress")
    if expected_sender and kp.address != expected_sender:
        raise ValueError(f"Derived Solana address {kp.address} does not match request senderAddress {expected_sender}")

    message = ":".join(
        [
            "TRANSFER",
            str(request["transferProxyProgramAddress"]),
            str(request["merkleTreeAddress"]),
            str(request["leafIndex"]),
            str(request["nonce"]),
            str(request["expirationTimestamp"]),
            str(request["receiverAddress"]),
            "0x",
            str(request["originator"]),
        ]
    )
    signature = _ed25519_sign_sha256_base58(kp.private_key_bytes, message)
    return {
        "fingerprint": fingerprint,
        "solanaTokenTransferApproval": {
            "signature": signature,
            "nonce": str(request["nonce"]),
            "expirationTimestamp": int(request["expirationTimestamp"]),
        },
    }


def sign_solana_bank_transfer(
    eth_private_key_hex: str,
    fingerprint: str,
    request: dict[str, Any],
) -> dict[str, Any]:
    """Sign SolanaBankTransferAuthorizationRequest (SOL payment via Sorare Bank on Solana)."""
    kp = derive_solana_keypair_from_eth_key(eth_private_key_hex)
    expected_sender = request.get("senderAddress")
    if expected_sender and kp.address != expected_sender:
        raise ValueError(f"Derived Solana address {kp.address} does not match request senderAddress {expected_sender}")

    # Live schema uses `bankProgramAddress`; older example used `programAddress`
    program_addr = request.get("bankProgramAddress") or request["programAddress"]
    message = ":".join(
        [
            "TRANSFER_SOL",
            str(program_addr),
            str(request["authority"]),
            str(request["senderAddress"]),
            str(request["receiverAddress"]),
            str(request["amount"]),
            str(request["feeAmount"]),
            str(request["nonce"]),
            str(request["expirationTimestamp"]),
            "0x",
            str(request["originator"]),
        ]
    )
    signature = _ed25519_sign_sha256_base58(kp.private_key_bytes, message)
    return {
        "fingerprint": fingerprint,
        "solanaBankTransferApproval": {
            "signature": signature,
            "nonce": str(request["nonce"]),
            "expirationTimestamp": int(request["expirationTimestamp"]),
        },
    }


def sign_ethereum_bank_transfer(
    eth_private_key_hex: str,
    fingerprint: str,
    request: dict[str, Any],
) -> dict[str, Any]:
    """Sign EthereumBankTransferAuthorizationRequest (ETH payment on Base chain)."""
    salt_hex = str(request["salt"]).removeprefix("0x")
    encoded = abi_encode(
        [
            "address",
            "address",
            "uint256",
            "uint256",
            "uint64",
            "bytes32",
            "address",
            "bytes",
            "address",
        ],
        [
            str(request["senderAddress"]),
            str(request["receiverAddress"]),
            int(request["amount"]),
            int(request["feeAmount"]),
            int(request["deadline"]),
            bytes.fromhex(salt_hex),
            str(request["proxyAddress"]),
            b"",
            str(request["contractAddress"]),
        ],
    )
    digest = keccak(encoded)
    signable = encode_defunct(primitive=digest)
    signed = Account.sign_message(signable, private_key=eth_private_key_hex)
    sig_hex = "0x" + signed.signature.hex().removeprefix("0x")
    return {
        "fingerprint": fingerprint,
        "ethereumBankTransferApproval": {
            "signature": sig_hex,
            "deadline": str(request["deadline"]),
            "salt": str(request["salt"]),
        },
    }


def build_authorization_approvals(
    eth_private_key_hex: str,
    authorizations: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Branch strictly on AuthorizationRequest.request.__typename and build approvals."""
    approvals: list[dict[str, Any]] = []
    for auth in authorizations:
        fingerprint = str(auth["fingerprint"])
        req = auth.get("request") or {}
        typename = req.get("__typename", "")

        if typename == "SolanaTokenTransferAuthorizationRequest":
            approvals.append(sign_solana_token_transfer(eth_private_key_hex, fingerprint, req))
        elif typename == "SolanaBankTransferAuthorizationRequest":
            approvals.append(sign_solana_bank_transfer(eth_private_key_hex, fingerprint, req))
        elif typename == "EthereumBankTransferAuthorizationRequest":
            approvals.append(sign_ethereum_bank_transfer(eth_private_key_hex, fingerprint, req))
        else:
            raise UnsupportedAuthorizationError(
                f"Authorization request type '{typename}' is not enabled for automatic signing; aborting safely."
            )
    return approvals
