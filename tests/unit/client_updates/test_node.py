"""Local update consent, identity isolation, revocation and download integrity."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from octop.infra.client_updates.models import CompanionRelease, verify_release
from octop.infra.client_updates.node import ClientUpdateNode
from octop.infra.errors import ErrorCode, OctopError
from tests.unit.client_updates.test_protocol import ORIGIN, companion_packages, publish
from tests.unit.client_updates.test_protocol import company as company


@pytest.fixture
def node(company, monkeypatch, tmp_path):
    catalog, user, trust = company
    envelope, release = publish(company)
    server = catalog.server
    server.paths = SimpleNamespace(root=tmp_path)
    server.services.db = SimpleNamespace(dialect="sqlite")
    server.services.config = SimpleNamespace(
        database=SimpleNamespace(
            driver="sqlite", resolve_sqlite_path=lambda root: Path(root) / "octop.db"
        )
    )
    server.services.agent_repo = SimpleNamespace(list_all=lambda: [])
    registry = SimpleNamespace(
        try_begin_application_update=lambda **kwargs: True,
        end_application_update=lambda: None,
        is_agent_active=lambda agent: False,
    )
    server.app_runtime = SimpleNamespace(agent_registry=registry)
    credentials = {"subject": "a" * 64, "token": "local-test-grant"}
    client = SimpleNamespace(
        authority=ORIGIN,
        authorize=AsyncMock(),
        _state=lambda _: credentials,
        _remote=AsyncMock(
            return_value={"revision": release.revision, "envelope": envelope.model_dump()}
        ),
    )
    monkeypatch.setattr("octop.infra.client_updates.node.client_for", lambda _: client)
    monkeypatch.setattr(
        "octop.infra.client_updates.node.verify_release",
        lambda value, authority, **kwargs: verify_release(value, authority, trust, **kwargs),
    )
    monkeypatch.setenv("OCTOP_DESKTOP_CLIENT_VERSION", "1.0.3b3.post2026111703")
    monkeypatch.setenv("OCTOP_DESKTOP_UPDATER_PROTOCOL", "1")
    monkeypatch.setenv("OCTOP_DESKTOP_PROGRAM_ROOT", str(tmp_path / "program"))
    manager = ClientUpdateNode(server, native_platform="darwin-arm64")
    return SimpleNamespace(
        manager=manager,
        user=user,
        client=client,
        credentials=credentials,
        envelope=envelope,
        release=release,
        server=server,
    )


async def saved_download(node):
    state, _ = await node.manager._fetch(node.user)
    identifier = "a" * 32
    value = {
        "schema_version": 1,
        "id": identifier,
        "owner_user_id": node.user.id,
        "subject": state["subject"],
        "platform": "darwin-arm64",
        "current_version": node.manager.native_version,
        "target_version": node.release.version,
        "revision": node.release.revision,
        "phase": "downloaded",
        "downloaded_bytes": 4,
        "total_bytes": 4,
        "envelope": node.envelope.model_dump(),
        "error_code": None,
    }
    node.manager._write_job(value)
    node.manager._change(node.user.id, {"job_id": identifier})
    return value


async def test_idle_consent_owns_only_its_job(node):
    value = await saved_download(node)
    with pytest.raises(OctopError):
        await node.manager.prepare_install(replace(node.user, id=2), value["id"])
    node.server._client_update_mutations = 1
    with pytest.raises(OctopError) as error:
        await node.manager.prepare_install(node.user, value["id"])
    assert error.value.code == ErrorCode.CLIENT_UPDATE_BUSY
    assert node.manager._job(value["id"])["phase"] == "waiting_idle"
    node.server._client_update_mutations = 0
    result = await node.manager.prepare_install(node.user, value["id"])
    assert result == {"job_id": value["id"]}
    assert node.manager.applying
    assert node.manager._job(value["id"])["expires_at"] > 0
    await node.manager.abort_install(node.user, value["id"])
    assert not node.manager.applying


async def test_explicit_interrupt_reserves_busy_work_but_blocks_new_turns(node):
    from octop.infra.agents.manager import AgentManager

    value = await saved_download(node)
    registry = AgentManager.__new__(AgentManager)
    registry._active_invocations = {"expert": 1}
    registry._invocation_waiters = {}
    registry._runtime_update_holds = {}
    registry._history_backfills = {}
    registry._reclaim_holds = {}
    node.server.app_runtime.agent_registry = registry
    node.manager.busy = AsyncMock(return_value=True)
    with pytest.raises(OctopError):
        await node.manager.prepare_install(node.user, value["id"])
    assert not registry.application_update_pending
    assert await node.manager.prepare_install(node.user, value["id"], interrupt=True) == {
        "job_id": value["id"]
    }
    assert registry.application_update_pending
    with pytest.raises(OctopError):
        await registry._begin_invocation("new-expert")
    # Running work stops at the native handoff, not before package validation.
    assert registry._active_invocations == {"expert": 1}
    await node.manager.abort_install(node.user, value["id"])
    assert not registry.application_update_pending


@pytest.mark.parametrize("reason", ["save", "maintenance", "owner", "revoked"])
async def test_interrupt_does_not_bypass_saves_maintenance_or_authorization(node, reason):
    value = await saved_download(node)
    user = node.user
    if reason == "save":
        node.server._client_update_mutations = 1
    elif reason == "maintenance":
        node.server.app_runtime.agent_registry.try_begin_application_update = lambda **kw: False
    elif reason == "owner":
        user = replace(user, id=user.id + 100)
    else:
        node.client._remote.return_value = {"revision": node.release.revision + 1, "envelope": None}
    with pytest.raises(OctopError):
        await node.manager.prepare_install(user, value["id"], interrupt=True)
    assert not node.manager.applying


async def test_identity_switch_cannot_reuse_previous_consent(node):
    value = await saved_download(node)
    node.credentials["subject"] = "b" * 64
    with pytest.raises(OctopError) as error:
        await node.manager.prepare_install(node.user, value["id"])
    assert error.value.code == ErrorCode.CLIENT_UPDATE_CONFLICT
    assert not node.manager.applying
    assert node.manager._state(node.user.id)["job_id"] is None


async def test_withdrawn_publication_cannot_install_downloaded_bytes(node):
    value = await saved_download(node)
    node.client._remote.return_value = {"revision": node.release.revision + 1, "envelope": None}
    with pytest.raises(OctopError) as error:
        await node.manager.prepare_install(node.user, value["id"])
    assert error.value.code == ErrorCode.CLIENT_UPDATE_CONFLICT
    assert not node.manager.applying


@pytest.mark.parametrize("mode", ["valid", "wrong-hash", "oversized", "unsafe-redirect", "revoked"])
async def test_download_integrity_and_revocation(node, monkeypatch, mode):
    value = await saved_download(node)
    value["phase"] = "downloading"
    node.manager._write_job(value)
    content = b"payload" if mode == "oversized" else b"data"
    original_client = httpx.AsyncClient

    async def request(_):
        if mode == "unsafe-redirect":
            return httpx.Response(302, headers={"location": "https://outside.example/payload"})
        return httpx.Response(200, content=content)

    monkeypatch.setattr(
        "octop.infra.client_updates.node.httpx.AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(request), **kwargs),
    )
    node.manager.report = AsyncMock()
    if mode == "revoked":
        node.client._remote.return_value = {"revision": node.release.revision + 1, "envelope": None}
    expected = hashlib.sha256(b"data" if mode != "wrong-hash" else b"nope").hexdigest()
    url = next(p.url for p in node.release.packages if p.platform == "darwin-arm64")
    await node.manager._download(node.user, value, url, expected)
    directory = node.manager._directory(value["id"])
    assert not (directory / "payload.part").exists()
    assert (directory / "payload.zip").exists() == (mode == "valid")
    assert node.manager._job(value["id"])["phase"] == (
        "downloaded" if mode == "valid" else "failed"
    )


async def test_poll_cannot_replace_current_download_job(node):
    value = await saved_download(node)
    await asyncio.gather(*(node.manager._fetch(node.user) for _ in range(4)))
    assert node.manager._state(node.user.id)["job_id"] == value["id"]


async def test_other_product_publication_does_not_revoke_an_idle_update(node):
    from octop.infra.client_updates.catalog import ClientUpdateCatalog
    from tests.unit.client_updates.test_protocol import stage_companion

    value = await saved_download(node)
    catalog = ClientUpdateCatalog(node.server)
    stage_companion(catalog)
    catalog.publish(node.user, catalog.admin(node.user)["etag"], [], "octop-companion")
    node.client._remote.return_value = catalog.member(node.user, "octop-desktop")
    status = await node.manager.status(node.user, refresh=True)
    assert status["revision"] == value["revision"]
    assert (await node.manager.prepare_install(node.user, value["id"]))["job_id"] == value["id"]


async def test_product_clock_cannot_roll_back_under_a_newer_catalog_clock(node):
    from octop.infra.client_updates.catalog import ClientUpdateCatalog

    catalog = ClientUpdateCatalog(node.server)
    release = node.release.model_copy(update={"revision": 3})
    node.client._remote.return_value = {
        "revision": 4,
        "product_revision": 3,
        "envelope": catalog._sign(release).model_dump(),
    }
    await node.manager._fetch(node.user)
    node.client._remote.return_value = {
        "revision": 5,
        "product_revision": 2,
        "envelope": catalog._sign(release.model_copy(update={"revision": 2})).model_dump(),
    }
    with pytest.raises(OctopError):
        await node.manager._fetch(node.user)


@pytest.mark.parametrize("changed", [False, True])
async def test_legacy_clock_migration_requires_the_same_signed_release(node, changed):
    from octop.infra.client_updates.catalog import ClientUpdateCatalog

    catalog = ClientUpdateCatalog(node.server)
    previous = node.release.model_copy(
        update={"revision": 8, "notes": "changed" if changed else node.release.notes}
    )
    node.manager._change(
        node.user.id, {"revision": 8, "envelope": catalog._sign(previous).model_dump()}
    )
    node.client._remote.return_value = {
        "revision": 9,
        "product_revision": node.release.revision,
        "envelope": node.envelope.model_dump(),
    }
    if changed:
        with pytest.raises(OctopError):
            await node.manager._fetch(node.user)
    else:
        state, release = await node.manager._fetch(node.user)
        assert state["revision"] == 9
        assert state["product_revision"] == node.release.revision
        assert release == node.release


def test_external_database_disables_automatic_replacement(node):
    node.server.services.config.database.driver = "postgresql"
    assert not ClientUpdateNode(node.server, native_platform="darwin-arm64").supported


@pytest.fixture
def shared_runtime(node):
    row = SimpleNamespace(id=17, agent_id="shared-expert", user_id=1)
    node.server.services.agent_repo.list_all = lambda: [row]
    node.server.services.user_repo.list = lambda *, include_disabled=False: [
        SimpleNamespace(id=1),
        *([SimpleNamespace(id=2, disabled=True)] if include_disabled else []),
    ]
    node.server.services.thread_repo = SimpleNamespace(
        list_for_user=lambda uid: [("team-room", "member-room")] if uid == 2 else []
    )
    registry = node.server.app_runtime.agent_registry
    registry.acp_activity_snapshot = AsyncMock(
        return_value={"working_thread_ids": frozenset(), "waiting_thread_ids": frozenset()}
    )
    store = SimpleNamespace(pending_thread_ids=lambda **kwargs: frozenset())
    hub = SimpleNamespace(is_turn_active=lambda tid: False)
    node.server.app_runtime.gateway = SimpleNamespace(
        ws_hub=hub, processor=SimpleNamespace(hitl_coordinator=SimpleNamespace(store=store))
    )
    return SimpleNamespace(node=node, registry=registry, hub=hub, store=store)


async def test_regular_invocations_use_public_agent_id_not_surrogate_primary_key(shared_runtime):
    runtime = shared_runtime
    runtime.registry.is_agent_active = lambda agent_id: agent_id == "shared-expert"
    assert await runtime.node.manager.busy()


@pytest.mark.parametrize("phase", ["working_thread_ids", "waiting_thread_ids"])
async def test_shared_expert_acp_checks_all_users_and_team_threads(shared_runtime, phase):
    runtime = shared_runtime
    runtime.registry.acp_activity_snapshot.return_value = {phase: frozenset({"member-room"})}
    assert await runtime.node.manager.busy()
    runtime.registry.acp_activity_snapshot.assert_awaited_once_with(
        "shared-expert", frozenset({"member-room"})
    )


async def test_team_host_approval_of_another_local_user_blocks_upgrade(shared_runtime):
    runtime = shared_runtime
    runtime.store.pending_thread_ids = lambda *, agent_id, user_id: (
        frozenset({"member-room"}) if user_id == 2 and agent_id == "shared-expert" else frozenset()
    )
    assert await runtime.node.manager.busy()


async def test_idle_shared_expert_does_not_block_upgrade(shared_runtime):
    assert not await shared_runtime.node.manager.busy()


async def test_final_summary_pending_keeps_both_products_busy(shared_runtime, monkeypatch):
    monkeypatch.setattr(
        "octop.infra.client_updates.node.conversation_statuses",
        AsyncMock(return_value={"member-room": {"active": True, "phase": "summarizing"}}),
    )
    assert await shared_runtime.node.manager.busy()


async def test_unknown_acp_state_blocks_upgrade(shared_runtime):
    shared_runtime.registry.acp_activity_snapshot.return_value = None
    assert await shared_runtime.node.manager.busy()


async def test_companion_polls_only_its_signed_product_and_reports_its_own_version(
    node, monkeypatch
):
    from octop.infra.client_updates.catalog import ClientUpdateCatalog

    monkeypatch.setenv("OCTOP_DESKTOP_CLIENT_PRODUCT", "octop-companion")
    monkeypatch.setenv("OCTOP_DESKTOP_CLIENT_VERSION", "0.9.0")
    release = CompanionRelease(
        authority=ORIGIN,
        revision=node.release.revision,
        version="0.10.0",
        tag=node.release.tag,
        source_commit=node.release.source_commit,
        published_at=1,
        packages=companion_packages(),
    )
    envelope = ClientUpdateCatalog(node.server)._sign(release)
    node.client._remote.return_value = {
        "revision": release.revision,
        "envelope": node.envelope.model_dump(),
        "companion_envelope": envelope.model_dump(),
    }
    status = await node.manager.status(node.user, refresh=True)
    assert (
        status["current_version"] == "0.9.0"
        and status["version"] == "0.10.0"
        and status["available"]
    )
    await node.manager.report(node.user)
    report = node.client._remote.call_args.kwargs["body"]
    assert report["product"] == "octop-companion" and report["current_version"] == "0.9.0"
    node.client._remote.return_value = {
        "revision": release.revision + 1,
        "envelope": node.envelope.model_dump(),
        "companion_envelope": None,
    }
    withdrawn = await node.manager.status(node.user, refresh=True)
    assert not withdrawn["available"] and withdrawn["version"] is None


async def test_oss_mirror_preferred_with_range_resume_and_github_fallback(node, monkeypatch):
    from octop.infra.client_updates.github import download_mirror_urls

    value = await saved_download(node)
    value["phase"] = "downloading"
    value["total_bytes"] = 8
    node.manager._write_job(value)
    payload = b"abcdefgh"
    expected = hashlib.sha256(payload).hexdigest()
    gh_url = next(p.url for p in node.release.packages if p.platform == "darwin-arm64")
    oss_urls = download_mirror_urls(node.release.tag, "OctopCustom-update-darwin-arm64.zip")
    assert oss_urls and "octop-custom-dl.oss-cn-shenzhen.aliyuncs.com" in oss_urls[0]

    seen: list[tuple[str, str | None]] = []
    original_client = httpx.AsyncClient

    class FlakyStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield payload[:4]
            raise httpx.ReadTimeout("simulated stall")

    async def handler(request: httpx.Request):
        seen.append((str(request.url), request.headers.get("range")))
        if "oss-cn-shenzhen" in str(request.url):
            if request.headers.get("range") == "bytes=4-":
                return httpx.Response(
                    206,
                    content=payload[4:],
                    headers={"Content-Range": "bytes 4-7/8"},
                )
            return httpx.Response(200, stream=FlakyStream())
        return httpx.Response(200, content=payload)

    monkeypatch.setattr(
        "octop.infra.client_updates.node.httpx.AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    node.manager.report = AsyncMock()
    await node.manager._download(node.user, value, gh_url, expected, mirror_urls=oss_urls)
    assert node.manager._job(value["id"])["phase"] == "downloaded"
    assert len(seen) == 2
    assert seen[0][1] is None and seen[1][1] == "bytes=4-"
    assert all("oss-cn-shenzhen" in url for url, _ in seen)

    # Now verify fallback to GitHub when OSS returns 404
    value2 = await saved_download(node)
    value2["phase"] = "downloading"
    value2["total_bytes"] = 8
    node.manager._write_job(value2)
    seen.clear()

    async def fallback_handler(request: httpx.Request):
        seen.append((str(request.url), request.headers.get("range")))
        if "oss-cn-shenzhen" in str(request.url):
            return httpx.Response(404)
        return httpx.Response(200, content=payload)

    monkeypatch.setattr(
        "octop.infra.client_updates.node.httpx.AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(fallback_handler), **kwargs),
    )
    await node.manager._download(node.user, value2, gh_url, expected, mirror_urls=oss_urls)
    assert node.manager._job(value2["id"])["phase"] == "downloaded"
    assert any("oss-cn-shenzhen" in url for url, _ in seen)
    assert any("github.com" in url for url, _ in seen)


async def test_completed_download_survives_temporary_catalog_outage(node, monkeypatch):
    value = await saved_download(node)
    value["phase"] = "downloading"
    node.manager._write_job(value)

    async def download(_value, _url, partial, **kwargs):
        partial.write_bytes(b"data")
        return 4, hashlib.sha256(b"data").hexdigest()

    monkeypatch.setattr(node.manager, "_download_from_url", download)
    node.manager.report = AsyncMock()
    node.client._remote.side_effect = OctopError.localized(ErrorCode.ENTERPRISE_UNAVAILABLE)
    await node.manager._download(
        node.user, value, "https://example.test", hashlib.sha256(b"data").hexdigest()
    )
    assert node.manager._job(value["id"])["phase"] == "downloaded"
    assert (node.manager._directory(value["id"]) / "payload.zip").read_bytes() == b"data"
    with pytest.raises(OctopError) as error:
        await node.manager.prepare_install(node.user, value["id"])
    assert error.value.code == ErrorCode.ENTERPRISE_UNAVAILABLE
    assert not node.manager.applying
    node.client._remote.side_effect = None
    assert await node.manager.prepare_install(node.user, value["id"]) == {"job_id": value["id"]}


@pytest.mark.parametrize("phase", ["accepted", "cancelled", "failed", "rolled_back"])
async def test_new_release_does_not_display_the_last_job_progress(node, phase):
    value = await saved_download(node)
    value.update(phase=phase, target_version=node.manager.native_version)
    node.manager._write_job(value)
    status = await node.manager.status(node.user)
    assert status["available"] and status["job"] is None
    assert node.manager._job(value["id"])["phase"] == phase


def _seed_cleanup_job(
    manager: ClientUpdateNode,
    identifier: str,
    phase: str,
    *,
    error_code: str | None = None,
    age_seconds: float = 60.0,
    now: float = 1_800_000_000.0,
) -> Path:
    import json
    import os

    directory = manager.root / "jobs" / identifier
    directory.mkdir(parents=True, exist_ok=True)
    job_file = directory / "job.json"
    job_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": identifier,
                "phase": phase,
                "error_code": error_code,
            }
        ),
        encoding="utf-8",
    )
    (directory / "payload.zip").write_bytes(b"zip")
    (directory / "payload.part").write_bytes(b"part")
    (directory / "client-updater").write_bytes(b"bin")
    backup = directory / "backup" / "data"
    backup.mkdir(parents=True, exist_ok=True)
    (backup / "octop.db").write_bytes(b"db")
    mtime = now - age_seconds
    os.utime(job_file, (mtime, mtime))
    return directory


def test_cleanup_jobs_trims_accepted_prunes_old_and_skips_active_and_non_terminal(
    node, monkeypatch
):
    import json

    now = 1_800_000_000.0
    live_pid = 424242
    monkeypatch.setattr(
        "octop.infra.client_updates.node._process_alive", lambda pid: pid == live_pid
    )
    active_id = "1" * 32
    newest_terminal_id = "2" * 32
    older_terminal_id = "3" * 32
    expired_terminal_id = "4" * 32
    waiting_id = "5" * 32
    recovery_id = "6" * 32

    active_dir = _seed_cleanup_job(
        node.manager, active_id, "accepted", age_seconds=9 * 86400, now=now
    )
    newest_dir = _seed_cleanup_job(
        node.manager, newest_terminal_id, "accepted", age_seconds=600, now=now
    )
    older_dir = _seed_cleanup_job(
        node.manager, older_terminal_id, "rolled_back", age_seconds=3600, now=now
    )
    expired_dir = _seed_cleanup_job(
        node.manager, expired_terminal_id, "cancelled", age_seconds=10 * 86400, now=now
    )
    waiting_dir = _seed_cleanup_job(
        node.manager, waiting_id, "waiting_idle", age_seconds=12 * 86400, now=now
    )
    recovery_dir = _seed_cleanup_job(
        node.manager,
        recovery_id,
        "failed",
        error_code="CLIENT_UPDATE_RECOVERY_REQUIRED",
        age_seconds=12 * 86400,
        now=now,
    )
    (node.manager.root / "active.json").write_text(
        json.dumps({"job_id": active_id, "helper_pid": live_pid}),
        encoding="utf-8",
    )

    report = node.manager.cleanup_jobs(now=now)
    assert report == {"trimmed": 1, "removed": 2, "errors": 0}
    # Active job with live helper is completely untouched.
    assert (active_dir / "payload.zip").exists()
    assert (active_dir / "backup" / "data" / "octop.db").exists()
    # Newest terminal job keeps job.json and drops payload.zip / backup / helper.
    assert (newest_dir / "job.json").exists()
    assert not (newest_dir / "payload.zip").exists()
    assert not (newest_dir / "backup").exists()
    assert not (newest_dir / "client-updater").exists()
    # Excess older and >7d terminal jobs are completely deleted.
    assert not older_dir.exists()
    assert not expired_dir.exists()
    # Non-terminal and recovery-required jobs are strictly untouched.
    assert (waiting_dir / "payload.zip").exists()
    assert (recovery_dir / "backup" / "data" / "octop.db").exists()


async def test_download_runs_cleanup_before_starting_new_job_and_ignores_cleanup_errors(
    node, monkeypatch
):
    import json
    import os

    now = 1_800_000_000.0
    monkeypatch.setattr("octop.infra.client_updates.node.time.time", lambda: now)
    monkeypatch.setattr("octop.infra.client_updates.node._process_alive", lambda _: False)
    active_id = "a" * 32
    old_id = "b" * 32
    active_dir = _seed_cleanup_job(node.manager, active_id, "accepted", age_seconds=300, now=now)
    old_dir = _seed_cleanup_job(node.manager, old_id, "accepted", age_seconds=3600, now=now)
    (node.manager.root / "active.json").write_text(
        json.dumps({"job_id": active_id, "helper_pid": 99999}),
        encoding="utf-8",
    )

    async def noop_download(*args, **kwargs):
        return None

    monkeypatch.setattr(node.manager, "_download", noop_download)
    status = await node.manager.download(node.user)
    assert status["job"] is not None
    # Active accepted job was trimmed (job.json kept) and older accepted job was deleted.
    assert (active_dir / "job.json").exists()
    assert not (active_dir / "payload.zip").exists()
    assert not (active_dir / "backup").exists()
    assert not old_dir.exists()
    await asyncio.gather(*node.manager._downloads.values())

    # Permission error during cleanup must not block cleanup_jobs or a subsequent download.
    if os.name != "nt" and os.geteuid() != 0:
        stale_dir = _seed_cleanup_job(
            node.manager, "c" * 32, "cancelled", age_seconds=10 * 86400, now=now
        )
        jobs_dir = node.manager.root / "jobs"
        os.chmod(jobs_dir, 0o500)
        try:
            err_report = node.manager.cleanup_jobs(now=now)
            assert err_report["errors"] >= 1
            assert stale_dir.exists()
        finally:
            os.chmod(jobs_dir, 0o700)


async def test_pending_accepted_transition_triggers_cleanup_without_blocking_resume(
    node, monkeypatch
):
    import json

    now = 1_800_000_000.0
    monkeypatch.setattr("octop.infra.client_updates.node.time.time", lambda: now)
    monkeypatch.setattr("octop.infra.client_updates.node._process_alive", lambda _: False)
    pending_id = "d" * 32
    old_id = "e" * 32
    pending_dir = _seed_cleanup_job(node.manager, pending_id, "accepted", age_seconds=10, now=now)
    old_dir = _seed_cleanup_job(node.manager, old_id, "accepted", age_seconds=3600, now=now)
    (node.manager.root / "active.json").write_text(
        json.dumps({"job_id": pending_id, "helper_pid": 99999}),
        encoding="utf-8",
    )
    monkeypatch.setenv("OCTOP_CLIENT_UPDATE_PENDING", pending_id)
    node.manager._pending = True
    resumed = asyncio.Event()

    async def resume() -> None:
        resumed.set()

    node.server.resume_after_client_update = resume
    monkeypatch.delenv("OCTOP_DESKTOP_PROGRAM_ROOT", raising=False)
    task = asyncio.create_task(node.manager._run())
    try:
        await asyncio.wait_for(resumed.wait(), timeout=2.0)
        # Allow cleanup_jobs call right after resume_after_client_update to complete.
        for _ in range(20):
            if not old_dir.exists() and not (pending_dir / "payload.zip").exists():
                break
            await asyncio.sleep(0.05)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not node.manager.pending_activation()
    assert (pending_dir / "job.json").exists()
    assert not (pending_dir / "payload.zip").exists()
    assert not (pending_dir / "backup").exists()
    assert not old_dir.exists()
