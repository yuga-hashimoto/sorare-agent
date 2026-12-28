"""Unit tests for Antigravity PreToolUse safety hook (.agents/hooks/safety_guard.py)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

HOOK_SCRIPT = Path(__file__).resolve().parents[1] / ".agents" / "hooks" / "safety_guard.py"


def _run_hook(payload: dict) -> dict:
    proc = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    return json.loads(proc.stdout)


def test_hook_denies_viewing_dotenv_and_private_keys() -> None:
    res_env = _run_hook({"toolCall": {"name": "view_file", "args": {"AbsolutePath": "/home/antigravity/.env"}}})
    assert res_env["decision"] == "deny"

    res_key = _run_hook({"toolCall": {"name": "view_file", "args": {"AbsolutePath": "/tmp/solana_keypair.json"}}})
    assert res_key["decision"] == "deny"

    # .env.example MUST remain allowed
    res_example = _run_hook({"toolCall": {"name": "view_file", "args": {"AbsolutePath": "/home/antigravity/.env.example"}}})
    assert res_example["decision"] == "allow"


def test_hook_denies_shell_secret_read_and_auto_mode() -> None:
    res_cat = _run_hook({"toolCall": {"name": "run_command", "args": {"CommandLine": "cat .env"}}})
    assert res_cat["decision"] == "deny"

    res_auto = _run_hook({"toolCall": {"name": "run_command", "args": {"CommandLine": "SORARE_MODE=auto sorare-agent scan"}}})
    assert res_auto["decision"] == "deny"

    res_safe = _run_hook({"toolCall": {"name": "run_command", "args": {"CommandLine": ".venv/bin/pytest -v"}}})
    assert res_safe["decision"] == "allow"


def test_hook_forces_ask_on_sorare_exec_mcp_calls() -> None:
    res = _run_hook({"toolCall": {"name": "sorare-exec__submit_trade_intent", "args": {"price_eur": 12.0}}})
    assert res["decision"] == "force_ask"

    res_cli_approve = _run_hook(
        {"toolCall": {"name": "run_command", "args": {"CommandLine": ".venv/bin/sorare-agent approve id-1"}}}
    )
    assert res_cli_approve["decision"] == "deny"

    res_cli_lu = _run_hook(
        {"toolCall": {"name": "run_command", "args": {"CommandLine": ".venv/bin/sorare-agent lineup-check --submit-live"}}}
    )
    assert res_cli_lu["decision"] == "force_ask"


def test_hook_denies_agent_run_approve_resume_and_approved_flag() -> None:
    for cmd in (
        "sorare-agent approve intent-1",
        ".venv/bin/sorare-agent approve intent-1",
        "sorare-agent resume",
        "sorare-agent lineup-check --approved",
        "sorare-agent lineup-check --submit-live --approved",
        "python -m sorare_agent.cli approve intent-1",
    ):
        res = _run_hook({"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
        assert res["decision"] == "deny", (cmd, res)
