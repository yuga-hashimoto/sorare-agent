"""Immutable JSONL + SQLite audit trail with automatic secret redaction."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sorare_agent.models import utc_now
from sorare_agent.secrets import redact_secrets
from sorare_agent.storage.db import Database


class AuditLogger:
    """Writes every strategy evaluation, guardrail check, approval, and execution to SQLite and JSONL."""

    def __init__(self, db: Database, log_path: Path | str) -> None:
        self.db = db
        self.log_path = Path(log_path)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def log(self, event_type: str, mode: str, actor: str, decision: str, payload: dict[str, Any]) -> None:
        record = {
            "ts": utc_now().isoformat(),
            "event_type": event_type,
            "mode": mode,
            "actor": actor,
            "decision": decision,
            "payload": payload,
        }
        line = redact_secrets(json.dumps(record, default=str, ensure_ascii=False))
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        self.db.append_audit_log(
            event_type=event_type,
            mode=mode,
            actor=actor,
            decision=decision,
            payload=payload,
        )
