"""Shared typed helpers for the evidence-driven agents."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel


def to_jsonable(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [to_jsonable(v) for v in value]
    return value


def record_decision(
    db: Any,
    *,
    cycle_id: str,
    agent: str,
    action: str,
    inputs: dict[str, Any],
    output: dict[str, Any],
    reason: str,
) -> dict[str, Any]:
    db.record_agent_decision(
        cycle_id=cycle_id,
        agent=agent,
        action=action,
        inputs=to_jsonable(inputs),
        output=to_jsonable(output),
        reason=reason,
    )
    return {
        "cycle_id": cycle_id,
        "agent": agent,
        "action": action,
        "inputs": to_jsonable(inputs),
        "output": to_jsonable(output),
        "reason": reason,
    }
