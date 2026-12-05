"""Reviewable expert drafts; creation never publishes or changes member access."""

from __future__ import annotations

import base64
from pathlib import Path

from octop.infra.enterprise_resources.catalog import ResourceAdminState, ResourceCatalog
from octop.infra.enterprise_resources.models import ResourceDefinition, ResourceFile
from octop.infra.users.identity import User

STARTERS: tuple[tuple[str, str, str, list[str]], ...] = (
    (
        "standard-operations",
        "标准运营专家",
        "查询标准、规则、模板和运营素材。",
        ["standard-operations"],
    ),
    (
        "training-platform",
        "培训管理专家",
        "查询培训课程、计划、学习进度与考核。",
        ["training-platform"],
    ),
    ("meeting-organizer", "会议整理专家", "整理已授权部门会议，保留原文、决议、行动项和来源。", []),
)


def expert_prompt(resource_id: str) -> str:
    if resource_id not in {row[0] for row in STARTERS}:
        raise ValueError("unknown starter expert")
    return (Path(__file__).with_name("expert_templates") / f"{resource_id}.md").read_text("utf-8")


def create_starter_drafts(catalog: ResourceCatalog, user: User) -> ResourceAdminState:
    state = catalog.admin(user)
    known = {entry.resource_id for entry in [*state.draft, *state.published.entries]}
    for resource_id, name, description, refs in STARTERS:
        if resource_id in known:
            continue
        resource = ResourceDefinition(
            resource_id=resource_id,
            kind="expert",
            display_name=name,
            description=description,
            enabled=False,
            mcp_refs=refs,
            files=[
                ResourceFile(
                    path="SOUL.md",
                    content_base64=base64.b64encode(
                        expert_prompt(resource_id).encode("utf-8")
                    ).decode(),
                )
            ],
        )
        state = catalog.save_entry(user, resource, state.etag)
    return state
