"""Shared proactive discovery and card contracts."""

from __future__ import annotations

from typing import Literal, TypedDict

type Category = Literal["risk", "loop", "opportunity", "efficiency"]
type Priority = Literal["P0", "P1", "P2", "P3"]
type FindingStatus = Literal[
    "active", "expanded", "done", "muted_category", "muted_source", "dismissed"
]
type Scenario = Literal["R1", "R4", "R6", "R7", "C2", "C3", "C7", "E1", "E2", "E3"]
type DeliveryKind = Literal["morning", "intraday", "afternoon", "weekly", "c7"]
type CardAction = Literal[
    "proactive_expand",
    "proactive_done",
    "proactive_mute_category",
    "proactive_mute_source",
    "proactive_accept_source",
]

SCENARIO_CATEGORIES: dict[Scenario, Category] = {
    "R1": "risk",
    "R4": "risk",
    "R6": "risk",
    "R7": "risk",
    "C2": "loop",
    "C3": "loop",
    "C7": "loop",
    "E1": "efficiency",
    "E2": "efficiency",
    "E3": "efficiency",
}

UNKNOWN_EXTERNAL_MCP = "unknown_external_mcp"


class EvidenceMeta(TypedDict):
    watermark: str | None
    collected_at: str
    completeness: str
    watermark_status: str
    source_refs: list[str]
    memory_refs: list[str]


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
