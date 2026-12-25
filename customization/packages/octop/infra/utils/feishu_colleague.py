"""Shared config helpers for Feishu group colleague mode."""

from __future__ import annotations

import json
from typing import Any

FEISHU_COLLEAGUE_DEFAULT_GROUP_CONTEXT: dict[str, Any] = {
    "enabled": True,
    "visibility": "auto",
    "activation": "mention",
    "history": "recent",
}


def parse_channel_config_dict(raw: Any) -> dict[str, Any]:
    """Return a channel config mapping from a JSON string or dict, else {}."""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def feishu_group_colleague_enabled(channel: Any, *, require_enabled: bool = True) -> bool:
    """Return True when *channel* is a Feishu channel with group colleague mode enabled."""
    if channel is None or getattr(channel, "kind", None) != "feishu":
        return False
    if require_enabled and not getattr(channel, "enabled", 0):
        return False
    cfg = parse_channel_config_dict(getattr(channel, "config_json", None))
    return cfg.get("group_colleague_mode") is True
