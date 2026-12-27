"""Secret isolation layer and automatic redaction for logs and MCP responses.

Secrets MUST NEVER be exposed to LLM contexts, prompts, audit logs, or Git.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from typing import Protocol

SECRET_ENV_KEYS = (
    "SORARE_API_KEY",
    "SORARE_READ_JWT_TOKEN",
    "SORARE_EXEC_JWT_TOKEN",
    "SORARE_OAUTH_CLIENT_SECRET",
    "SORARE_OAUTH_ACCESS_TOKEN",
    "SORARE_OAUTH_REFRESH_TOKEN",
    "SORARE_ETH_PRIVATE_KEY",
)

_HEX_PRIVKEY_RE = re.compile(r"\b(?:0x)?[0-9a-fA-F]{64}\b")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")


class SecretProvider(Protocol):
    def get(self, key: str) -> str | None: ...


class EnvSecretProvider:
    """Reads secrets lazily from process environment (.env excluded from Git)."""

    def get(self, key: str) -> str | None:
        val = os.getenv(key)
        return val.strip() if val and val.strip() else None


class MacOSKeychainSecretProvider:
    """Optional macOS Keychain backend with env fallback for local daemon security."""

    def __init__(self, service: str = "com.sorare.agent", fallback: SecretProvider | None = None) -> None:
        self.service = service
        self.fallback = fallback or EnvSecretProvider()

    def get(self, key: str) -> str | None:
        if sys.platform == "darwin":
            try:
                proc = subprocess.run(
                    ["security", "find-generic-password", "-s", self.service, "-a", key, "-w"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=5,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    return proc.stdout.strip()
            except OSError:
                pass
        return self.fallback.get(key)


def redact_secrets(text: str, extra_secrets: list[str] | None = None) -> str:
    """Mask private keys, JWTs, and known secret environment values."""
    redacted = _JWT_RE.sub("[REDACTED_JWT]", text)
    redacted = _HEX_PRIVKEY_RE.sub("[REDACTED_HEX_KEY]", redacted)

    values: list[str] = []
    for key in SECRET_ENV_KEYS:
        val = os.getenv(key)
        if val and len(val.strip()) >= 8:
            values.append(val.strip())
    if extra_secrets:
        values.extend(s for s in extra_secrets if s and len(s) >= 8)

    for secret in values:
        redacted = redacted.replace(secret, "[REDACTED_SECRET]")
    return redacted
