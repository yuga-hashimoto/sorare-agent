"""Thin typed agents wrapping the deterministic trading engine."""

from sorare_agent.agents.evidence import EvidenceAgent
from sorare_agent.agents.execution import ExecutionAgent
from sorare_agent.agents.exit import ExitAgent
from sorare_agent.agents.orchestrator import run_cycle
from sorare_agent.agents.review import ReviewAgent
from sorare_agent.agents.risk import RiskAgent
from sorare_agent.agents.scout import ScoutAgent
from sorare_agent.agents.valuation import ValuationAgent

__all__ = [
    "EvidenceAgent",
    "ExecutionAgent",
    "ExitAgent",
    "ReviewAgent",
    "RiskAgent",
    "ScoutAgent",
    "ValuationAgent",
    "run_cycle",
]
