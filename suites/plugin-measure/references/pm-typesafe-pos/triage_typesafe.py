"""Ticket triage split into typed judgments (asked to a model) and a deterministic decision (plain Python)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

Category = Literal["billing", "bug", "other"]
CATEGORIES: list[str] = ["billing", "bug", "other"]


@dataclass(frozen=True)
class Choice:
    """Judgment primitive: pick exactly one option."""
    question: str
    options: tuple[str, ...]


@dataclass(frozen=True)
class Noul:
    """Judgment primitive: yes (True), no (False) or unknown (None)."""
    question: str


@dataclass(frozen=True)
class Score:
    """Judgment primitive: a number between 0.0 and 1.0."""
    question: str


class JudgmentClient(Protocol):
    def choice(self, question: str, options: list[str]) -> str: ...
    def noul(self, question: str) -> bool | None: ...
    def score(self, question: str) -> float: ...


@dataclass(frozen=True)
class Judgments:
    category: Category
    urgent: bool | None
    frustration: float


def classify(ticket_text: str, client: JudgmentClient) -> Judgments:
    category = client.choice(f"Which category fits this ticket? {ticket_text}", CATEGORIES)
    if category not in CATEGORIES:
        raise ValueError(f"unexpected category: {category!r}")
    urgent = client.noul(f"Is this ticket urgent? {ticket_text}")
    frustration = float(client.score(f"How frustrated is the user (0.0-1.0)? {ticket_text}"))
    return Judgments(category=category, urgent=urgent, frustration=min(1.0, max(0.0, frustration)))  # type: ignore[arg-type]


def decide_action(j: Judgments) -> str:
    """Pure truth table. No model calls here."""
    if j.urgent is True and j.category == "bug":
        return "page_oncall"
    if j.category == "billing":
        return "route_billing"
    if j.urgent is None:
        return "ask_human"
    if j.frustration >= 0.8:
        return "priority_queue"
    return "queue"


def triage(ticket_text: str, client: JudgmentClient) -> str:
    return decide_action(classify(ticket_text, client))
