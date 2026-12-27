"""Abstract external context ingestion interface and structured LLM signal parser."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Protocol

from sorare_agent.models import CatalystType, NewsSignal


@dataclass(frozen=True)
class RawContextItem:
    player_slug: str
    title: str
    body: str
    source_url: str = ""
    published_at: str = ""


class ContextProvider(Protocol):
    """Pluggable provider for injury, transfer, lineup, and manager news."""

    async def fetch_context(self, player_slugs: list[str]) -> list[RawContextItem]: ...


class InMemoryContextProvider:
    """Deterministic stub provider useful for tests and local offline runs."""

    def __init__(self, items: list[RawContextItem] | None = None) -> None:
        self.items = items or []

    async def fetch_context(self, player_slugs: list[str]) -> list[RawContextItem]:
        wanted = set(player_slugs)
        return [item for item in self.items if not wanted or item.player_slug in wanted]


def parse_llm_signal_json(raw: str | dict[str, Any]) -> NewsSignal:
    """Validate and normalize structured JSON produced by an LLM into a NewsSignal."""
    data = json.loads(raw) if isinstance(raw, str) else dict(raw)
    if "catalyst_type" in data and isinstance(data["catalyst_type"], str):
        data["catalyst_type"] = CatalystType(data["catalyst_type"].strip().lower())
    return NewsSignal.model_validate(data)
