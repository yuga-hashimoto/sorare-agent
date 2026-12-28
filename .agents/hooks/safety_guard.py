#!/usr/bin/env python3
"""Antigravity PreToolUse safety hook (protojson camelCase contract).

Blocks:
- Reading or printing `.env` or private key files (`*.pem`, `*.key`, `*keypair*.json`, `secrets/`)
- Launching `SORARE_MODE=auto` / `MODE=auto` or live trade send commands without authorization
Forces interactive user confirmation (`force_ask`) on:
- Any `sorare-exec` MCP tool call or approval execution CLI command

Note: Per Antigravity hook specification, workspace PreToolUse hooks fail open on non-zero exit
or invalid JSON. Always exit 0 with strict protojson keys (`decision`, `reason`).
This hook is defense-in-depth; deterministic Python HardGuardrails remain the primary enforcement layer.
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any

_SENSITIVE_PATH_RE = re.compile(
    r"(^|[\\/])(\.env($|\.(?!example$))|secrets([\\/]|$)|[^\\/]*keypair[^\\/]*\.json$|[^\\/]*\.(pem|key)$)",
    re.IGNORECASE,
)

_SENSITIVE_CMD_RE = re.compile(
    r"(\b(cat|less|more|head|tail|sed|awk|grep|rg|printenv|env)\b[^\n]*(\.env\b|SORARE_ETH_PRIVATE_KEY|SORARE_EXEC_JWT_TOKEN|SORARE_API_KEY|\.pem\b|\.key\b))|"
    r"(echo\s+[^\n]*\$(SORARE_ETH_PRIVATE_KEY|SORARE_EXEC_JWT_TOKEN|SORARE_API_KEY|SORARE_OAUTH_CLIENT_SECRET))",
    re.IGNORECASE,
)

_AUTO_MODE_CMD_RE = re.compile(
    r"\b(SORARE_MODE|MODE)\s*=\s*auto\b|--mode\s+auto\b|SORARE_CONFIRM_AUTO_TRADING=",
    re.IGNORECASE,
)

_HUMAN_ONLY_CMD_RE = re.compile(
    r"(\bsorare-agent\s+(approve|resume)\b)|"
    r"(\bsorare[-_]agent\.cli\s+(approve|resume)\b)|"
    r"(--approved\b)",
    re.IGNORECASE,
)

_EXEC_CONFIRM_CMD_RE = re.compile(
    r"\bsorare-agent\s+(execute-live|lineup-check[^\n]*--submit-live|submit-lineup[^\n]*--live|reconcile)\b",
    re.IGNORECASE,
)


def evaluate_hook_payload(payload: dict[str, Any]) -> dict[str, str]:
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args") or {}

    # 1. File inspection/write tools targeting secret files
    for path_key in ("AbsolutePath", "TargetFile", "path", "file_path"):
        val = args.get(path_key)
        if isinstance(val, str) and _SENSITIVE_PATH_RE.search(val):
            return {
                "decision": "deny",
                "reason": f"Blocked by sorare-safety-guard: direct access to secret file '{val}' is forbidden.",
            }

    # 2. Shell command inspection
    if tool_name == "run_command":
        cmd = str(args.get("CommandLine") or "")
        if _SENSITIVE_CMD_RE.search(cmd):
            return {
                "decision": "deny",
                "reason": "Blocked by sorare-safety-guard: reading or printing secrets/.env via shell is forbidden.",
            }
        if _AUTO_MODE_CMD_RE.search(cmd):
            return {
                "decision": "deny",
                "reason": "Blocked by sorare-safety-guard: unattended MODE=auto launch is blocked by workspace hook.",
            }
        if _HUMAN_ONLY_CMD_RE.search(cmd):
            return {
                "decision": "deny",
                "reason": (
                    "Blocked by sorare-safety-guard: approve/resume/--approved are human-only interactive CLI actions "
                    "and may not be run by an agent."
                ),
            }
        if _EXEC_CONFIRM_CMD_RE.search(cmd):
            return {
                "decision": "force_ask",
                "reason": "Requires explicit human confirmation before executing live approval or lineup submission.",
            }

    # 3. Any sorare-exec MCP write tool invocation requires explicit confirmation every time
    lower_name = tool_name.lower()
    if "sorare-exec" in lower_name or lower_name in ("submit_trade_intent", "approve_pending_intent"):
        return {
            "decision": "force_ask",
            "reason": f"sorare-exec write tool '{tool_name}' requires explicit per-call user confirmation.",
        }

    return {"decision": "allow"}


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except (json.JSONDecodeError, TypeError, ValueError):
        # Must emit valid protojson and exit 0
        sys.stdout.write(json.dumps({"decision": "allow"}))
        return 0

    result = evaluate_hook_payload(payload)
    sys.stdout.write(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
