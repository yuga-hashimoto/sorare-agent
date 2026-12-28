"""RSS 2.0 / Atom football news provider and conservative deterministic signal classifier."""

from __future__ import annotations

import hashlib
import logging
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable

import httpx

from sorare_agent.context.base import RawContextItem
from sorare_agent.models import CatalystType, NewsSignal

logger = logging.getLogger(__name__)

_RULES: list[tuple[re.Pattern[str], CatalystType, float, float, float, int]] = [
    # (pattern, catalyst_type, confidence, price_impact_pct, score_impact_pts, horizon_days)
    (
        re.compile(r"\b(ruled out|torn acl|hamstring injury|sidelined|injured|fracture|surgery|out for)\b", re.IGNORECASE),
        CatalystType.INJURY_OUT,
        0.65,
        -0.14,
        -20.0,
        14,
    ),
    (
        re.compile(r"\b(suspended|red card|ban|suspension)\b", re.IGNORECASE),
        CatalystType.SUSPENSION,
        0.70,
        -0.06,
        -20.0,
        7,
    ),
    (
        re.compile(r"\b(returns to training|back in training|injury return|fit to play|cleared to play|recovered)\b", re.IGNORECASE),
        CatalystType.INJURY_RETURN,
        0.60,
        0.09,
        8.0,
        10,
    ),
    (
        re.compile(r"\b(confirmed starter|expected to start|named in starting xi|starts tonight|returns to starting)\b", re.IGNORECASE),
        CatalystType.LINEUP_STARTER,
        0.60,
        0.07,
        6.0,
        5,
    ),
    (
        re.compile(r"\b(dropped to the bench|benched|rotated out|on the bench)\b", re.IGNORECASE),
        CatalystType.LINEUP_BENCHED,
        0.55,
        -0.06,
        -10.0,
        5,
    ),
    (
        re.compile(r"\b(completes transfer|official signing|signs for|loan move confirmed)\b", re.IGNORECASE),
        CatalystType.TRANSFER_CONFIRMED,
        0.60,
        0.08,
        4.0,
        21,
    ),
    (
        re.compile(r"\b(transfer talks|linked with|close to joining|transfer target)\b", re.IGNORECASE),
        CatalystType.TRANSFER_RUMOR,
        0.40,
        0.05,
        0.0,
        14,
    ),
]


def _slug_match_terms(player_slug: str) -> list[str]:
    """Derive case-insensitive search terms from a Sorare player slug (e.g. takefusa-kubo)."""
    tokens = [t for t in player_slug.lower().split("-") if len(t) >= 3 and not t.isdigit()]
    if not tokens:
        return [player_slug.lower()]
    full_name = " ".join(tokens)
    # Require full name or surname (last token if >= 4 chars) to reduce false positives
    terms = [full_name]
    if len(tokens[-1]) >= 4:
        terms.append(tokens[-1])
    return list(dict.fromkeys(terms))


def parse_feed_xml(xml_text: str) -> list[tuple[str, str, str, str]]:
    """Parse RSS 2.0 or Atom XML into (title, body, link, published_at) tuples."""
    root = ET.fromstring(xml_text)
    entries: list[tuple[str, str, str, str]] = []

    # RSS 2.0: <rss><channel><item>
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        desc = (item.findtext("description") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()
        if title or desc:
            entries.append((title, desc, link, pub))

    # Atom: <feed xmlns="http://www.w3.org/2005/Atom"><entry>
    if not entries:
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        for entry in root.findall(".//atom:entry", ns) + root.findall(".//entry"):
            title = (entry.findtext("atom:title", namespaces=ns) or entry.findtext("title") or "").strip()
            body = (
                entry.findtext("atom:summary", namespaces=ns)
                or entry.findtext("atom:content", namespaces=ns)
                or entry.findtext("summary")
                or ""
            ).strip()
            link_el = entry.find("atom:link", ns)
            if link_el is None:
                link_el = entry.find("link")
            link = (link_el.attrib.get("href", "") if link_el is not None else "").strip()
            pub = (entry.findtext("atom:updated", namespaces=ns) or entry.findtext("updated") or "").strip()
            if title or body:
                entries.append((title, body, link, pub))

    return entries


def classify_context_item(item: RawContextItem) -> NewsSignal | None:
    """Deterministically classify a news headline/body into a conservative NewsSignal.

    Intended as a zero-LLM baseline for scheduled cron runs; Antigravity LLM skills can
    enrich or supersede with higher-confidence analysis.
    """
    combined = f"{item.title} {item.body}"
    for pattern, catalyst, conf, price_pct, score_pts, horizon in _RULES:
        if pattern.search(combined):
            stable_id = hashlib.sha256(
                f"{item.player_slug}|{catalyst.value}|{item.source_url or item.title}".encode()
            ).hexdigest()[:24]
            summary = item.title[:480] if item.title else item.body[:480]
            return NewsSignal(
                signal_id=f"rss-{stable_id}",
                player_slug=item.player_slug,
                confidence=conf,
                catalyst_type=catalyst,
                horizon_days=horizon,
                price_impact_pct=price_pct,
                score_impact_pts=score_pts,
                summary=summary,
                source_url=item.source_url,
            )
    return None


class RSSContextProvider:
    """Fetches football RSS/Atom feeds and filters items relevant to tracked Sorare players."""

    def __init__(
        self,
        feed_urls: Iterable[str],
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_sec: float = 12.0,
    ) -> None:
        self.feed_urls = [u.strip() for u in feed_urls if u.strip()]
        self._transport = transport
        self.timeout_sec = timeout_sec

    async def fetch_context(self, player_slugs: list[str]) -> list[RawContextItem]:
        if not self.feed_urls or not player_slugs:
            return []

        slug_terms = {slug: _slug_match_terms(slug) for slug in player_slugs}
        matched: list[RawContextItem] = []

        async with httpx.AsyncClient(timeout=self.timeout_sec, transport=self._transport) as client:
            for url in self.feed_urls:
                try:
                    resp = await client.get(url, headers={"user-agent": "sorare-agent-rss/0.1.0"})
                    resp.raise_for_status()
                    entries = parse_feed_xml(resp.text)
                except (httpx.HTTPError, ET.ParseError, ValueError) as exc:
                    logger.warning("RSS/Atom fetch or parse failed for %s: %s", url, exc)
                    continue

                for title, body, link, pub in entries:
                    haystack = f"{title} {body}".lower()
                    for slug, terms in slug_terms.items():
                        if any(re.search(rf"\b{re.escape(term)}\b", haystack) for term in terms):
                            matched.append(
                                RawContextItem(
                                    player_slug=slug,
                                    title=title,
                                    body=body,
                                    source_url=link or url,
                                    published_at=pub,
                                )
                            )
        return matched
