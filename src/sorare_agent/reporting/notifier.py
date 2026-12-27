"""Pluggable notification interfaces (local Markdown reports + Discord/Slack webhooks)."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

import httpx

from sorare_agent.models import utc_now
from sorare_agent.secrets import redact_secrets


class Notifier(Protocol):
    async def send(self, title: str, markdown_body: str) -> str: ...


class LocalMarkdownNotifier:
    """Writes timestamped Markdown reports locally under reports/."""

    def __init__(self, reports_dir: Path | str) -> None:
        self.reports_dir = Path(reports_dir)
        self.reports_dir.mkdir(parents=True, exist_ok=True)

    async def send(self, title: str, markdown_body: str) -> str:
        ts = utc_now().strftime("%Y%m%d_%H%M%S")
        safe_slug = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in title.lower())[:48]
        out_path = self.reports_dir / f"{ts}_{safe_slug}.md"
        out_path.write_text(redact_secrets(markdown_body), encoding="utf-8")
        return str(out_path)


class WebhookNotifier:
    """Optional extension point for Discord / Slack / generic JSON webhooks."""

    def __init__(self, webhook_url: str, webhook_type: str = "generic") -> None:
        self.webhook_url = webhook_url.strip()
        self.webhook_type = webhook_type.lower()

    async def send(self, title: str, markdown_body: str) -> str:
        if not self.webhook_url:
            return "skipped: no webhook url configured"
        safe_text = redact_secrets(f"**{title}**\n{markdown_body}")[:1900]
        if self.webhook_type == "discord":
            payload = {"content": safe_text}
        elif self.webhook_type == "slack":
            payload = {"text": safe_text}
        else:
            payload = {"title": title, "body": safe_text}

        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(self.webhook_url, json=payload)
            resp.raise_for_status()
        return f"webhook:{self.webhook_type}:ok"
