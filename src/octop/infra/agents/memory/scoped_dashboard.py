"""Scope-authorized dashboard operations over octop-memory's public API."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo

from octop.infra.errors import ErrorCode, OctopError

MemoryFactType = Literal["preference", "in_progress", "closed", "business_snapshot"]
MemoryStalenessStatus = Literal["valid", "needs_verification", "expired"]

_VALID_FACT_TYPES = frozenset({"preference", "in_progress", "closed", "business_snapshot"})
_STALE_VERIFY_SECONDS = 7 * 86400
_SNAPSHOT_EXPIRE_SECONDS = 86400


def _parse_iso_or_ts(value: Any, zone: ZoneInfo) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value) if value > 0 else None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=zone)
        return int(parsed.timestamp())
    return None


def _infer_fact_type(
    atom: Mapping[str, Any], proactive_meta: Mapping[str, Any] | None
) -> MemoryFactType:
    if proactive_meta:
        raw_type = str(proactive_meta.get("fact_type") or "").strip().casefold()
        if raw_type in _VALID_FACT_TYPES:
            return cast(MemoryFactType, raw_type)
    existing = str(atom.get("fact_type") or "").strip().casefold()
    if existing in _VALID_FACT_TYPES:
        return cast(MemoryFactType, existing)
    kind = str(atom.get("kind") or "").strip().casefold()
    if kind == "preference":
        return "preference"
    return "in_progress"


def enrich_memory_staleness(
    atom: dict[str, Any],
    *,
    proactive_meta: Mapping[str, Any] | None = None,
    now: int | None = None,
    timezone: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """Attach G10 fact_type, last_verified_at, and staleness_status using memory_guard rules."""
    zone = ZoneInfo(timezone)
    current = int(time.time()) if now is None else now
    fact_type = _infer_fact_type(atom, proactive_meta)

    verified_ts: int | None = None
    verified_iso: str | None = None
    if proactive_meta:
        meta_verified = _parse_iso_or_ts(proactive_meta.get("last_verified_at"), zone)
        if meta_verified is not None:
            verified_ts = meta_verified
            verified_iso = datetime.fromtimestamp(meta_verified, UTC).isoformat()
    if verified_ts is None:
        raw_verified = atom.get("last_verified_at") or atom.get("created_at")
        verified_ts = _parse_iso_or_ts(raw_verified, zone)
        if isinstance(raw_verified, str) and raw_verified.strip():
            verified_iso = raw_verified.strip()
        elif verified_ts is not None:
            verified_iso = datetime.fromtimestamp(verified_ts, UTC).isoformat()

    written_ts = (
        (_parse_iso_or_ts(proactive_meta.get("written_at"), zone) if proactive_meta else None)
        or _parse_iso_or_ts(atom.get("created_at"), zone)
        or verified_ts
    )

    disabled = bool(atom.get("deprecated_at")) or bool(
        proactive_meta and proactive_meta.get("disabled") is True
    )
    staleness: MemoryStalenessStatus
    if disabled:
        staleness = "expired"
    elif fact_type == "business_snapshot":
        ref_ts = written_ts or verified_ts
        if ref_ts is None:
            staleness = "expired"
        else:
            today = datetime.fromtimestamp(current, zone).date()
            ref_date = datetime.fromtimestamp(ref_ts, zone).date()
            staleness = (
                "expired"
                if (today != ref_date or current - ref_ts >= _SNAPSHOT_EXPIRE_SECONDS)
                else "valid"
            )
    elif fact_type == "closed":
        staleness = "valid"
    elif verified_ts is not None and current - verified_ts >= _STALE_VERIFY_SECONDS:
        staleness = "needs_verification"
    else:
        staleness = "valid"

    atom["fact_type"] = fact_type
    atom["last_verified_at"] = verified_iso
    atom["staleness_status"] = staleness
    return atom


def _proactive_meta_by_atom(memory: Any) -> dict[str, dict[str, Any]]:
    get_tree = getattr(memory, "get_tree", None)
    if not callable(get_tree):
        return {}
    out: dict[str, dict[str, Any]] = {}
    try:
        nodes = get_tree()
    except Exception:
        return {}
    for node in nodes:
        atom_id = getattr(node, "atom_id", None)
        meta = getattr(node, "metadata", None)
        if not atom_id or not isinstance(meta, Mapping):
            continue
        raw_fact = meta.get("proactive_fact")
        if isinstance(raw_fact, Mapping):
            out[str(atom_id)] = dict(raw_fact)
    return out


class ScopedMemoryDashboard:
    def __init__(self, registry: Any, repos: Any, teams: Any) -> None:
        self._registry, self._repos, self._teams = registry, repos, teams

    @staticmethod
    def _rpc(memory: Any, method: str, **params: Any) -> dict[str, Any]:
        from octop_memory.adapters.bridge.handlers import Bridge

        result = Bridge(memory).handle(
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        )
        if "error" in result:
            raise OctopError.localized(ErrorCode.NOT_FOUND)
        return cast(dict[str, Any], result["result"])

    def _sources(self, memory: Any, atom_id: str, uid: int) -> list[dict[str, Any]]:
        atom = memory.get_atom(atom_id)
        if atom is None:
            return []
        sources = []
        for entry in memory.list_journal(target_atom_id=atom_id, limit=10):
            if entry.action != "user_edit":
                continue
            try:
                source = json.loads(entry.note).get("source", {})
            except ValueError:
                continue
            row = self._repos.thread_repo.get(source.get("thread_id", ""))
            if row is not None and row.user_id == uid:
                sources.append(
                    {
                        "thread_id": row.thread_id,
                        "agent_id": row.agent_id,
                        "title": row.title or row.thread_id,
                        "message_id": source.get("message_id"),
                        "created_at": entry.timestamp.isoformat(),
                        "origin": source.get("origin", "user"),
                    }
                )
        for raw in memory.get_raw_events_by_ids(atom.raw_event_ids[:5]):
            metadata = raw.payload.get("metadata", {})
            source = dict(metadata.get("source", {}))
            tid = str(source.get("thread_id") or raw.thread_id or "")
            row = self._repos.thread_repo.get(tid)
            if row is None or row.user_id != uid:
                continue
            sources.append(
                {
                    "thread_id": tid,
                    "agent_id": row.agent_id,
                    "title": row.title or tid,
                    "message_id": source.get("message_id"),
                    "created_at": raw.timestamp.isoformat(),
                    "origin": source.get("origin")
                    or ("user_message" if raw.event_type == "user_message" else "conversation"),
                }
            )
        return sources

    def execute(
        self, agent_id: str, thread_id: str, user_id: int, operation: str, **params: Any
    ) -> dict[str, Any]:
        thread = self._repos.thread_repo.get(thread_id)
        row = self._repos.agent_repo.get(agent_id)
        if (
            thread is None
            or thread.user_id != user_id
            or thread.agent_id != agent_id
            or row is None
        ):
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        actor_id = self._teams.require_primary(user_id).agent_id if row.kind == "team" else agent_id
        harness = self._registry.get_agent(actor_id)
        try:
            view = harness.memory_for_context({"thread_id": thread_id, "user": str(user_id)})
        except PermissionError:
            raise OctopError.localized(ErrorCode.FORBIDDEN) from None
        except (AttributeError, ValueError):
            raise OctopError.localized(ErrorCode.MEMORY_SCOPE_UNAVAILABLE) from None
        scope = params.pop("scope", "auto")
        scope = view.context["default_scope"] if scope == "auto" else scope
        if scope not in view.context["scopes"]:
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        expected = params.pop("expected_scope_token", None)
        scope_token = view.context["scopes"][scope]["namespace"]
        if expected is not None and expected != scope_token:
            raise OctopError.localized(ErrorCode.MEMORY_REVISION_CONFLICT)
        service = view.owner.open(scope, view.context)
        memory = service.memory
        if operation == "list":
            result = self._rpc(memory, "list_atoms", limit=20, **params)
            proactive_meta = _proactive_meta_by_atom(memory)
            for atom in result["items"]:
                atom["sources"] = self._sources(memory, atom["id"], user_id)
                enrich_memory_staleness(
                    atom,
                    proactive_meta=proactive_meta.get(str(atom.get("id") or "")),
                )
            return {
                **result,
                "scope": scope,
                "scope_token": scope_token,
                "default_scope": view.context["default_scope"],
                "available_scopes": list(view.context["scopes"]),
                "project_name": view.source.get("project_name"),
            }
        if operation == "save":
            try:
                return cast(dict[str, Any], view.save(scope=scope, user_action=True, **params))
            except ValueError:
                raise OctopError.localized(ErrorCode.MEMORY_REVISION_CONFLICT) from None
        if operation == "deprecate":
            return self._rpc(memory, "deprecate_atom", actor="user", **params)
        if operation == "revisions":
            atom_id = params["atom_id"]
            atom = memory.get_atom(atom_id)
            if atom is None:
                raise OctopError.localized(ErrorCode.NOT_FOUND)
            # Successor links are provided by octop-memory; retain the original
            # source and show the journal for this atom, including corrections.
            result = self._rpc(memory, "list_journal", target_entity_id=atom.entity_id, limit=500)
            related = {atom_id}
            while True:
                previous_size = len(related)
                for item in result["items"]:
                    ids = {
                        item.get("target_atom_id"),
                        (item.get("before") or {}).get("atom_id"),
                        (item.get("after") or {}).get("atom_id"),
                    } - {None}
                    if ids & related:
                        related.update(ids)
                if len(related) == previous_size:
                    break
            result["items"] = [
                item for item in result["items"] if item.get("target_atom_id") in related
            ]
            result["total"] = len(result["items"])
            for item in result["items"]:
                # Notes may carry our source JSON; no raw storage configuration.
                note = item.get("note") or ""
                try:
                    item["source"] = json.loads(note).get("source")
                except (ValueError, AttributeError):
                    item["source"] = None
            return result
        raise ValueError("unknown scoped memory operation")
