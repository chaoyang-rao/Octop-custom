"""Member update polling, bounded downloads and short-lived native install tickets."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import platform
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
from packaging.version import Version

from octop.infra.auth.enterprise import client_for
from octop.infra.client_updates.github import (
    allowed_download_host,
    download_mirror_urls,
)
from octop.infra.client_updates.models import (
    ClientRelease,
    DeviceReport,
    Platform,
    Product,
    SignedRelease,
    canonical,
    failure,
    verify_release,
)
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.tasks.conversations import conversation_statuses
from octop.infra.users.identity import User

NAMESPACE = "client-updates"
_JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_DEFAULT_MAX_RETAINED_JOBS = 1
_DEFAULT_MAX_JOB_AGE_SECONDS = 7 * 24 * 3600
_ORPHAN_JOB_GRACE_SECONDS = 3600
_TERMINAL_CLEANUP_PHASES = frozenset({"accepted", "rolled_back", "cancelled"})
_HELPER_BINARY_NAMES = (
    "client-updater",
    "client-updater.exe",
    "Dora-updater",
    "Dora-updater.exe",
)


def _process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = getattr(ctypes, "windll", None)
        if kernel32 is None:
            return False
        handle = kernel32.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_uint32()
            if not kernel32.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return bool(code.value == 259)
        finally:
            kernel32.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _is_terminal_cleanup_phase(phase: Any, error_code: Any) -> bool:
    if phase in _TERMINAL_CLEANUP_PHASES:
        return True
    return bool(phase == "failed" and error_code != "CLIENT_UPDATE_RECOVERY_REQUIRED")


def _remove_tree_best_effort(target: Path) -> bool:
    try:
        shutil.rmtree(target)
        return True
    except FileNotFoundError:
        return True
    except PermissionError:
        pass
    except OSError:
        return False
    for current_root, dir_names, file_names in os.walk(target, followlinks=False):
        root_path = Path(current_root)
        with contextlib.suppress(OSError):
            if not root_path.is_symlink():
                os.chmod(root_path, root_path.stat().st_mode | 0o700)
        for name in (*dir_names, *file_names):
            child = root_path / name
            with contextlib.suppress(OSError):
                if child.is_symlink():
                    continue
                mode = child.lstat().st_mode
                os.chmod(child, mode | (0o700 if child.is_dir() else 0o600))
    try:
        shutil.rmtree(target)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _trim_terminal_job_dir(directory: Path) -> tuple[bool, int]:
    trimmed = False
    errors = 0
    for name in ("payload.zip", "payload.part", *_HELPER_BINARY_NAMES):
        path = directory / name
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            errors += 1
            continue
        try:
            path.unlink()
            trimmed = True
        except FileNotFoundError:
            continue
        except OSError:
            errors += 1
    backup = directory / "backup"
    try:
        backup_info = backup.lstat()
    except FileNotFoundError:
        backup_info = None
    except OSError:
        backup_info = None
        errors += 1
    if backup_info is not None:
        if backup.is_symlink():
            try:
                backup.unlink()
                trimmed = True
            except FileNotFoundError:
                pass
            except OSError:
                errors += 1
        elif _remove_tree_best_effort(backup):
            trimmed = True
        else:
            errors += 1
    return trimmed, errors


def host_platform() -> Platform | None:
    machine = platform.machine().lower()
    if os.name == "nt" and machine in {"amd64", "x86_64"}:
        return "windows-amd64"
    if platform.system() == "Darwin":
        return "darwin-arm64" if machine == "arm64" else "darwin-amd64"
    return None


def atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".writing-" + uuid.uuid4().hex)
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            os.chmod(temporary, 0o600)
            stream.write(canonical(value).decode())
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _previous_job(job: dict[str, Any], release: ClientRelease) -> bool:
    """Do not report a finished job for an older release as this download."""
    return job.get("target_version") != release.version and job.get("phase") in {
        "accepted",
        "failed",
        "rolled_back",
        "cancelled",
    }


class ClientUpdateNode:
    def __init__(self, server: Any, *, native_platform: Platform | None = None) -> None:
        self.server = server
        self.settings = server.services.settings_repo
        self.platform = native_platform or host_platform()
        self.root = Path(server.paths.root) / NAMESPACE
        self._lock = asyncio.Lock()
        self._downloads: dict[str, asyncio.Task[None]] = {}
        self._task: asyncio.Task[None] | None = None
        self._last_poll: dict[int, float] = {}
        self._lease: tuple[str, float] | None = None
        self._local_database = self._database_is_local()
        self._pending = bool(
            re.fullmatch(r"[0-9a-f]{32}", os.environ.get("OCTOP_CLIENT_UPDATE_PENDING", ""))
        )

    @property
    def product(self) -> Product:
        return (
            "octop-companion"
            if os.environ.get("OCTOP_DESKTOP_CLIENT_PRODUCT") == "octop-companion"
            else "octop-desktop"
        )

    def _verify(self, envelope: SignedRelease, authority: str) -> ClientRelease:
        return verify_release(envelope, authority, product=self.product)

    @property
    def native_version(self) -> str:
        return str(os.environ.get("OCTOP_DESKTOP_CLIENT_VERSION") or "")

    def _database_is_local(self, resolve: bool = False) -> bool:
        database = self.server.services.config.database
        path = database.resolve_sqlite_path(self.server.paths.root)
        root = Path(self.server.paths.root)
        if resolve:
            path, root = path.resolve(), root.resolve()
        else:
            path, root = Path(os.path.abspath(path)), Path(os.path.abspath(root))
        return bool(database.driver == "sqlite" and path.is_relative_to(root))

    @property
    def supported(self) -> bool:
        return bool(
            self.platform
            and self.native_version
            and os.environ.get("OCTOP_DESKTOP_UPDATER_PROTOCOL") == "1"
            and os.environ.get("OCTOP_DESKTOP_PROGRAM_ROOT")
            and getattr(self.server.services.db, "dialect", "") == "sqlite"
            and self._local_database
            and client_for(self.server) is not None
        )

    @property
    def applying(self) -> bool:
        return self._lease is not None or self.pending_activation()

    def pending_activation(self) -> bool:
        return self._pending

    def _key(self, user_id: int) -> str:
        return f"enterprise.client_updates.node.{user_id}"

    def _state(self, user_id: int) -> dict[str, Any]:
        return dict(
            json.loads(
                self.settings.get(self._key(user_id))
                or '{"revision":0,"envelope":null,"job_id":null,"last_check":null}'
            )
        )

    def _change(self, user_id: int, changes: dict[str, Any]) -> dict[str, Any]:
        for _ in range(5):
            raw = self.settings.get(self._key(user_id))
            state = self._state(user_id)
            if "revision" in changes and changes["revision"] < state["revision"]:
                raise failure(ErrorCode.CLIENT_UPDATE_INTEGRITY)
            if changes.get("subject") and changes["subject"] != state.get("subject"):
                state["job_id"] = None
            state.update(changes)
            if self.settings.compare_and_set(self._key(user_id), raw, canonical(state).decode()):
                return state
        raise failure(ErrorCode.CLIENT_UPDATE_CONFLICT)

    def cleanup_jobs(
        self,
        *,
        keep_job_id: str | None = None,
        max_retained: int = _DEFAULT_MAX_RETAINED_JOBS,
        max_age_seconds: float = _DEFAULT_MAX_JOB_AGE_SECONDS,
        now: float | None = None,
    ) -> dict[str, int]:
        """Reclaim terminal job artifacts and expired job directories safely."""
        report = {"trimmed": 0, "removed": 0, "errors": 0}
        now_ts = time.time() if now is None else now
        keep_limit = max_retained if max_retained > 0 else _DEFAULT_MAX_RETAINED_JOBS
        max_age = max_age_seconds if max_age_seconds > 0 else _DEFAULT_MAX_JOB_AGE_SECONDS
        jobs_dir = self.root / "jobs"
        for directory in (self.root, jobs_dir):
            try:
                directory.lstat()
            except FileNotFoundError:
                return report
            except OSError:
                report["errors"] += 1
                return report
            if directory.is_symlink() or not directory.is_dir():
                return report

        protected_ids: set[str] = set()
        if keep_job_id and _JOB_ID_RE.fullmatch(keep_job_id):
            protected_ids.add(keep_job_id)
        for identifier, task in self._downloads.items():
            if not task.done() and _JOB_ID_RE.fullmatch(identifier):
                protected_ids.add(identifier)
        if self._lease and _JOB_ID_RE.fullmatch(self._lease[0]):
            protected_ids.add(self._lease[0])
        pending_env = os.environ.get("OCTOP_CLIENT_UPDATE_PENDING", "")
        if _JOB_ID_RE.fullmatch(pending_env):
            protected_ids.add(pending_env)

        active_job_id: str | None = None
        active_helper_alive = False
        active_unreadable = False
        active_path = self.root / "active.json"
        try:
            active_stat = active_path.lstat()
        except FileNotFoundError:
            active_stat = None
        except OSError:
            active_stat = None
            active_unreadable = True
        if active_stat is not None:
            if (
                active_path.is_symlink()
                or not active_path.is_file()
                or active_stat.st_size > 1_000_000
            ):
                active_unreadable = True
            else:
                try:
                    active_data = json.loads(active_path.read_text(encoding="utf-8"))
                    candidate_id = (
                        active_data.get("job_id") if isinstance(active_data, dict) else None
                    )
                    if isinstance(candidate_id, str) and _JOB_ID_RE.fullmatch(candidate_id):
                        active_job_id = candidate_id
                        helper_pid = active_data.get("helper_pid")
                        if (
                            isinstance(helper_pid, int)
                            and not isinstance(helper_pid, bool)
                            and _process_alive(helper_pid)
                        ):
                            active_helper_alive = True
                    else:
                        active_unreadable = True
                except (OSError, ValueError):
                    active_unreadable = True

        try:
            entries = list(jobs_dir.iterdir())
        except OSError:
            report["errors"] += 1
            return report

        terminal: list[tuple[float, str, Path, bool]] = []
        for entry in entries:
            name = entry.name
            if not _JOB_ID_RE.fullmatch(name):
                continue
            try:
                entry_stat = entry.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                report["errors"] += 1
                continue
            if entry.is_symlink() or not entry.is_dir():
                continue
            if name == active_job_id and active_helper_alive:
                continue
            is_protected = name == active_job_id or name in protected_ids
            job_file = entry / "job.json"
            try:
                job_stat = job_file.lstat()
            except FileNotFoundError:
                if (
                    not is_protected
                    and not active_unreadable
                    and now_ts - entry_stat.st_mtime >= _ORPHAN_JOB_GRACE_SECONDS
                ):
                    if _remove_tree_best_effort(entry):
                        report["removed"] += 1
                    else:
                        report["errors"] += 1
                continue
            except OSError:
                report["errors"] += 1
                continue
            if job_file.is_symlink() or not job_file.is_file() or job_stat.st_size > 1_000_000:
                continue
            try:
                meta = json.loads(job_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict) or meta.get("id") != name:
                continue
            if not _is_terminal_cleanup_phase(meta.get("phase"), meta.get("error_code")):
                continue
            terminal.append((job_stat.st_mtime, name, entry, is_protected))

        terminal.sort(key=lambda item: (item[0], item[1]), reverse=True)
        retained = sum(1 for _, _, _, is_protected in terminal if is_protected)
        for mtime, _, entry, is_protected in terminal:
            keep = is_protected
            if not keep and now_ts - mtime <= max_age and retained < keep_limit:
                keep = True
                retained += 1
            if keep:
                trimmed, err_count = _trim_terminal_job_dir(entry)
                report["errors"] += err_count
                if trimmed:
                    report["trimmed"] += 1
            elif _remove_tree_best_effort(entry):
                report["removed"] += 1
            else:
                report["errors"] += 1
        return report

    def _directory(self, identifier: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{32}", identifier):
            raise failure()
        directory = self.root / "jobs" / identifier
        for parent in [self.root, self.root / "jobs", directory]:
            if parent.is_symlink():
                raise failure(ErrorCode.CLIENT_UPDATE_INTEGRITY)
        return directory

    def _job(self, identifier: str) -> dict[str, Any]:
        path = self._directory(identifier) / "job.json"
        if path.is_symlink() or path.stat().st_size > 1_000_000:
            raise failure(ErrorCode.CLIENT_UPDATE_INTEGRITY)
        return dict(json.loads(path.read_text()))

    def _write_job(self, value: dict[str, Any]) -> None:
        atomic_json(self._directory(value["id"]) / "job.json", value)

    async def _fetch(self, user: User) -> tuple[dict[str, Any], ClientRelease | None]:
        client = client_for(self.server)
        if client is None:
            raise failure(ErrorCode.ENTERPRISE_NOT_CONFIGURED)
        self._local_database = await asyncio.to_thread(self._database_is_local, True)
        await client.authorize(user)
        credentials = await asyncio.to_thread(client._state, user.id)
        response = await client._remote(
            "GET",
            f"/api/enterprise/client-updates/catalog?product={self.product}",
            token=credentials["token"],
        )
        state = await asyncio.to_thread(self._state, user.id)
        revision = int(response["revision"])
        if revision < state["revision"]:
            raise failure(ErrorCode.CLIENT_UPDATE_INTEGRITY)
        key = "companion_envelope" if self.product == "octop-companion" else "envelope"
        envelope = SignedRelease.model_validate(response[key]) if response.get(key) else None
        release = (
            await asyncio.to_thread(self._verify, envelope, client.authority) if envelope else None
        )
        product_revision = int(response.get("product_revision") or revision)
        if product_revision > revision or (release and release.revision != product_revision):
            raise failure(ErrorCode.CLIENT_UPDATE_INTEGRITY)
        previous_product_revision = state.get("product_revision")
        if previous_product_revision is not None and product_revision < previous_product_revision:
            raise failure(ErrorCode.CLIENT_UPDATE_INTEGRITY)
        if (
            previous_product_revision is None
            and release
            and state.get("envelope")
            and product_revision < state["revision"]
        ):
            previous = await asyncio.to_thread(
                self._verify, SignedRelease.model_validate(state["envelope"]), client.authority
            )
            if previous.model_dump(exclude={"revision"}) != release.model_dump(
                exclude={"revision"}
            ):
                raise failure(ErrorCode.CLIENT_UPDATE_INTEGRITY)
        state = await asyncio.to_thread(
            self._change,
            user.id,
            {
                "revision": revision,
                "product_revision": product_revision
                if response.get("product_revision") is not None
                else None,
                "envelope": envelope.model_dump(mode="json") if envelope else None,
                "last_check": int(time.time()),
                "subject": credentials["subject"],
            },
        )
        return state, release

    async def busy(self) -> bool:
        runtime = getattr(self.server, "app_runtime", None)
        registry = getattr(runtime, "agent_registry", None)
        if registry is None or bool(getattr(self.server, "_client_update_mutations", None)):
            return True
        rows = await asyncio.to_thread(self.server.services.agent_repo.list_all)
        if any(registry.is_agent_active(row.agent_id) for row in rows):
            return True
        if not rows:
            return False
        gateway = getattr(runtime, "gateway", None)
        hub = getattr(gateway, "ws_hub", None)
        store = getattr(
            getattr(getattr(gateway, "processor", None), "hitl_coordinator", None), "store", None
        )
        pending = getattr(store, "pending_thread_ids", None)
        socket_active = getattr(hub, "is_turn_active", None)
        if (
            not callable(pending)
            or not callable(socket_active)
            or not callable(getattr(registry, "acp_activity_snapshot", None))
        ):
            return True
        users = await asyncio.to_thread(self.server.services.user_repo.list, include_disabled=True)
        threads: set[str] = set()
        for user in users:
            pairs = await asyncio.to_thread(self.server.services.thread_repo.list_for_user, user.id)
            threads.update(thread_id for _, thread_id in pairs)
            collaboration = await conversation_statuses(
                self.server, user.id, [thread_id for _, thread_id in pairs]
            )
            if any(value.get("active") for value in collaboration.values()):
                return True
            # A shared expert and a team's host may be paused on another
            # member's thread. Read all local users, including disabled ones.
            if any(pending(agent_id=row.agent_id, user_id=user.id) for row in rows):
                return True
        if any(socket_active(thread_id) for thread_id in threads):
            return True
        for row in rows:
            snapshot = await registry.acp_activity_snapshot(row.agent_id, frozenset(threads))
            if (
                snapshot is None
                or snapshot.get("working_thread_ids")
                or snapshot.get("waiting_thread_ids")
            ):
                return True
        return False

    async def status(self, user: User, *, refresh: bool = False) -> dict[str, Any]:
        state = await asyncio.to_thread(self._state, user.id)
        error = None
        client = client_for(self.server)
        release = None
        try:
            if client and (
                refresh or not state["last_check"] or time.time() - state["last_check"] >= 30
            ):
                state, release = await self._fetch(user)
            elif client and state["envelope"]:
                release = await asyncio.to_thread(
                    self._verify,
                    SignedRelease.model_validate(state["envelope"]),
                    client.authority,
                )
        except OctopError as exc:
            error = exc.code.value
        available = bool(
            release
            and release.enabled
            and self.native_version
            and Version(release.version) > Version(self.native_version)
        )
        job = None
        if state["job_id"]:
            with contextlib.suppress(OSError, ValueError, KeyError, OctopError):
                saved = await asyncio.to_thread(self._job, state["job_id"])
                if saved["owner_user_id"] == user.id and not (
                    available and release and _previous_job(saved, release)
                ):
                    job = {
                        key: saved.get(key)
                        for key in (
                            "id",
                            "phase",
                            "downloaded_bytes",
                            "total_bytes",
                            "error_code",
                            "error_detail",
                            "target_version",
                        )
                    }
        return {
            "supported": self.supported,
            "platform": self.platform,
            "current_version": self.native_version or None,
            "revision": state.get("product_revision") or state["revision"],
            "available": available,
            "version": release.version if release else None,
            "notes": release.notes if release else "",
            "last_check": state["last_check"],
            "busy": await self.busy() if self.supported else False,
            "job": job,
            "error_code": error,
        }

    async def download(self, user: User) -> dict[str, Any]:
        if not self.supported:
            raise failure(ErrorCode.CLIENT_UPDATE_UNSUPPORTED)
        async with self._lock:
            if self.applying:
                raise failure(ErrorCode.CLIENT_UPDATE_BUSY)
            if any(not task.done() for task in self._downloads.values()):
                raise failure(ErrorCode.CLIENT_UPDATE_BUSY)
            state, release = await self._fetch(user)
            if (
                not self.supported
                or not release
                or not release.enabled
                or Version(release.version) <= Version(self.native_version)
            ):
                raise failure(ErrorCode.CLIENT_UPDATE_CONFLICT)
            package = next(item for item in release.packages if item.platform == self.platform)
            await asyncio.to_thread(self.cleanup_jobs)
            if (
                await asyncio.to_thread(shutil.disk_usage, self.server.paths.root)
            ).free < package.size * 3:
                raise failure(ErrorCode.CLIENT_UPDATE_DOWNLOAD_FAILED)
            identifier = uuid.uuid4().hex
            value = {
                "schema_version": 1,
                "id": identifier,
                "owner_user_id": user.id,
                "subject": state["subject"],
                "platform": self.platform,
                "current_version": self.native_version,
                "target_version": release.version,
                "revision": release.revision,
                "phase": "downloading",
                "downloaded_bytes": 0,
                "total_bytes": package.size,
                "envelope": state["envelope"],
                "error_code": None,
            }
            if self.product == "octop-companion":
                value["product"] = self.product
            await asyncio.to_thread(self._write_job, value)
            await asyncio.to_thread(self._change, user.id, {"job_id": identifier})
            self._downloads[identifier] = asyncio.create_task(
                self._download(
                    user,
                    value,
                    package.url,
                    package.sha256,
                    mirror_urls=download_mirror_urls(release.tag, package.filename),
                ),
                name="client-update-download",
            )
        return await self.status(user)

    async def _download_from_url(
        self,
        value: dict[str, Any],
        url: str,
        partial: Path,
        *,
        max_attempts: int = 4,
    ) -> tuple[int, str]:
        digest = hashlib.sha256()
        count = 0
        last_write = time.monotonic()
        last_error: Exception | None = None
        for attempt in range(max_attempts):
            current_url = url
            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(connect=20.0, read=90.0, write=30.0, pool=30.0),
                    follow_redirects=False,
                ) as client:
                    for _ in range(5):
                        if not allowed_download_host(current_url):
                            raise failure(ErrorCode.CLIENT_UPDATE_INTEGRITY)
                        headers = {"User-Agent": "OctopCustom-Updater/1"}
                        if count > 0:
                            headers["Range"] = f"bytes={count}-"
                        async with client.stream("GET", current_url, headers=headers) as response:
                            if response.status_code in {301, 302, 303, 307, 308}:
                                current_url = str(response.url.join(response.headers["location"]))
                                continue
                            response.raise_for_status()
                            resuming = (
                                count > 0
                                and response.status_code == 206
                                and str(response.headers.get("content-range", "")).startswith(
                                    f"bytes {count}-"
                                )
                            )
                            if not resuming:
                                count = 0
                                digest = hashlib.sha256()
                            mode = "ab" if resuming else "wb"
                            stream = await asyncio.to_thread(partial.open, mode)
                            try:
                                await asyncio.to_thread(os.chmod, partial, 0o600)
                                async for block in response.aiter_bytes():
                                    count += len(block)
                                    if count > value["total_bytes"]:
                                        raise failure(ErrorCode.CLIENT_UPDATE_INTEGRITY)
                                    digest.update(block)
                                    await asyncio.to_thread(stream.write, block)
                                    if time.monotonic() - last_write >= 0.5:
                                        value["downloaded_bytes"] = count
                                        await asyncio.to_thread(self._write_job, value)
                                        last_write = time.monotonic()
                            finally:
                                await asyncio.to_thread(stream.close)
                            return count, digest.hexdigest()
                    raise failure(ErrorCode.CLIENT_UPDATE_DOWNLOAD_FAILED)
            except OctopError as exc:
                if exc.code == ErrorCode.CLIENT_UPDATE_INTEGRITY:
                    raise
                last_error = exc
            except (httpx.HTTPError, OSError, ValueError, KeyError) as exc:
                # 404/403 from a mirror should fail over quickly instead of sleeping repeatedly.
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {
                    400,
                    403,
                    404,
                    410,
                }:
                    raise
                last_error = exc
            if attempt + 1 < max_attempts:
                await asyncio.sleep(min(4.0, 0.5 * (2**attempt)))
        assert last_error is not None
        raise last_error

    async def _download(
        self,
        user: User,
        value: dict[str, Any],
        url: str,
        expected_sha: str,
        *,
        mirror_urls: list[str] | tuple[str, ...] = (),
    ) -> None:
        directory = await asyncio.to_thread(self._directory, value["id"])
        partial = directory / "payload.part"
        try:
            candidates = [*(candidate for candidate in mirror_urls if candidate), url]
            count = 0
            actual_sha = ""
            last_exc: Exception | None = None
            for index, candidate in enumerate(candidates):
                has_fallback = index + 1 < len(candidates)
                try:
                    count, actual_sha = await self._download_from_url(
                        value,
                        candidate,
                        partial,
                        max_attempts=3 if has_fallback else 4,
                    )
                    if count != value["total_bytes"] or actual_sha != expected_sha:
                        raise failure(ErrorCode.CLIENT_UPDATE_INTEGRITY)
                    last_exc = None
                    break
                except OctopError as exc:
                    if exc.code == ErrorCode.CLIENT_UPDATE_INTEGRITY and not has_fallback:
                        raise
                    last_exc = exc
                except (OSError, httpx.HTTPError, ValueError, KeyError) as exc:
                    last_exc = exc
                await asyncio.to_thread(partial.unlink, missing_ok=True)
            if last_exc is not None:
                raise last_exc
            try:
                _, latest = await self._fetch(user)
            except OctopError as exc:
                # The bytes already match the signed release. prepare_install
                # must still fetch and authorize it again before native handoff.
                if exc.code != ErrorCode.ENTERPRISE_UNAVAILABLE:
                    raise
            else:
                if not latest or not latest.enabled or latest.revision != value["revision"]:
                    raise failure(ErrorCode.CLIENT_UPDATE_CONFLICT)
            await asyncio.to_thread(partial.replace, directory / "payload.zip")
            value.update(phase="downloaded", downloaded_bytes=count, error_detail=None)
        except asyncio.CancelledError:
            value.update(phase="cancelled")
        except (OctopError, OSError, httpx.HTTPError, ValueError, KeyError) as exc:
            detail = (
                f"{type(exc).__name__}: {exc}"
                if not isinstance(exc, OctopError)
                else exc.code.value
            )[:220]
            value.update(
                phase="failed",
                error_code=exc.code.value
                if isinstance(exc, OctopError)
                else ErrorCode.CLIENT_UPDATE_DOWNLOAD_FAILED.value,
                error_detail=detail,
            )
        finally:
            await asyncio.to_thread(partial.unlink, missing_ok=True)
            await asyncio.to_thread(self._write_job, value)
            with contextlib.suppress(OctopError):
                await self.report(user, value)

    async def prepare_install(
        self, user: User, identifier: str, *, interrupt: bool = False
    ) -> dict[str, str]:
        if not self.supported:
            raise failure(ErrorCode.CLIENT_UPDATE_UNSUPPORTED)
        async with self._lock:
            value = await asyncio.to_thread(self._job, identifier)
            if value["owner_user_id"] != user.id or value["phase"] not in {
                "downloaded",
                "waiting_idle",
            }:
                raise failure(ErrorCode.CLIENT_UPDATE_CONFLICT)
            state, release = await self._fetch(user)
            if value.get("subject") != state["subject"]:
                raise failure(ErrorCode.CLIENT_UPDATE_CONFLICT)
            if (
                not self.supported
                or not release
                or not release.enabled
                or release.revision != value["revision"]
            ):
                raise failure(ErrorCode.CLIENT_UPDATE_CONFLICT)
            if (interrupt and getattr(self.server, "_client_update_mutations", False)) or (
                not interrupt and await self.busy()
            ):
                value["phase"] = "waiting_idle"
                await asyncio.to_thread(self._write_job, value)
                raise failure(ErrorCode.CLIENT_UPDATE_BUSY)
            registry = self.server.app_runtime.agent_registry
            reserved = (
                registry.try_begin_application_update(interrupt=True)
                if interrupt
                else registry.try_begin_application_update()
            )
            if not reserved:
                raise failure(ErrorCode.CLIENT_UPDATE_BUSY)
            self._lease = (identifier, time.monotonic() + 120)
            try:
                # The native handoff stops the owned backend (and its work)
                # before taking a data backup. Never bypass a concurrent save.
                if (interrupt and getattr(self.server, "_client_update_mutations", False)) or (
                    not interrupt and await self.busy()
                ):
                    raise failure(ErrorCode.CLIENT_UPDATE_BUSY)
                value.update(
                    phase="applying",
                    approved_at=int(time.time()),
                    expires_at=int(time.time()) + 120,
                    app_root=os.environ["OCTOP_DESKTOP_PROGRAM_ROOT"],
                    data_root=str(self.server.paths.root),
                )
                await asyncio.to_thread(self._write_job, value)
            except BaseException:
                self.release_install()
                raise
            return {"job_id": identifier}

    def release_install(self) -> None:
        runtime = getattr(self.server, "app_runtime", None)
        registry = getattr(runtime, "agent_registry", None)
        if registry is not None:
            registry.end_application_update()
        self._lease = None

    async def abort_install(self, user: User, identifier: str) -> dict[str, Any]:
        async with self._lock:
            value = await asyncio.to_thread(self._job, identifier)
            if value["owner_user_id"] != user.id or not self._lease or self._lease[0] != identifier:
                raise failure(ErrorCode.CLIENT_UPDATE_CONFLICT)
            self.release_install()
            value.update(phase="downloaded", expires_at=0)
            await asyncio.to_thread(self._write_job, value)
        return await self.status(user)

    async def cancel(self, user: User, identifier: str) -> dict[str, Any]:
        value = await asyncio.to_thread(self._job, identifier)
        if value["owner_user_id"] != user.id:
            raise failure(ErrorCode.FORBIDDEN)
        if value["phase"] not in {
            "downloading",
            "downloaded",
            "waiting_idle",
            "failed",
            "rolled_back",
            "cancelled",
        }:
            raise failure(ErrorCode.CLIENT_UPDATE_CONFLICT)
        task = self._downloads.get(identifier)
        if task and not task.done():
            task.cancel()
            await task
        else:
            value["phase"] = "cancelled"
            await asyncio.to_thread(self._write_job, value)
        return await self.status(user)

    async def report(self, user: User, value: dict[str, Any] | None = None) -> None:
        if not self.supported:
            return
        client = client_for(self.server)
        if client is None:
            return
        assert self.platform is not None
        credentials = await asyncio.to_thread(client._state, user.id)
        if value and value.get("subject") != credentials["subject"]:
            return
        detail_raw = value.get("error_detail") if value else None
        error_detail = str(detail_raw)[:240] if isinstance(detail_raw, str) and detail_raw else None
        machine_id = None
        with contextlib.suppress(Exception):
            from octop.infra.auth.enterprise import local_machine_id

            machine_id = await asyncio.to_thread(local_machine_id, self.server.services)
        report = DeviceReport(
            product=self.product,
            platform=self.platform,
            device_name=platform.node()[:80],
            current_version=self.native_version,
            target_version=value.get("target_version") if value else None,
            phase=value["phase"] if value else "idle",
            error_code=value.get("error_code") if value else None,
            error_detail=error_detail,
            machine_id=machine_id,
        )
        await client._remote(
            "POST",
            "/api/enterprise/client-updates/report",
            token=credentials["token"],
            body=report.model_dump(mode="json", exclude_none=True),
        )

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="company-client-updates")

    async def stop(self) -> None:
        for task in self._downloads.values():
            task.cancel()
        if self._downloads:
            await asyncio.gather(*self._downloads.values(), return_exceptions=True)
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _run(self) -> None:
        while True:
            if self._lease and time.monotonic() > self._lease[1]:
                self.release_install()
            if self._pending:
                with contextlib.suppress(OSError, ValueError, KeyError, OctopError):
                    pending_id = os.environ["OCTOP_CLIENT_UPDATE_PENDING"]
                    value = await asyncio.to_thread(self._job, pending_id)
                    if value["phase"] == "accepted":
                        await self.server.resume_after_client_update()
                        self._pending = False
                        await asyncio.to_thread(self.cleanup_jobs, keep_job_id=pending_id)
            if self.supported and not self.pending_activation():
                users = await asyncio.to_thread(self.server.services.user_repo.list)
                for row in users:
                    if time.monotonic() - self._last_poll.get(row.id, 0) < 30:
                        continue
                    self._last_poll[row.id] = time.monotonic()
                    user = await asyncio.to_thread(self.server.user_manager.get_by_id, row.id)
                    if user is None:
                        continue
                    with contextlib.suppress(OctopError, ValueError, OSError, KeyError):
                        state, release = await self._fetch(user)
                        job = None
                        if state["job_id"]:
                            with contextlib.suppress(OSError, ValueError, KeyError, OctopError):
                                job = await asyncio.to_thread(self._job, state["job_id"])
                        if (
                            release
                            and (job is None or _previous_job(job, release))
                            and release.enabled
                            and Version(release.version) > Version(self.native_version)
                        ):
                            job = {
                                "subject": state["subject"],
                                "phase": "available",
                                "target_version": release.version,
                            }
                        await self.report(user, job)
            await asyncio.sleep(1)


def updates_for(server: Any) -> ClientUpdateNode:
    value = getattr(server, "_client_updates", None)
    if value is None:
        value = ClientUpdateNode(server)
        server._client_updates = value
    return value
