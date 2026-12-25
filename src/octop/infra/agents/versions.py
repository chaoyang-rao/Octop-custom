"""Bounded before-images of workspace documents touched by an expert."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from octop.infra.errors import ErrorCode, OctopError
from octop.infra.utils.ulid import new_ulid

logger = logging.getLogger(__name__)
MAX_FILE = 16 * 1024 * 1024
MAX_STORE = 128 * 1024 * 1024
_SCAN_EXTENSIONS = {
    ".xls",
    ".xlsx",
    ".xlsm",
    ".doc",
    ".docx",
    ".pptx",
    ".ppt",
    ".pdf",
    ".csv",
    ".tsv",
    ".txt",
    ".md",
    ".html",
    ".json",
    ".py",
    ".ts",
    ".tsx",
    ".png",
    ".jpg",
    ".jpeg",
}
_WRITE = {
    "write_file",
    "edit_file",
    "delete_file",
    "move_file",
    "rename_file",
    "write",
    "edit",
    "delete",
    "create_file",
}
_SYSTEM = {
    "sessions",
    "auth",
    "skills",
    "_builtin_skills",
    "agents",
    "node_modules",
    "__pycache__",
    "memory",
    "secrets",
    "credentials",
    "venv",
}
_EXCLUDE = {
    "memory.md",
    "user.md",
    "soul.md",
    "agents.md",
    "identity.md",
    "tools.md",
    "config.json",
    "credentials.json",
    "auth.json",
}


def fingerprint(data: bytes | None) -> str:
    return hashlib.sha256(data).hexdigest() if data is not None else "missing"


def relative(ws: Any, raw: str) -> str:
    """Only regular, relative workspace entries. Recheck at restore time."""
    name = raw.strip().replace("\\", "/")
    root = Path(ws.workspace_dir)
    if name.startswith(root.as_posix() + "/"):
        name = name[len(root.as_posix()) + 1 :]
    if name.startswith("/workspace/"):
        name = name[len("/workspace/") :]
    path = PurePosixPath(name)
    if (
        not name
        or not path.parts
        or path.is_absolute()
        or ":" in name
        or "\x00" in name
        or any(p.startswith((".", "~")) or p.casefold() in _SYSTEM for p in path.parts)
        or path.name.casefold() in _EXCLUDE
        or path.suffix.lower()
        in {".db", ".sqlite", ".sqlite3", ".key", ".pem", ".p12", ".pfx", ".env"}
    ):
        return ""
    local = root
    for piece in path.parts:
        local = local / piece
        if local.is_symlink():
            return ""
    if local.exists() and (
        not local.is_file() or local.stat().st_nlink > 1 or local.stat().st_size > MAX_FILE
    ):
        return ""
    return path.as_posix()


def _read(ws: Any, path: str) -> bytes | None:
    if not relative(ws, path):
        raise OctopError.localized(ErrorCode.FORBIDDEN)
    data = ws.download_bytes(path)
    if data is not None and len(data) > MAX_FILE:
        raise OctopError.localized(ErrorCode.FORBIDDEN)
    if data is None and ws.exists(path):
        raise OSError("unreadable workspace file")
    return bytes(data) if data is not None else None


def _documents(ws: Any) -> set[str]:
    # Only inspect metadata here. File content always goes through BackendWorkspace.
    root = Path(ws.workspace_dir)
    stack = [root]
    files: set[str] = set()
    visited = 0
    while stack and visited < 1500:
        for child in stack.pop().iterdir():
            visited += 1
            if visited > 1500:
                break
            if child.name.startswith(".") or child.name.casefold() in _SYSTEM or child.is_symlink():
                continue
            if child.is_dir():
                stack.append(child)
            elif child.suffix.lower() in _SCAN_EXTENSIONS:
                path = relative(ws, child.relative_to(root).as_posix())
                if path:
                    files.add(path)
    return files


@dataclass
class Capture:
    repo: Any
    ws: Any
    uid: int
    agent: str
    thread: str
    run: str
    shell: bool
    paths: set[str]
    saved: dict[str, tuple[str, str]]

    def begin(self) -> None:
        if self.shell:
            self.paths = _documents(self.ws)
        remaining = 32 * 1024 * 1024
        for path in sorted(self.paths)[:60]:
            data = _read(self.ws, path)
            if data is not None:
                if len(data) > remaining:
                    continue
                remaining -= len(data)
            version = self.repo.save_version(
                self.uid, self.agent, self.thread, self.run, path, data, None, "pending", MAX_STORE
            )
            if version:
                self.saved[path] = (version, fingerprint(data))

    def finish(self) -> None:
        try:
            if self.shell:
                for path in sorted(_documents(self.ws) - self.paths)[:60]:
                    data = _read(self.ws, path)
                    if data is not None:
                        self.repo.save_version(
                            self.uid,
                            self.agent,
                            self.thread,
                            self.run,
                            path,
                            None,
                            fingerprint(data),
                            "created",
                            MAX_STORE,
                        )
            for path, (version, before) in self.saved.items():
                current = _read(self.ws, path)
                after = fingerprint(current)
                action = (
                    "unchanged"
                    if before == after
                    else (
                        "created"
                        if before == "missing"
                        else "deleted"
                        if current is None
                        else "modified"
                    )
                )
                self.repo.seal_version(version, action, after)
        except Exception:
            logger.warning("Workspace version pending after tool execution")


def begin_capture(
    repo: Any, ws: Any, agent: str, uid: int, thread: str, run: str, call: dict[str, Any]
) -> Capture | None:
    tool = str(call.get("name") or "").rsplit("/", 1)[-1]
    shell = tool in {"execute", "shell", "run_command", "execute_command", "bash", "python"}
    if not uid or not thread or (tool not in _WRITE and not shell):
        return None
    try:
        args = call.get("args") or {}
        paths = {
            relative(ws, args[k])
            for k in ("path", "file_path", "source", "destination", "dest", "destination_path")
            if isinstance(args.get(k), str)
        }
        paths.discard("")
        if not shell and not paths:
            return None
        capture = Capture(repo, ws, uid, agent, thread, run or new_ulid(), shell, paths, {})
        capture.begin()
        return capture
    except Exception:
        logger.warning("Could not snapshot tool files")
        return None


def load_version(repo: Any, uid: int, agent: str, thread: str, version: str) -> dict[str, Any]:
    record = repo.version(uid, agent, thread, version)
    if not record or record["before_data"] is None:
        raise OctopError.localized(ErrorCode.NOT_FOUND)
    return dict(record)


def restore(repo: Any, ws: Any, uid: int, agent: str, thread: str, version: str) -> None:
    item = load_version(repo, uid, agent, thread, version)
    path = item["path"]
    current = _read(ws, path)
    latest = next((r for r in repo.versions(uid, agent, thread) if r["path"] == path), None)
    if not latest:
        raise OctopError.localized(ErrorCode.NOT_FOUND)
    head = repo.version(uid, agent, thread, latest["version_id"])
    if not head or head["after_hash"] != fingerprint(current):
        raise OctopError.localized(ErrorCode.WORKSPACE_VERSION_CHANGED)
    data = bytes(item["before_data"])
    if current == data:
        return
    backup = repo.save_version(
        uid, agent, thread, new_ulid(), path, current, None, "pending", MAX_STORE
    )
    if not backup or fingerprint(_read(ws, path)) != fingerprint(current):
        raise OctopError.localized(ErrorCode.WORKSPACE_VERSION_CHANGED)
    ws.upload_bytes(path, data)
    if _read(ws, path) != data:
        raise OctopError.localized(ErrorCode.WORKSPACE_VERSION_CHANGED)
    repo.seal_version(backup, "restored", fingerprint(data))
