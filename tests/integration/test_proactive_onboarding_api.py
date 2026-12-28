from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from octop_gateway.channels.feishu import FeishuChannel

from octop.api.routers import proactive_onboarding as router_module
from octop.infra.auth.enterprise import PROACTIVE_CENTER_PATH, center_for, record_company_identity
from octop.infra.auth.sso.crypto import encrypt_secret
from octop.infra.briefs.personal_feishu import (
    PERSONAL_FEISHU_SOURCES,
    PersonalFeishuCollector,
    PersonalFeishuDigest,
    SourceFetchStatus,
)
from octop.infra.connectors import service as connector_service
from octop.infra.connectors.gateway.feishu_user_auth import PERSONAL_FEISHU_MIN_SCOPES
from octop.infra.connectors.service import ConnectorService, ManagedFeishuIdentityMismatch
from octop.infra.proactive import onboarding
from tests.support.app import octop_client, write_octop_config
from tests.support.auth import auth_header, bootstrap_admin, seed_openai_provider

AUTHORITY = "https://company.example"
PILOT = [str(i) * 64 for i in range(1, 5)]
TOKEN = "internal-test-token-only-" + "x" * 18
BIND_SECRET = "mock-feishu-secret-no-network"
APP = "cli_0123456789abcdef"
ENDPOINT = "/api/internal/proactive/onboarding"
DESKTOP_ENDPOINT = "/api/briefs/proactive/onboarding"


def headers(subject: str = PILOT[0], union: str = "on_owner") -> dict[str, str]:
    return {
        "X-Octop-Proactive-Token": TOKEN,
        "X-Octop-Proactive-Subject": subject,
        "X-Octop-Proactive-Tenant": "tenant",
        "X-Octop-Proactive-Union": union,
    }


@pytest.fixture
async def pilot_server(tmp_octop_home: Path, monkeypatch: pytest.MonkeyPatch, request):
    mode = getattr(request, "param", "cloud")
    monkeypatch.setenv("OCTOP_HOME", str(tmp_octop_home))
    monkeypatch.setenv("OCTOP_DESKTOP", "1")
    if mode == "cloud":
        token_file = tmp_octop_home / "pilot-token"
        token_file.write_text(TOKEN)
        write_octop_config(
            tmp_octop_home,
            proactive_pilot_mode=True,
            proactive_onboarding_enabled=True,
            proactive_authority=AUTHORITY,
            proactive_allowlist=dict(zip(PILOT, ("08:30", "08:32", "08:34", "08:36"), strict=True)),
            proactive_internal_token_file=str(token_file),
        )
    if mode == "enterprise_local":
        remote = AsyncMock(return_value=dict(onboarding.PILOT_STATUS_OFF))
        monkeypatch.setattr(
            router_module, "client_for", lambda srv: SimpleNamespace(proactive_request=remote)
        )
    probe = AsyncMock()
    monkeypatch.setattr(onboarding.ProactiveOnboarding, "_probe_credentials", probe)

    async def start(channel: FeishuChannel) -> None:
        channel._running = True
        channel._main_loop = asyncio.get_running_loop()
        channel._mark_onboarding_connected()
        channel._ensure_proactive_card_workers()

    monkeypatch.setattr(FeishuChannel, "start", start)
    send = AsyncMock(return_value="om_welcome")
    monkeypatch.setattr(FeishuChannel, "send_onboarding_card", send)
    async with octop_client(tmp_octop_home) as (client, srv):
        await bootstrap_admin(client, tmp_octop_home)
        auth = await auth_header(client)
        await seed_openai_provider(client, auth)
        yield client, srv, auth, send, probe


