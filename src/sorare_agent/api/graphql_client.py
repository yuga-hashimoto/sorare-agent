"""Resilient Sorare GraphQL client with rate limiting, depth/payload guards, and backoff."""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from collections.abc import Callable
from typing import Any

import httpx

from sorare_agent.config import AgentConfig
from sorare_agent.secrets import EnvSecretProvider, SecretProvider
from sorare_agent.storage.db import Database


class SorareAPIError(RuntimeError):
    """Raised when Sorare GraphQL API returns HTTP or GraphQL errors."""

    def __init__(self, message: str, status_code: int | None = None, errors: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.errors = errors or []


class TokenBucketRateLimiter:
    """Async token-bucket limiter to stay conservatively below Sorare RPM quotas."""

    def __init__(self, requests_per_minute: int) -> None:
        self.capacity = max(1, requests_per_minute)
        self.rate_per_sec = self.capacity / 60.0
        self.tokens = float(self.capacity)
        self.last_refill = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            elapsed = now - self.last_refill
            self.tokens = min(float(self.capacity), self.tokens + elapsed * self.rate_per_sec)
            self.last_refill = now
            if self.tokens < 1.0:
                wait_sec = (1.0 - self.tokens) / self.rate_per_sec
                await asyncio.sleep(wait_sec)
                self.tokens = 0.0
                self.last_refill = time.monotonic()
            else:
                self.tokens -= 1.0


def estimate_query_depth(query: str) -> int:
    """Conservative brace-nesting depth estimator for GraphQL queries."""
    depth = 0
    max_depth = 0
    in_string = False
    escape = False
    for ch in query:
        if escape:
            escape = False
            continue
        if ch == "\\" and in_string:
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "{":
            depth += 1
            max_depth = max(max_depth, depth)
        elif ch == "}":
            depth = max(0, depth - 1)
    return max_depth


def chunk_list(items: list[Any], chunk_size: int = 25) -> list[list[Any]]:
    """Split large slug/assetId lists to prevent 413 Request Entity Too Large and Complexity spikes."""
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    return [items[i : i + chunk_size] for i in range(0, len(items), chunk_size)]


class SorareGraphQLClient:
    """Async GraphQL client enforcing APIKEY header, depth/size checks, backoff, and CB tracking."""

    def __init__(
        self,
        config: AgentConfig,
        secrets: SecretProvider | None = None,
        db: Database | None = None,
        use_exec_credentials: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self.config = config
        self.secrets = secrets or EnvSecretProvider()
        self.db = db
        self.use_exec_credentials = use_exec_credentials
        self.limiter = TokenBucketRateLimiter(config.rate_limit_rpm)
        self._transport = transport
        self._sleep = sleep_fn

    @property
    def has_api_key(self) -> bool:
        return bool(self.secrets.get("SORARE_API_KEY"))

    def offer_page_size(self, requested: int) -> int:
        """Anonymous complexity limit (500) requires page size <= 8 for offers."""
        size = max(1, int(requested))
        return size if self.has_api_key else min(size, 8)

    def _build_headers(self) -> dict[str, str]:
        headers = {
            "content-type": "application/json",
            "accept": "application/json",
            "user-agent": "sorare-agent/0.1.0",
        }
        api_key = self.secrets.get("SORARE_API_KEY")
        if api_key:
            headers["APIKEY"] = api_key

        if self.use_exec_credentials:
            jwt = self.secrets.get("SORARE_EXEC_JWT_TOKEN")
            aud = self.secrets.get("SORARE_EXEC_JWT_AUD") or "sorare-agent-exec"
            if jwt:
                headers["Authorization"] = f"Bearer {jwt}"
                headers["JWT-AUD"] = aud
        else:
            jwt = self.secrets.get("SORARE_READ_JWT_TOKEN")
            aud = self.secrets.get("SORARE_READ_JWT_AUD") or "sorare-agent-read"
            oauth = self.secrets.get("SORARE_OAUTH_ACCESS_TOKEN")
            if jwt:
                headers["Authorization"] = f"Bearer {jwt}"
                headers["JWT-AUD"] = aud
            elif oauth:
                headers["Authorization"] = f"Bearer {oauth}"
        return headers

    def validate_request(self, query: str, variables: dict[str, Any] | None = None) -> bytes:
        depth = estimate_query_depth(query)
        if depth > self.config.max_query_depth:
            raise ValueError(f"GraphQL query depth {depth} exceeds configured max {self.config.max_query_depth}")

        payload_obj: dict[str, Any] = {"query": query}
        if variables:
            payload_obj["variables"] = variables
        raw = json.dumps(payload_obj, separators=(",", ":")).encode("utf-8")
        if len(raw) > self.config.max_payload_bytes:
            raise ValueError(
                f"GraphQL payload size {len(raw)} bytes exceeds max {self.config.max_payload_bytes} (413 guard)"
            )
        return raw

    async def execute(
        self,
        query: str,
        variables: dict[str, Any] | None = None,
        max_retries: int = 3,
        *,
        retry: bool | None = None,
    ) -> dict[str, Any]:
        effective_variables = dict(variables) if isinstance(variables, dict) else variables
        if (
            isinstance(effective_variables, dict)
            and "liveSingleSaleOffers" in query
            and not self.has_api_key
        ):
            first = effective_variables.get("first")
            if isinstance(first, int) and first > 8:
                effective_variables["first"] = 8
            last = effective_variables.get("last")
            if isinstance(last, int) and last > 8:
                effective_variables["last"] = 8
        raw_payload = self.validate_request(query, effective_variables)
        headers = self._build_headers()
        mutation = bool(re.search(r"(^|\s)mutation\s", query, re.IGNORECASE))
        allow_retry = (not mutation) if retry is None else retry

        async with httpx.AsyncClient(timeout=20.0, transport=self._transport) as client:
            last_error: Exception | None = None
            attempts = max_retries + 1 if allow_retry else 1
            for attempt in range(attempts):
                await self.limiter.acquire()
                try:
                    resp = await client.post(self.config.graphql_url, content=raw_payload, headers=headers)
                except httpx.HTTPError as exc:
                    last_error = exc
                    if self.db:
                        self.db.record_api_error(f"HTTP transport error: {exc}", self.config.max_consecutive_api_errors)
                    if allow_retry and attempt < attempts - 1:
                        await self._sleep((2**attempt) + random.uniform(0.05, 0.35))
                        continue
                    raise SorareAPIError(f"Network error after retries: {exc}") from exc

                if resp.status_code in (401, 403):
                    if self.db:
                        self.db.trip_circuit_breaker(f"Auth error HTTP {resp.status_code}")
                    raise SorareAPIError(f"Authentication rejected (HTTP {resp.status_code})", status_code=resp.status_code)

                if resp.status_code == 413:
                    if self.db:
                        self.db.record_api_error("HTTP 413 Payload Too Large", self.config.max_consecutive_api_errors)
                    raise SorareAPIError("HTTP 413 Payload Too Large - split query or reduce fields", status_code=413)

                if resp.status_code == 429:
                    if allow_retry and attempt < attempts - 1:
                        retry_after = float(resp.headers.get("Retry-After", str(2 ** (attempt + 1))))
                        await self._sleep(min(retry_after, 60.0))
                        continue
                    if self.db:
                        self.db.record_api_error("HTTP 429 rate limited", self.config.max_consecutive_api_errors)
                    raise SorareAPIError("HTTP 429 Rate Limit Exceeded", status_code=429)

                if resp.status_code >= 500:
                    if self.db:
                        self.db.record_api_error(f"HTTP {resp.status_code}", self.config.max_consecutive_api_errors)
                    if allow_retry and attempt < attempts - 1:
                        await self._sleep((2**attempt) + random.uniform(0.1, 0.5))
                        continue
                    raise SorareAPIError(f"Server error HTTP {resp.status_code}", status_code=resp.status_code)

                if resp.status_code >= 400:
                    raise SorareAPIError(f"HTTP {resp.status_code} client error", status_code=resp.status_code)

                try:
                    body = resp.json()
                except (json.JSONDecodeError, ValueError) as exc:
                    raise SorareAPIError(
                        f"Invalid JSON response (HTTP {resp.status_code}): {exc}",
                        status_code=resp.status_code,
                    ) from exc
                if not isinstance(body, dict):
                    raise SorareAPIError(
                        f"Unexpected non-object JSON response (HTTP {resp.status_code})",
                        status_code=resp.status_code,
                    )
                errors = body.get("errors") or []
                if errors:
                    joined = "; ".join(str(e.get("message", e)) for e in errors)
                    if "must_accept_tcus" in joined.lower() and self.db:
                        self.db.trip_circuit_breaker("Sorare Terms & Conditions updated (must_accept_tcus) - human review required")
                    elif self.db:
                        self.db.record_api_error(f"GraphQL error: {joined}", self.config.max_consecutive_api_errors)
                    raise SorareAPIError(f"GraphQL errors: {joined}", status_code=resp.status_code, errors=errors)

                if self.db:
                    self.db.record_api_success()
                return body.get("data") or {}

            raise SorareAPIError(f"GraphQL request failed: {last_error}")
