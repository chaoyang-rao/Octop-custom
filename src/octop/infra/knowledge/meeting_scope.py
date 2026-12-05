"""Live department grants shared by ordinary KB reads and meeting intake."""

from __future__ import annotations

import json
from typing import Any

CONFIG_KEY = "knowledge.meetings.config.v1"


def meeting_base_scope(services: Any, kb_id: str, user_id: int) -> bool | None:
    """None means this base is not managed by meeting settings."""
    raw = services.settings_repo.get(CONFIG_KEY)
    config = json.loads(raw) if isinstance(raw, str) else {}
    if not config.get("kb_id") or config["kb_id"] != kb_id:
        return None
    row = services.user_repo.get(user_id)
    if row is None or row.disabled:
        return False
    if user_id == config.get("owner_user_id"):
        return True
    if config.get("enabled") is not True:
        return False
    if user_id in config.get("user_ids", []):
        return True
    repos = getattr(services, "repos", services)
    groups = repos.user_group_member_repo.group_ids_for_user(user_id)
    active = {g.user_group_id for g in repos.user_group_repo.list_all() if g.enabled}
    return bool(groups & active & set(config.get("group_ids", [])))


def scoped_meeting_bases(services: Any, bases: list[Any], user_id: int) -> list[Any]:
    """Apply the same live scope to selectors, tools, and HTTP reads."""
    raw = services.settings_repo.get(CONFIG_KEY)
    config = json.loads(raw) if isinstance(raw, str) else {}
    kb_id = config.get("kb_id")
    if not kb_id:
        return bases
    scope = meeting_base_scope(services, kb_id, user_id)
    result = [base for base in bases if base.id != kb_id or scope]
    if scope and not any(base.id == kb_id for base in result):
        base = services.knowledge_repo.get_base(kb_id)
        if base is not None:
            result.append(base)
    return result