@pytest.mark.asyncio
async def test_21_other_members_are_quiet_and_cannot_write(pilot_server) -> None:
    client, srv, _, send, probe = pilot_server
    runtime = srv.app_runtime
    briefs = runtime.daily_brief_service
    advisor = runtime.proactive_advisor
    for i in range(21):
        subject = f"{i + 100:064x}"
        member_headers = headers(subject)
        result = await client.get(ENDPOINT, headers=member_headers)
        assert result.json() == {"eligible": False, "auto_prompt": False}
        for endpoint, body in (
            ("/bind", {"app_id": APP, "app_secret": BIND_SECRET}),
            ("/reminder", {"mode": "snooze"}),
            ("/oauth/start", None),
            ("/welcome", None),
        ):
            rejected = await client.post(ENDPOINT + endpoint, headers=member_headers, json=body)
            assert rejected.status_code == 403
            assert subject not in rejected.text and BIND_SECRET not in rejected.text
        uid = srv.services.user_repo.create(username=f"not-pilot-{i}", role="user")
        aid = f"outside-{i}"
        srv.services.agent_repo.create(agent_id=aid, user_id=uid, name=aid)
        srv.services.repos.user_brief_repo.upsert_preference(
            user_id=uid,
            agent_id=aid,
            preferences={"brief_hub_mode": True},
            daily_brief_enabled=True,
            delivery_channel="feishu",
        )
        request = await briefs.run_for_user_agent(user_id=uid, agent_id=aid)
        assert request.status == "pilot_disabled"
    assert advisor._scoped_hubs() == []
    assert await briefs.run_due_briefs(now_utc=datetime(2026, 12, 28, 0, 30, tzinfo=UTC)) == []
    assert await briefs.push_suggestion_cards(now_utc=datetime(2026, 12, 28, 2, tzinfo=UTC)) == 0
    assert (
        await client.get(ENDPOINT, headers={"X-Octop-Proactive-Subject": PILOT[0]})
    ).status_code == 403
    probe.assert_not_awaited()
    send.assert_not_awaited()


