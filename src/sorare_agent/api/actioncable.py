"""ActionCable WebSocket subscriber (wss://ws.sorare.com/cable) with reconnect & dedup."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import websockets

from sorare_agent.config import AgentConfig
from sorare_agent.secrets import EnvSecretProvider, SecretProvider
from sorare_agent.storage.db import Database

logger = logging.getLogger(__name__)

EventCallback = Callable[[dict[str, Any]], Awaitable[None] | None]


def compute_event_hash(channel: str, event_type: str, payload: dict[str, Any]) -> str:
    canonical = json.dumps({"channel": channel, "event_type": event_type, "payload": payload}, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ActionCableWatcher:
    """Resilient ActionCable subscriber implementing actioncable-v1-json over WebSocket.

    Mitigates sorare/api#236 (silent stream stalls) via stale-timeout reconnects
    and deduplicates events in SQLite.
    """

    def __init__(
        self,
        config: AgentConfig,
        db: Database,
        secrets: SecretProvider | None = None,
        stale_timeout_sec: float = 120.0,
        max_backoff_sec: float = 60.0,
    ) -> None:
        self.config = config
        self.db = db
        self.secrets = secrets or EnvSecretProvider()
        self.stale_timeout_sec = stale_timeout_sec
        self.max_backoff_sec = max_backoff_sec
        self._stop_event = asyncio.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def _build_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        api_key = self.secrets.get("SORARE_API_KEY")
        if api_key:
            headers["APIKEY"] = api_key
        jwt = self.secrets.get("SORARE_READ_JWT_TOKEN")
        aud = self.secrets.get("SORARE_READ_JWT_AUD") or "sorare-agent-read"
        if jwt:
            headers["Authorization"] = f"Bearer {jwt}"
            headers["JWT-AUD"] = aud
        return headers

    def process_raw_frame(self, raw_frame: str, channel_name: str) -> dict[str, Any] | None:
        """Parse an ActionCable JSON frame, filter control frames, and deduplicate into SQLite."""
        frame = json.loads(raw_frame)
        msg_type = frame.get("type")
        if msg_type in ("welcome", "ping", "confirm_subscription", "reject_subscription"):
            return None

        message = frame.get("message")
        if not isinstance(message, dict):
            return None

        result = message.get("result") or {}
        data = result.get("data")
        if not isinstance(data, dict) or not data:
            return None

        # Extract primary subscription key & optional card_slug
        sub_key = next(iter(data.keys()))
        sub_payload = data[sub_key]
        if not isinstance(sub_payload, dict):
            return None

        event_type = str(sub_payload.get("eventType") or sub_payload.get("status") or sub_key)
        card_slug: str | None = None
        if isinstance(sub_payload.get("card"), dict):
            card_slug = sub_payload["card"].get("slug")
        elif isinstance(sub_payload.get("anyCards"), list) and sub_payload["anyCards"]:
            first_card = sub_payload["anyCards"][0]
            if isinstance(first_card, dict):
                card_slug = first_card.get("slug")

        event_hash = compute_event_hash(channel_name, event_type, sub_payload)
        is_new = self.db.record_actioncable_event(
            event_hash=event_hash,
            channel=channel_name,
            event_type=event_type,
            card_slug=card_slug,
            payload=sub_payload,
        )
        if not is_new:
            return None

        return {
            "event_hash": event_hash,
            "subscription": sub_key,
            "event_type": event_type,
            "card_slug": card_slug,
            "payload": sub_payload,
        }

    async def subscribe_loop(
        self,
        subscription_query: str,
        operation_name: str,
        variables: dict[str, Any] | None = None,
        on_event: EventCallback | None = None,
        max_events: int | None = None,
    ) -> int:
        """Connect, subscribe, auto-reconnect on disconnect/stall, and yield processed count."""
        identifier = json.dumps({"channel": "GraphqlChannel"})
        backoff = 1.0
        processed = 0

        while not self._stop_event.is_set():
            if self.config.is_kill_switch_active:
                break
            try:
                async with websockets.connect(
                    self.config.ws_url,
                    subprotocols=["actioncable-v1-json"],  # type: ignore[list-item]
                    additional_headers=self._build_headers(),
                    ping_interval=20,
                    ping_timeout=20,
                ) as ws:
                    backoff = 1.0
                    await ws.send(json.dumps({"command": "subscribe", "identifier": identifier}))
                    execute_data = json.dumps(
                        {
                            "query": subscription_query,
                            "variables": variables or {},
                            "operationName": operation_name,
                            "action": "execute",
                        }
                    )
                    await ws.send(json.dumps({"command": "message", "identifier": identifier, "data": execute_data}))

                    while not self._stop_event.is_set():
                        raw = await asyncio.wait_for(ws.recv(), timeout=self.stale_timeout_sec)
                        event = self.process_raw_frame(str(raw), operation_name)
                        if event is not None:
                            processed += 1
                            if on_event:
                                res = on_event(event)
                                if asyncio.iscoroutine(res):
                                    await res
                            if max_events is not None and processed >= max_events:
                                return processed
            except TimeoutError:
                # Stale stream watchdog (sorare/api#236): reconnect cleanly
                await asyncio.sleep(min(backoff, self.max_backoff_sec))
                backoff = min(backoff * 2.0, self.max_backoff_sec)
            except (websockets.exceptions.WebSocketException, OSError, ValueError, KeyError) as exc:
                logger.warning("ActionCable stream error: %s", exc)
                cb = self.db.record_api_error(f"ActionCable error: {exc}", self.config.max_consecutive_api_errors)
                if int(cb.get("tripped", 0)) == 1:
                    break
                await asyncio.sleep(min(backoff, self.max_backoff_sec))
                backoff = min(backoff * 2.0, self.max_backoff_sec)

        return processed
