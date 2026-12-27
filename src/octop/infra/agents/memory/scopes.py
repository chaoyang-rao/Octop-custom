"""Authorize memory scopes from persisted conversation bindings.

Octop owns identity and project membership. Storage, extraction, search and
revision history remain octop-memory services assembled by octop-harness.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from octop_memory import Memory

from octop.infra.agents.memory.thread_cleanup import close_memory
from octop.infra.agents.teams.primary import current_primary_room, request_user_id
from octop.infra.proactive.memory_guard import ProactiveMemory
from octop.infra.users.groups import expert_visible_to
from octop.infra.utils.feishu_colleague import feishu_group_colleague_enabled
from octop.infra.utils.paths import PathLayout


class MemoryScopePolicy:
    def __init__(self, repos: Any, teams: Any, config: Any) -> None:
        self._repos = repos
        self._teams = teams
        self._config = config

    def _build_specs(self, identities: dict[str, str]) -> dict[str, dict[str, Any]]:
        specs: dict[str, dict[str, Any]] = {}
        for name, identity in identities.items():
            token = hashlib.sha256(identity.encode()).hexdigest()[:32]
            namespace = f"scope_{name}_{token}"
            if self._config.database.is_postgresql:
                backend = {"type": "postgres", "dsn": self._config.database.postgresql_conninfo()}
            else:
                backend = {
                    "type": "sqlite",
                    "db_path": str(
                        PathLayout.from_env().root / "shared-memory" / f"{namespace}.sqlite"
                    ),
                }
            specs[name] = {"namespace": namespace, "backend": backend}
        return specs

    @contextmanager
    def open_proactive_memory(self, user_id: int, hub_agent_id: str) -> Iterator[ProactiveMemory]:
        """Authorize the hub facts store without exposing it to transcript extraction."""
        user = self._repos.user_repo.get(user_id)
        hub = self._repos.agent_repo.get(hub_agent_id)
        if user is None or user.disabled or hub is None or hub.user_id != user_id or hub.is_shared:
            raise PermissionError("proactive memory scope unavailable")
        preference = self._repos.user_brief_repo.get_preference(user_id, hub_agent_id)
        if preference.preferences.get("brief_hub_mode") is not True:
            raise PermissionError("proactive memory requires the user's hub")
        spec = self._build_specs({"hub_proactive": f"user:{user_id}:hub:{hub_agent_id}"})[
            "hub_proactive"
        ]
        backend = dict(spec["backend"])
        kind = backend.pop("type")
        if kind == "sqlite":
            Path(backend["db_path"]).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        memory = Memory(namespace=spec["namespace"], backend=kind, backend_config=backend)
        try:
            yield ProactiveMemory(memory, timezone=self._config.default_timezone)
        finally:
            close_memory(memory)

    def _resolve_colleague_group(self, thread: Any) -> tuple[str, str] | None:
        session_repo = getattr(self._repos, "session_repo", None)
        channel_repo = getattr(self._repos, "channel_repo", None)
        session_key = str(getattr(thread, "session_key", None) or "").strip()
        if session_repo is None or channel_repo is None or not session_key:
            return None
        session = session_repo.get(session_key)
        if session is None or session.channel_chat_type != "group" or not session.channel_id:
            return None
        channel = channel_repo.get(session.channel_id)
        if not feishu_group_colleague_enabled(channel, require_enabled=False):
            return None
        meta = session.channel_metadata if isinstance(session.channel_metadata, dict) else {}
        chat_id = str(meta.get("chat_id") or session.channel_subject_id or "").strip()
        if not chat_id:
            return None
        return (str(session.channel_type or "feishu"), chat_id)

    def resolve(self, actor_id: str, cfg: dict[str, Any]) -> dict[str, Any]:
        """Fail closed; neither model arguments nor project cwd grant access."""
        uid = request_user_id({"configurable": cfg})
        room = current_primary_room()
        thread_id = str(cfg.get("thread_id") or "")
        room_id = str(cfg.get("octop_team_thread_id") or "")
        if room is not None and actor_id == room.primary_id and thread_id == room.thread_id:
            room_id = room.thread_id
            uid = uid or room.user_id
        thread = self._repos.thread_repo.get(room_id or thread_id)
        actor = self._repos.agent_repo.get(actor_id)
        user = self._repos.user_repo.get(uid) if uid is not None else None
        if (
            uid is None
            or user is None
            or user.disabled
            or thread is None
            or thread.user_id != uid
            or actor is None
            or (actor.user_id != uid and not actor.is_shared)
        ):
            raise PermissionError("memory scope unavailable")
        if actor.user_id != uid and not expert_visible_to(
            self._repos, actor, user_id=uid, is_admin=False
        ):
            raise PermissionError("memory expert unavailable")
        if thread.agent_id != actor_id:
            owner = self._repos.agent_repo.get(thread.agent_id)
            if (
                owner is None
                or owner.kind != "team"
                or owner.user_id != uid
                or actor_id not in self._teams.visible_member_ids(owner.agent_id)
            ):
                raise PermissionError("memory room unavailable")

        colleague_group = self._resolve_colleague_group(thread)
        if colleague_group is not None:
            channel_type, chat_id = colleague_group
            colleague_id = thread.agent_id
            specs = self._build_specs(
                {
                    "session": f"group_session:{thread.thread_id}",
                    "group": f"group:{channel_type}:{chat_id}:agent:{colleague_id}",
                    "team": f"team:agent:{colleague_id}",
                }
            )
            return {
                "scopes": specs,
                "default_scope": "group",
                # Group colleague turns recall per-group and cross-group team memory only,
                # never the channel owner's private user or legacy memories.
                "recall_scopes": ["session", "group", "team"],
                "scope_id": specs["group"]["namespace"],
                "legacy_readable": False,
                "source": {
                    "user_id": uid,
                    "agent_id": actor_id,
                    "thread_id": thread.thread_id,
                    "room_agent_id": thread.agent_id,
                    "project_path": None,
                    "project_name": None,
                    "group_chat_id": chat_id,
                },
            }

        # project_path was canonicalized on binding. Do not substitute a task
        # worktree (execution cwd) or resolve it again after a folder is removed.
        project = str(thread.project_path or "")
        identities = {
            "user": f"user:{uid}",
            "expert": f"user:{uid}:expert:{actor_id}",
            "session": f"user:{uid}:thread:{thread.thread_id}",
        }
        if project:
            identities["project"] = f"user:{uid}:project:{project}"
        specs = self._build_specs(identities)
        active = "project" if project else "expert"
        legacy_readable = actor.user_id == uid and not actor.is_shared
        recall_scopes = ["session", "user", active]
        if not project and legacy_readable:
            # Preserve the private expert's historical unbound behavior while
            # keeping unclassified memories out of project conversations.
            recall_scopes.append("legacy")
        return {
            "scopes": specs,
            "default_scope": active,
            # Unclassified/legacy expert memories never auto-enter a project.
            "recall_scopes": recall_scopes,
            "scope_id": specs[active]["namespace"],
            "legacy_readable": legacy_readable,
            "source": {
                "user_id": uid,
                "agent_id": actor_id,
                "thread_id": thread.thread_id,
                "room_agent_id": thread.agent_id,
                "project_path": project or None,
                "project_name": thread.project_name,
            },
        }
