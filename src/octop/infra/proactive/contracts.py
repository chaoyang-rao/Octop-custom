"""Shared proactive discovery and card contracts."""

from __future__ import annotations

from typing import Literal, NotRequired, TypedDict

type Category = Literal["risk", "loop", "opportunity", "efficiency"]
type Priority = Literal["P0", "P1", "P2", "P3"]
type FindingStatus = Literal[
    "active", "expanded", "done", "muted_category", "muted_source", "dismissed"
]
type Scenario = Literal[
    "R1",
    "R2",
    "R3",
    "R4",
    "R5",
    "R6",
    "R7",
    "C1",
    "C2",
    "C3",
    "C4",
    "C5",
    "C6",
    "C7",
    "O1",
    "O2",
    "O3",
    "O4",
    "O5",
    "E1",
    "E2",
    "E3",
    "E4",
    "E5",
]
type DeliveryKind = Literal["morning", "intraday", "afternoon", "weekly", "c7"]
type CardAction = Literal[
    "proactive_expand",
    "proactive_done",
    "proactive_mute_category",
    "proactive_mute_source",
    "proactive_accept_source",
    "proactive_memory_keep",
    "proactive_memory_disable",
]

SCENARIO_CATEGORIES: dict[Scenario, Category] = {
    "R1": "risk",
    "R2": "risk",
    "R3": "risk",
    "R4": "risk",
    "R5": "risk",
    "R6": "risk",
    "R7": "risk",
    "C1": "loop",
    "C2": "loop",
    "C3": "loop",
    "C4": "loop",
    "C5": "loop",
    "C6": "loop",
    "C7": "loop",
    "O1": "opportunity",
    "O2": "opportunity",
    "O3": "opportunity",
    "O4": "opportunity",
    "O5": "opportunity",
    "E1": "efficiency",
    "E2": "efficiency",
    "E3": "efficiency",
    "E4": "efficiency",
    "E5": "efficiency",
}

WEEKLY_SCENARIOS: frozenset[Scenario] = frozenset({"O1", "O2", "O4", "O5", "E4"})

UNKNOWN_EXTERNAL_MCP = "unknown_external_mcp"


class EvidenceMeta(TypedDict):
    watermark: str | None
    collected_at: str
    completeness: str
    watermark_status: str
    source_refs: list[str]
    memory_refs: list[str]
    memory_ids: NotRequired[list[str]]
    confirmable_memory_ids: NotRequired[list[str]]
    send_until: NotRequired[int]


class ProactiveFinding(TypedDict):
    finding_id: str
    user_id: int
    hub_agent_id: str
    scenario_code: Scenario
    category: Category
    priority: Priority
    source_id: str
    source_name: str
    title: str
    summary: str
    draft_markdown: str
    evidence_meta: EvidenceMeta
    fingerprint: str
    status: FindingStatus
    helpful_at: int | None
    created_at: int
    updated_at: int


class CardActionResult(TypedDict):
    status: Literal["applied", "stale", "invalid"]
    action: CardAction | None
    finding: ProactiveFinding | None
    repeated: bool
    revision: int | None
    action_tokens: dict[str, str]