def dm(channel: FeishuChannel, message_id: str, open_id: str, union_id: str) -> None:
    channel._on_message_event(
        SimpleNamespace(
            header=SimpleNamespace(app_id=APP, create_time=""),
            event=SimpleNamespace(
                sender=SimpleNamespace(
                    sender_type="user",
                    tenant_key="tenant",
                    sender_id=SimpleNamespace(union_id=union_id, open_id=open_id),
                ),
                message=SimpleNamespace(
                    message_id=message_id, message_type="text", chat_type="p2p"
                ),
            ),
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("pilot_server", ["cloud", "local", "enterprise_local"], indirect=True)
async def test_binding_device_authorization_and_one_welcome(pilot_server, monkeypatch) -> None:
    client, srv, auth, send, probe = pilot_server
    local = not srv.services.config.proactive_pilot_mode
    mode = "local" if local else "cloud"
    endpoint = DESKTOP_ENDPOINT if local else ENDPOINT
    actor_headers = {**auth, "X-Octop-Onboarding-Mode": mode} if local else headers()
    uid = srv.services.user_repo.get_by_username("admin").id if local else None
    actor = (
        onboarding.PilotIdentity.local(uid)
        if local
        else onboarding.PilotIdentity(AUTHORITY, PILOT[0], "tenant", "on_owner")
    )
    initial = (await client.get(endpoint, headers=actor_headers)).json()
    assert initial["eligible"] and initial["auto_prompt"] and initial["mode"] == mode
    assert initial["permissions"] == onboarding.permission_manifest()
    assert initial["push_time"] == "08:30"
    assert srv.services.repos.proactive_onboarding_repo.get(actor.authority, actor.subject) is None
    base = {"app_id": APP, "app_secret": BIND_SECRET}
    public_app = await client.post(
        endpoint + "/bind",
        headers=actor_headers,
        json={
            **base,
            "app_id": onboarding.PUBLIC_MEETING_APP,
        },
    )
    assert public_app.status_code == 403
    malformed = await client.post(
        endpoint + "/bind", headers=actor_headers, json={**base, "user_id": 6}
    )
    assert malformed.status_code == 400
    assert BIND_SECRET not in malformed.text
    result = await client.post(endpoint + "/bind", headers=actor_headers, json=base)
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "channel_bound"
    assert result.json()["ws_connected"] is True
    assert BIND_SECRET not in result.text
    assert result.headers["cache-control"] == "no-store"
    if not local:
        other = await client.post(
            endpoint + "/bind", headers=headers(PILOT[1], "on_other"), json=base
        )
        assert other.status_code == 409
    probe.assert_awaited_once_with(APP, BIND_SECRET)

    repos = srv.services.repos
    entry = repos.proactive_onboarding_repo.get(actor.authority, actor.subject)
    if local:
        assert entry["user_id"] == uid and not entry["union_id"]
    uid, cid, aid = entry["user_id"], entry["channel_id"], entry["hub_agent_id"]
    stored = repos.channel_repo.get(cid)
    assert "app_secret" not in json.loads(stored.config_json)
    assert (
        BIND_SECRET.encode() not in repos.connector_repo.get(entry["connector_id"]).credential_blob
    )
    detail = await client.get(
        f"/api/agents/{aid}/channels/{cid}", headers={**auth}, params={"as_user": uid}
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["config"] == {"app_id": APP}

    gateway = srv.app_runtime.gateway
    channel = gateway._channel_manager.get_channel(cid)
    if not local:
        dm(channel, "wrong", "ou_wrong", "on_other")
        assert repos.proactive_onboarding_repo.by_channel(cid)["dm_verified_at"] is None
    dm(channel, "owner", "ou_owner", "on_owner")
    if local:
        dm(channel, "wrong", "ou_wrong", "on_other")
    verified = repos.proactive_onboarding_repo.by_channel(cid)
    assert verified["status"] == "events_verified"
    assert verified["union_id"] == "on_owner" and verified["open_id"] == "ou_owner"
    assert srv.app_runtime.proactive_advisor._scoped_hubs() == []

    start = AsyncMock(
        return_value={
            "verification_url": "https://accounts.feishu.cn/device",
            "device_code": "never-return-this-device-code",
            "user_code": "DEMO-0000",
            "expires_in": 600,
        }
    )
    release = asyncio.Event()
    oauth_identity = {"open_id": "ou_owner", "union_id": "on_owner"}

    async def complete(*args, **kwargs):
        assert kwargs["check_search_docs"] is False
        await release.wait()
        if oauth_identity != {"open_id": "ou_owner", "union_id": "on_owner"}:
            raise ManagedFeishuIdentityMismatch()

    monkeypatch.setattr(ConnectorService, "start_feishu_user_auth_for_instance", start)
    monkeypatch.setattr(ConnectorService, "complete_feishu_user_auth_for_instance", complete)
    monkeypatch.setattr(
        PersonalFeishuCollector,
        "collect",
        AsyncMock(
            return_value=PersonalFeishuDigest(
                user_id=uid,
                biz_date="2026-12-28",
                timezone="Asia/Shanghai",
                collected_at="",
                requested_sources=PERSONAL_FEISHU_SOURCES,
                auth_ok=True,
                source_statuses=tuple(
                    SourceFetchStatus(source, True) for source in PERSONAL_FEISHU_SOURCES
                ),
            )
        ),
    )
    if local:
        oauth_identity.update(open_id="ou_wrong", union_id="on_wrong")
        wrong = await client.post(endpoint + "/oauth/start", headers=actor_headers)
        release.set()
        await onboarding.onboarding_for(srv)._attempts[actor.subject].task
        wrong_poll = endpoint + "/oauth/status/" + wrong.json()["attempt_id"]
        assert (await client.get(wrong_poll, headers=actor_headers)).json()["status"] == (
            "identity_mismatch"
        )
        assert repos.proactive_onboarding_repo.by_channel(cid)["status"] == "channel_bound"
        send.assert_not_awaited()
        oauth_identity.update(open_id="ou_owner", union_id="on_owner")
        dm(channel, "owner-retry", "ou_owner", "on_owner")
        release.clear()
        start.reset_mock()
    responses = await asyncio.gather(
        *[client.post(endpoint + "/oauth/start", headers=actor_headers) for _ in range(2)]
    )
    assert all(r.status_code == 200 for r in responses)
    started = responses[0].json()
    assert started == responses[1].json()
    assert started["user_code"] == "DEMO-0000"
    assert "never-return-this-device-code" not in responses[0].text
    start.assert_awaited_once_with(
        entry["connector_id"], uid, domains=[], scopes=list(PERSONAL_FEISHU_MIN_SCOPES)
    )
    poll_path = endpoint + "/oauth/status/" + started["attempt_id"]
    if not local:
        assert (
            await client.get(poll_path, headers=headers(PILOT[1], "on_other"))
        ).status_code == 404
    release.set()
    await onboarding.onboarding_for(srv)._attempts[actor.subject].task
    for _ in range(2):
        receipt = await client.post(endpoint + "/welcome", headers=actor_headers)
        assert receipt.json()["welcome_sent"] is True
    send.assert_awaited_once()
    recipient, card = send.await_args.args
    assert recipient == "ou_owner"
    assert len(json.dumps(card, ensure_ascii=False).encode()) <= 24_000
    assert card["config"]["update_multi"] and not card["config"]["enable_forward"]
    value = card["elements"][-1]["actions"][0]["value"]
    assert value["action"] == "proactive_onboarding_confirm"
    assert srv.app_runtime.proactive_advisor._scoped_hubs() == []
    assert repos.user_brief_repo.get_preference(uid, aid).preferences[
        "personal_feishu_sources"
    ] == list(PERSONAL_FEISHU_SOURCES)
    briefs = srv.app_runtime.daily_brief_service
    catchup = datetime(2026, 12, 28, 2, 29, tzinfo=UTC)
    assert await briefs.run_due_briefs(now_utc=catchup) == []

    advisor = srv.app_runtime.proactive_advisor
    callback = {
        **value,
        "channel_id": cid,
        "open_message_id": "om_welcome",
        "operator_open_id": "ou_wrong",
        "operator_union_id": "on_wrong",
    }
    assert advisor.handle_feishu_card_action(callback)["status"] == "rejected"
    callback.update(operator_open_id="ou_owner", operator_union_id="on_owner")
    response = advisor.handle_feishu_card_action(callback)
    assert response["status"] == "accepted"
    assert response["card"]["data"]["header"]["template"] == "green"
    assert (await client.get(poll_path, headers=actor_headers)).json()["status"] == "ready"
    assert len(advisor._scoped_hubs()) == 1
    assert repos.user_brief_repo.latest_push_log(uid, aid) is None
    if local:
        assert repos.proactive_onboarding_repo.by_channel(cid)["enabled"] == 1
        send_brief = AsyncMock(return_value={"code": 0})
        monkeypatch.setattr("octop.infra.briefs.runner.send_feishu_card", send_brief)
        assert await briefs.run_due_briefs(now_utc=catchup.replace(minute=31)) == []
        pause = await client.post(
            endpoint + "/reminder", headers=actor_headers, json={"mode": "pause"}
        )
        assert pause.json()["status"] == "paused"
        assert advisor._scoped_hubs() == []
        assert await briefs.run_due_briefs(now_utc=catchup) == []
        send_brief.assert_not_awaited()
        resume = await client.post(
            endpoint + "/reminder", headers=actor_headers, json={"mode": "resume"}
        )
        assert resume.json()["status"] == "ready"
        scan = AsyncMock()
        monkeypatch.setattr(advisor, "scan_hub", scan)
        scan_time = int(datetime(2026, 12, 28, 3, uid % 15, tzinfo=UTC).timestamp())
        await advisor.tick(now=scan_time)
        assert scan.await_args.args[0].agent_id == aid
        delivered = await briefs.run_due_briefs(now_utc=catchup, use_live_agent=False)
        assert [result.delivered for result in delivered] == [True]
        assert send_brief.await_args.args[1] == cid
        assert send_brief.await_args.args[2].receive_id == "ou_owner"
        enterprise = router_module.client_for(srv)
        if enterprise is not None:
            assert enterprise.proactive_request.await_args_list
            assert all(
                call.args == (uid, "GET", "", None)
                for call in enterprise.proactive_request.await_args_list
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("pilot_server", ["local"], indirect=True)
async def test_managed_feishu_connector_patch_and_reauth(pilot_server, monkeypatch) -> None:
    client, srv, auth, _, _ = pilot_server
    uid = srv.services.user_repo.get_by_username("admin").id
    repos = srv.services.repos
    bound = await client.post(
        DESKTOP_ENDPOINT + "/bind",
        headers=auth,
        json={"app_id": APP, "app_secret": BIND_SECRET},
    )
    assert bound.status_code == 200
    row = repos.proactive_onboarding_repo.by_user(uid)
    instance_id = row["connector_id"]
    url = f"/api/connector-instances/{instance_id}"
    zh_auth = {**auth, "Accept-Language": "zh"}
    connectors = onboarding.onboarding_for(srv)._connectors()
    initial = connectors.decrypt(instance_id)
    for patch in (
        {"credentials": {"app_secret": "replacement"}},
        {"credentials": {}},
        {"shared": True},
        {"visibility": "groups", "group_ids": ["team"]},
    ):
        response = await client.patch(
            url, headers=zh_auth, json={**patch, "display_name": "Unapplied name"}
        )
        assert response.status_code == 403
        assert "个人飞书主动提醒" in response.json()["error"]["details"]["reason"]
        assert repos.connector_repo.get(instance_id).display_name != "Unapplied name"
        assert connectors.decrypt(instance_id) == initial
    renamed = await client.patch(url, headers=auth, json={"display_name": "New name"})
    assert renamed.status_code == 200
    assert connectors.decrypt(instance_id)["user_auth_scopes"] == list(PERSONAL_FEISHU_MIN_SCOPES)

    # Simulate credentials saved before the fix, with the scope fields missing.
    initial.pop("user_auth_scopes")
    initial.pop("user_auth_domains")
    connectors.encrypt_and_store(instance_id=instance_id, payload=initial)
    old_key = initial["cli_config_key"]
    live_dir = connectors.feishu_cli_config_dir(old_key)
    live_marker = live_dir / "live-profile"
    live_marker.touch()
    channel = srv.app_runtime.gateway._channel_manager.get_channel(row["channel_id"])
    dm(channel, "owner", "ou_owner", "on_owner")
    start = Mock(
        return_value={
            "device_code": "mock-managed-device-code",
            "verification_url": "https://accounts.feishu.cn/device",
            "expires_in": 600,
        }
    )
    complete = Mock(return_value={"ok": True})
    identity = Mock(
        side_effect=[
            {"open_id": "ou_other", "union_id": "on_owner"},
            {"open_id": "ou_owner", "union_id": "on_other"},
            {"open_id": "ou_owner", "union_id": "on_owner", "tenant_key": "tenant"},
        ]
    )
    monkeypatch.setattr(connector_service, "start_user_device_login", start)
    monkeypatch.setattr(connector_service, "complete_user_device_login", complete)
    monkeypatch.setattr(connector_service, "verify_personal_user_grant", identity)
    ordinary_auth = "/api/connectors/feishu-cli/user-auth"
    ordinary_credentials = {"app_id": APP, "app_secret": BIND_SECRET}
    ordinary_start = await client.post(
        ordinary_auth + "/start", headers=auth, json=ordinary_credentials
    )
    assert ordinary_start.status_code == 403
    ordinary_complete = await client.post(
        ordinary_auth + "/complete",
        headers=auth,
        json={
            **ordinary_credentials,
            "cli_config_key": "unclaimed-config",
            "device_code": "other-device-code",
        },
    )
    assert ordinary_complete.status_code == 403
    start.assert_not_called()
    complete.assert_not_called()
    for attempt in range(3):
        started = await client.post(
            url + "/feishu-user-auth/start",
            headers=auth,
            json={"domains": ["all"], "scopes": ["search:docs:read"]},
        )
        assert started.status_code == 200
        assert started.json()["cli_config_key"] == old_key
        pending_dir = start.call_args.kwargs["config_dir"]
        assert pending_dir != live_dir
        assert start.call_args.kwargs["domains"] == []
        assert start.call_args.kwargs["scopes"] == list(PERSONAL_FEISHU_MIN_SCOPES)
        complete_args = {"cli_config_key": old_key, "check_search_docs": True}
        wrong_code = await client.post(
            url + "/feishu-user-auth/complete",
            headers=auth,
            json={**complete_args, "device_code": "other-device-code"},
        )
        assert wrong_code.status_code == 403
        assert complete.call_count == attempt
        finished = await client.post(
            url + "/feishu-user-auth/complete",
            headers=zh_auth,
            json={**complete_args, "device_code": started.json()["device_code"]},
        )
        assert complete.call_args.kwargs["check_search_docs"] is False
        assert complete.call_args.kwargs["config_dir"] == pending_dir
        assert identity.call_args.kwargs["config_dir"] == pending_dir
        if attempt < 2:
            assert finished.status_code == 403
            assert "已绑定账号" in finished.json()["error"]["details"]["reason"]
            assert live_marker.exists() and not pending_dir.exists()
            assert connectors.decrypt(instance_id) == initial
        else:
            assert finished.status_code == 200
            saved = connectors.decrypt(instance_id)
            assert saved["cli_config_key"] == finished.json()["cli_config_key"] == pending_dir.name
            assert saved["default_as"] == "user"
            assert saved["user_auth_domains"] == []
            assert saved["user_auth_scopes"] == list(PERSONAL_FEISHU_MIN_SCOPES)


@pytest.mark.asyncio
@pytest.mark.parametrize("pilot_server", ["cloud", "local"], indirect=True)
async def test_snooze_dismiss_and_resume(pilot_server) -> None:
    client, srv, auth, _, _ = pilot_server
    cloud = srv.services.config.proactive_pilot_mode
    endpoint = ENDPOINT if cloud else DESKTOP_ENDPOINT
    actor_headers = headers() if cloud else auth
    for mode, visible in (("snooze", False), ("dismiss", False), ("resume", True)):
        result = await client.post(
            endpoint + "/reminder", headers=actor_headers, json={"mode": mode}
        )
        assert result.status_code == 200
        assert result.json()["auto_prompt"] is visible


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["cloud", "local"])
async def test_existing_local_private_hub_is_quiet(
    tmp_octop_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    monkeypatch.setenv("OCTOP_DESKTOP", "1")
    if mode == "cloud":
        remote = AsyncMock(
            return_value={"eligible": True, "auto_prompt": True, "status": "not_started"}
        )
        monkeypatch.setattr(
            router_module, "client_for", lambda srv: SimpleNamespace(proactive_request=remote)
        )
    async with octop_client(tmp_octop_home) as (client, srv):
        await bootstrap_admin(client, tmp_octop_home)
        auth = await auth_header(client)
        user = srv.services.user_repo.list()[0]
        repos = srv.services.repos
        repos.agent_repo.create(agent_id="private-hub", user_id=user.id, name="Private Hub")
        repos.connector_repo.create(
            instance_id="private-connector",
            user_id=user.id,
            kind="feishu-cli",
            mcp_server_name="private-connector",
            display_name="Private connection",
        )
        repos.connector_repo.upsert_credentials(
            instance_id="private-connector",
            blob=b"test-opaque-only",
            expires_at=None,
        )
        repos.channel_repo.create(
            channel_id="private-feishu",
            agent_id="private-hub",
            user_id=user.id,
            kind="feishu",
            name="private-feishu",
            config_json=json.dumps({"app_id": onboarding.EXISTING_PRIVATE_APP}),
        )
        repos.user_brief_repo.upsert_preference(
            user_id=user.id,
            agent_id="private-hub",
            daily_brief_enabled=True,
            preferences={
                "brief_hub_mode": True,
                "personal_feishu_connector_id": "private-connector",
                "personal_feishu_sources": list(PERSONAL_FEISHU_SOURCES),
            },
        )
        result = await client.get(DESKTOP_ENDPOINT, headers=auth)
        assert result.status_code == 200
        data = result.json()
        assert data["eligible"] and data["mode"] == mode and not data["auto_prompt"]
        assert data["status"] == "already_onboarded_local"
        assert bool(data.get("local_migration_available")) == (mode == "cloud")
        assert repos.proactive_onboarding_repo.by_user(user.id) is None
        if mode == "local":
            for action, status in (("pause", "paused"), ("resume", "already_onboarded_local")):
                reminder = await client.post(
                    DESKTOP_ENDPOINT + "/reminder", headers=auth, json={"mode": action}
                )
                assert reminder.json()["status"] == status
                assert reminder.json()["auto_prompt"] is False
            assert repos.proactive_onboarding_repo.by_user(user.id)["app_id"] is None


@pytest.mark.asyncio
async def test_desktop_cloud_writes_require_matching_mode(tmp_octop_home, monkeypatch) -> None:
    monkeypatch.setenv("OCTOP_DESKTOP", "1")
    remote = AsyncMock(
        side_effect=lambda *_: {"eligible": True, "auto_prompt": True, "status": "not_started"}
    )
    monkeypatch.setattr(
        router_module, "client_for", lambda srv: SimpleNamespace(proactive_request=remote)
    )
    async with octop_client(tmp_octop_home) as (client, srv):
        await bootstrap_admin(client, tmp_octop_home)
        auth = await auth_header(client)
        uid = srv.services.user_repo.get_by_username("admin").id
        endpoint = DESKTOP_ENDPOINT + "/bind"
        body = {"app_id": APP, "app_secret": BIND_SECRET}
        response = await client.post(
            endpoint, headers={**auth, "X-Octop-Onboarding-Mode": "local"}, json=body
        )
        assert response.status_code == 403
        remote.assert_awaited_once_with(uid, "GET", "", None)
        response = await client.post(
            endpoint, headers={**auth, "X-Octop-Onboarding-Mode": "cloud"}, json=body
        )
        assert response.json()["mode"] == "cloud"
        remote.assert_awaited_with(uid, "POST", "/bind", body)
        assert srv.services.repos.proactive_onboarding_repo.by_user(uid) is None


@pytest.mark.asyncio
async def test_center_forwards_only_verified_member_identity(
    tmp_octop_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token_file = tmp_octop_home / "pilot-token"
    token_file.write_text(TOKEN)
    company_app = "company-app"
    owner_union_ids = [f"on_verified{i}" for i in range(4)]
    owner_subjects = [
        hashlib.sha256(f"{company_app}:{union_id}".encode()).hexdigest()
        for union_id in owner_union_ids
    ]
    owner_subject = owner_subjects[0]
    write_octop_config(
        tmp_octop_home,
        enterprise_center_enabled=True,
        proactive_onboarding_enabled=True,
        proactive_authority=AUTHORITY,
        proactive_allowlist=dict(
            zip(owner_subjects, ("08:30", "08:32", "08:34", "08:36"), strict=True)
        ),
        proactive_internal_token_file=str(token_file),
    )
    delegated = []

    def node_request(request: httpx.Request) -> httpx.Response:
        delegated.append(request)
        return httpx.Response(200, json={"eligible": True, "auto_prompt": True})

    async with octop_client(tmp_octop_home) as (client, srv):
        await bootstrap_admin(client, tmp_octop_home)
        services = srv.services
        provider = services.sso_repo.upsert_by_kind(
            "feishu",
            enabled=True,
            display_name="Company",
            issuer="",
            client_id=company_app,
            client_secret_enc=encrypt_secret(services.secret_repo, "test-app-secret"),
            scopes="",
            dashboard_origin=None,
        )
        services.settings_repo.set("enterprise.tenant_key", "tenant")
        center = center_for(srv)

        async def pair(union_id: str) -> str:
            user = await srv.user_manager.resolve_or_create_sso_user(
                provider_id=provider.id, subject=union_id, claims={"name": union_id}
            )
            record_company_identity(services, user.id, company_app, union_id, "tenant")
            device = await center.begin("Desktop", "test-network")
            await center.approve(user, device["user_code"])
            result = await center.exchange(device["pairing_secret"], "test-network")
            token = result["access_token"]
            assert token.startswith("octop_mobile_")
            return token

        pilot_grants = [await pair(union_id) for union_id in owner_union_ids]
        original_client = httpx.AsyncClient

        def fake_async_client(**kwargs):
            return original_client(transport=httpx.MockTransport(node_request), **kwargs)

        monkeypatch.setattr(router_module.httpx, "AsyncClient", fake_async_client)
        endpoint = AUTHORITY + PROACTIVE_CENTER_PATH
        for i in range(21):
            outside_grant = await pair(f"on_outside{i}")
            outside_headers = {**headers(owner_subject), "Authorization": f"Bearer {outside_grant}"}
            result = await client.get(endpoint, headers=outside_headers)
            assert result.status_code == 200
            assert result.json() == {"eligible": False, "auto_prompt": False}
            denied = await client.post(
                endpoint + "/reminder", headers=outside_headers, json={"mode": "snooze"}
            )
            assert denied.status_code == 403
        assert not delegated

        pilot_headers = {**headers("9" * 64), "Authorization": f"Bearer {pilot_grants[0]}"}
        attempt_path = "/oauth/status/" + "A" * 26
        allowed = [
            ("GET", "", None),
            ("GET", attempt_path, None),
            ("POST", "/bind", {"app_id": APP, "app_secret": BIND_SECRET}),
            ("POST", "/reminder", {"mode": "snooze"}),
            ("POST", "/oauth/start", None),
            ("POST", "/welcome", None),
        ]
        for method, suffix, body in allowed:
            response = await client.request(
                method, endpoint + suffix, headers=pilot_headers, json=body
            )
            assert response.status_code == 200, (method, suffix, response.text)
            assert response.json()["eligible"] is True
        assert [(request.method, request.url.path) for request in delegated] == [
            (method, ENDPOINT + suffix) for method, suffix, _ in allowed
        ]
        for target in delegated:
            assert target.url.host == "127.0.0.1"
            assert target.url.port == 18288
            assert target.headers["X-Octop-Proactive-Subject"] == owner_subject
            assert target.headers["X-Octop-Proactive-Union"] == owner_union_ids[0]
            assert target.headers["X-Octop-Proactive-Token"] == TOKEN
            assert "Authorization" not in target.headers

        for method, path in [
            ("GET", PROACTIVE_CENTER_PATH + "/bind"),
            ("GET", PROACTIVE_CENTER_PATH + attempt_path + "/extra"),
            ("POST", PROACTIVE_CENTER_PATH + attempt_path),
            ("POST", PROACTIVE_CENTER_PATH),
            ("POST", PROACTIVE_CENTER_PATH + "/welcome/extra"),
            ("GET", ENDPOINT),
            ("GET", "/api/briefs/proactive/onboarding"),
            ("GET", "/api/users"),
        ]:
            response = await client.request(method, AUTHORITY + path, headers=pilot_headers)
            assert response.status_code == 403, (method, path, response.text)
            assert response.json()["error"]["code"] == "FORBIDDEN"
        assert len(delegated) == len(allowed)
        for grant, subject, union_id in zip(
            pilot_grants[1:], owner_subjects[1:], owner_union_ids[1:], strict=True
        ):
            response = await client.get(endpoint, headers={"Authorization": f"Bearer {grant}"})
            assert response.json()["eligible"] is True
            assert delegated[-1].url.port == 18288
            assert delegated[-1].headers["X-Octop-Proactive-Subject"] == subject
            assert delegated[-1].headers["X-Octop-Proactive-Union"] == union_id


@pytest.mark.asyncio
async def test_legacy_channel_secret_is_masked_and_preserved_on_edit(pilot_server) -> None:
    client, srv, auth, _, _ = pilot_server
    from octop.infra.gateway.gateway import ChannelCreateSpec

    user = srv.services.user_repo.list()[0]
    repos = srv.services.repos
    repos.agent_repo.create(agent_id="legacy-hub", user_id=user.id, name="Legacy hub")
    gateway = srv.app_runtime.gateway
    channel = await gateway.create_channel(
        ChannelCreateSpec(
            channel_id="legacy-feishu",
            agent_id="legacy-hub",
            user_id=user.id,
            kind="feishu",
            name="Legacy Feishu",
            config={"app_id": "cli_fedcba9876543210", "app_secret": BIND_SECRET},
        )
    )
    path = f"/api/agents/legacy-hub/channels/{channel.channel_id}"
    masked = await client.get(path, headers=auth)
    assert masked.status_code == 200
    assert BIND_SECRET not in masked.text
    display_config = masked.json()["config"]
    assert display_config["app_secret"] == "********"
    edited = await client.patch(
        path, headers=auth, json={"config": {**display_config, "show_thinking": False}}
    )
    assert edited.status_code == 200
    assert BIND_SECRET not in edited.text
    stored = json.loads(repos.channel_repo.get(channel.channel_id).config_json)
    assert stored["app_secret"] == BIND_SECRET
    assert stored["show_thinking"] is False
