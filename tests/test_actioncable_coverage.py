"""Coverage tests for ActionCable watcher parsing, headers, reconnects, and backoff."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sorare_agent.api import actioncable
from sorare_agent.api.actioncable import ActionCableWatcher, compute_event_hash
from sorare_agent.config import AgentConfig
from sorare_agent.storage.db import Database


class _Secrets:
    def __init__(self, data: dict[str, str]) -> None:
        self._data = data

    def get(self, key: str) -> str | None:
        return self._data.get(key)


def _cfg(tmp_path: Path, **kwargs) -> AgentConfig:
    return AgentConfig(
        db_path=tmp_path / "ac.db",
        audit_log_path=tmp_path / "audit.jsonl",
        kill_switch_file=tmp_path / "STOP",
        **kwargs,
    )


def _event_frame(card_slug: str = "card-1") -> str:
    return json.dumps(
        {
            "type": "message",
            "message": {
                "result": {
                    "data": {
                        "anyCardWasUpdated": {
                            "eventType": "offer_event_opened",
                            "card": {"assetId": "a", "slug": card_slug, "rarityTyped": "limited"},
                        }
                    }
                }
            },
        }
    )


class _FakeWS:
    def __init__(self, actions: list[object]) -> None:
        self.actions = list(actions)
        self.sent: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def send(self, message: str) -> None:
        self.sent.append(message)

    async def recv(self) -> str:
        action = self.actions.pop(0)
        if isinstance(action, BaseException):
            raise action
        return str(action)


class _FakeConnect:
    def __init__(self, sockets: list[_FakeWS]) -> None:
        self.sockets = list(sockets)
        self.calls: list[tuple[tuple, dict]] = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.sockets.pop(0)


def test_compute_event_hash_and_headers(tmp_path: Path) -> None:
    h1 = compute_event_hash("chan", "etype", {"a": 1, "b": 2})
    h2 = compute_event_hash("chan", "etype", {"b": 2, "a": 1})
    assert h1 == h2
    assert h1 != compute_event_hash("chan", "other", {"a": 1})

    db = Database(tmp_path / "h.db")
    cfg = _cfg(tmp_path)
    watcher = ActionCableWatcher(
        cfg, db, secrets=_Secrets({"SORARE_API_KEY": "k", "SORARE_READ_JWT_TOKEN": "j", "SORARE_READ_JWT_AUD": "aud"})
    )
    headers = watcher._build_headers()
    assert headers["APIKEY"] == "k"
    assert headers["Authorization"] == "Bearer j"
    assert headers["JWT-AUD"] == "aud"

    plain = ActionCableWatcher(cfg, Database(tmp_path / "h2.db"), secrets=_Secrets({}))
    assert plain._build_headers() == {}


def test_process_raw_frame_filters_and_deduplicates(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    db = Database(cfg.db_path)
    watcher = ActionCableWatcher(cfg, db, secrets=_Secrets({}))

    for frame in (
        {"type": "welcome"},
        {"type": "ping", "message": 1},
        {"type": "confirm_subscription"},
        {"type": "reject_subscription"},
        {"type": "message", "message": "not-a-dict"},
        {"type": "message", "message": {"result": {}}},
        {"type": "message", "message": {"result": {"data": {}}}},
        {"type": "message", "message": {"result": {"data": {"k": "not-a-dict"}}}},
    ):
        assert watcher.process_raw_frame(json.dumps(frame), "chan") is None

    frame = {
        "type": "message",
        "message": {
            "result": {
                "data": {
                    "tokenOfferWasUpdated": {
                        "status": "opened",
                        "anyCards": [{"slug": "card-any"}],
                    }
                }
            }
        },
    }
    event = watcher.process_raw_frame(json.dumps(frame), "chan")
    assert event is not None
    assert event["event_type"] == "opened"
    assert event["card_slug"] == "card-any"
    assert watcher.process_raw_frame(json.dumps(frame), "chan") is None


@pytest.mark.asyncio
async def test_subscribe_loop_success_async_callback_and_stop(tmp_path: Path, monkeypatch) -> None:
    cfg = _cfg(tmp_path)
    db = Database(cfg.db_path)
    watcher = ActionCableWatcher(cfg, db, secrets=_Secrets({}))
    fake = _FakeConnect([_FakeWS([_event_frame()])])
    monkeypatch.setattr(actioncable.websockets, "connect", fake)

    seen: list[dict] = []

    async def on_event(event):
        seen.append(event)

    count = await watcher.subscribe_loop(
        "subscription Q { anyCardWasUpdated { eventType } }",
        "OnAnyCardUpdated",
        variables={"rarities": ["limited"]},
        on_event=on_event,
        max_events=1,
    )
    assert count == 1
    assert len(seen) == 1
    assert fake.calls and fake.calls[0][1]["additional_headers"] == {}

    watcher.stop()
    assert await watcher.subscribe_loop("sub", "Op", max_events=1) == 0


@pytest.mark.asyncio
async def test_subscribe_loop_kill_switch_stale_timeout_and_error_backoff(tmp_path: Path, monkeypatch) -> None:
    cfg = _cfg(tmp_path)
    db = Database(cfg.db_path)
    cfg.kill_switch_file.write_text("STOP", encoding="utf-8")
    assert await ActionCableWatcher(cfg, db, secrets=_Secrets({})).subscribe_loop("q", "Op") == 0
    cfg.kill_switch_file.unlink()

    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(actioncable.asyncio, "sleep", no_sleep)

    # First connection times out, reconnect yields an event
    cfg2 = _cfg(tmp_path / "timeout")
    db2 = Database(cfg2.db_path)
    watcher = ActionCableWatcher(cfg2, db2, secrets=_Secrets({}), stale_timeout_sec=0.01)
    fake = _FakeConnect([_FakeWS([TimeoutError()]), _FakeWS([_event_frame("card-2")])])
    monkeypatch.setattr(actioncable.websockets, "connect", fake)
    count = await watcher.subscribe_loop("q", "Op", max_events=1)
    assert count == 1
    assert len(fake.calls) == 2

    # Error path trips circuit breaker after threshold and exits
    cfg3 = _cfg(tmp_path / "error", max_consecutive_api_errors=1)
    db3 = Database(cfg3.db_path)
    watcher3 = ActionCableWatcher(cfg3, db3, secrets=_Secrets({}))
    error_fake = _FakeConnect([_FakeWS([OSError("socket down")])])
    monkeypatch.setattr(actioncable.websockets, "connect", error_fake)
    assert await watcher3.subscribe_loop("q", "Op", max_events=1) == 0
    assert int(db3.get_circuit_breaker()["tripped"]) == 1
