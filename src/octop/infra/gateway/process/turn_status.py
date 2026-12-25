"""Derive dashboard outcomes without retaining raw tool inputs or model errors."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from octop.i18n.domains.stream import RATE_LIMIT, RECURSION_LIMIT, classify_stream_error_message


def tool_failed(item: dict[str, Any], name: str) -> bool:
    if item.get("status") == "error" or item.get("error_code"):
        return True
    content = item.get("content")
    if not isinstance(content, str):
        return False
    if name == "execute" and "[Command failed with exit code " in content[-90:]:
        return True
    if len(content) > 16384 or not content.lstrip().startswith("{"):
        return False
    try:
        data = json.loads(content)
    except (ValueError, RecursionError):
        return False
    return (
        isinstance(data, dict)
        and data.get("status") in ("error", "failed")
        and bool(data.get("error"))
    )


def classify_failure(message: str) -> str:
    kind = classify_stream_error_message(message)
    if kind == RATE_LIMIT or "rate_limit" in message.lower():
        return "limited"
    if kind == RECURSION_LIMIT or any(
        k in message.lower() for k in ("iteration_limit", "max_iterations", "recursion_limit")
    ):
        return "limit"
    return "failed"


class TurnStatus:
    def __init__(self) -> None:
        self.state = "running"
        self.calls: dict[str, tuple[str, str]] = {}
        self.failures: set[str] = set()
        self.signatures: set[bytes] = set()
        self.duplicates = 0
        self.results: set[str] = set()
        self.indices: dict[str, str] = {}

    def observe(self, chunk: dict[str, Any]) -> None:
        kind = chunk.get("type")
        if kind == "hitl_required":
            self.state = "approval"
        elif kind == "error":
            self.state = classify_failure(
                str(chunk.get("code") or "") + " " + str(chunk.get("message") or "")
            )
        elif kind == "tool_call_chunk":
            index = str(chunk.get("index", 0))
            key = str(chunk.get("id") or self.indices.get(index) or "index:" + index)
            self.indices[index] = key
            name, args = self.calls.get(key, ("", ""))
            self.calls[key] = (
                str(chunk.get("name") or name),
                (args + str(chunk.get("args") or ""))[:8192],
            )
        elif kind == "tool_result":
            for item in chunk.get("messages") or []:
                if not isinstance(item, dict):
                    continue
                key = str(item.get("tool_call_id") or item.get("toolCallId") or "")
                if key and key in self.results:
                    continue
                if key:
                    self.results.add(key)
                name, args = self.calls.get(key, ("", ""))
                if name and args:
                    digest = hashlib.sha256(
                        (name + "\0" + args).encode("utf-8", "replace")
                    ).digest()
                    if digest in self.signatures:
                        self.duplicates += 1
                    self.signatures.add(digest)
                if tool_failed(item, name):
                    self.failures.add(key)
        elif kind == "done" and self.state == "running":
            if chunk.get("cancelled"):
                self.state = "stopped"
            elif chunk.get("finish_reason") in {"length", "max_iterations", "iteration_limit"}:
                self.state = "limit"

    def outcome(self, completed: bool) -> str:
        if self.state != "running":
            return self.state
        if not completed:
            return "stopped"
        return "partial" if self.failures else "done"
