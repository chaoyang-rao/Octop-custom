from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from octop_gateway.channels.feishu import FeishuChannel

from octop.infra.briefs.personal_feishu import (
    PERSONAL_FEISHU_SOURCES,
    PersonalFeishuCollector,
    PersonalFeishuDigest,
    SourceFetchStatus,
)
from octop.infra.connectors.gateway.feishu_user_auth import PERSONAL_FEISHU_MIN_SCOPES
from octop.infra.connectors.service import ConnectorService
from octop.infra.proactive import onboarding
from tests.support.app import octop_client, write_octop_config
from tests.support.auth import auth_header, bootstrap_admin, seed_openai_provider

AUTHORITY = "https://company.example"
PILOT = [str(i) * 64 for i in range(1, 5)]
TOKEN = "internal-test-token-only-" + "x" * 18
BIND_SECRET = "mock-feishu-secret-no-network"
APP = "cli_0123456789abcdef"
ENDPOINT = "/api/internal/proactive/onboarding"


def headers(subject: str = PILOT[0], union: str = "on_owner") -> dict[str, str]:
    return {
        "X-Octop-Proactive-Token": TOKEN,
        "X-Octop-Proactive-Subject": subject,
        "X-Octop-Proactive-Tenant": "tenant",
        "X-Octop-Proactive-Union": union,
    }


@pytest.fixture
async def pilot_server(tmp_octop_home: Path, monkeypatch: pytest.MonkeyPatch):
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
async def test_binding_device_authorization_and_one_welcome(pilot_server, monkeypatch) -> None:
    client, srv, auth, send, probe = pilot_server
    base = {"app_id": APP, "app_secret": BIND_SECRET}
    public_app = await client.post(
        ENDPOINT + "/bind",
        headers=headers(),
        json={
            **base,
            "app_id": onboarding.PUBLIC_MEETING_APP,
        },
    )
    assert public_app.status_code == 403
    malformed = await client.post(
        ENDPOINT + "/bind", headers=headers(), json={**base, "user_id": 6}
    )
    assert malformed.status_code == 400
    assert BIND_SECRET not in malformed.text
    result = await client.post(ENDPOINT + "/bind", headers=headers(), json=base)
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "channel_bound"
    assert result.json()["ws_connected"] is True
    assert BIND_SECRET not in result.text
    assert result.headers["cache-control"] == "no-store"
    other = await client.post(ENDPOINT + "/bind", headers=headers(PILOT[1], "on_other"), json=base)
    assert other.status_code == 409
    probe.assert_awaited_once_with(APP, BIND_SECRET)

    repos = srv.services.repos
    entry = repos.proactive_onboarding_repo.get(AUTHORITY, PILOT[0])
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
    dm(channel, "wrong", "ou_wrong", "on_other")
    assert repos.proactive_onboarding_repo.by_channel(cid)["dm_verified_at"] is None
    dm(channel, "owner", "ou_owner", "on_owner")
    assert repos.proactive_onboarding_repo.by_channel(cid)["status"] == "events_verified"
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

    async def complete(*args, **kwargs):
        assert kwargs["check_search_docs"] is False
        await release.wait()

    monkeypatch.setattr(ConnectorService, "start_feishu_user_auth_for_instance", start)
    monkeypatch.setattr(ConnectorService, "complete_feishu_user_auth_for_instance", complete)
    monkeypatch.setattr(
        onboarding,
        "verify_personal_user_grant",
        lambda **kwargs: {
            "open_id": "ou_owner",
            "union_id": "on_owner",
            "tenant_key": "tenant",
        },
    )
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
    responses = await asyncio.gather(
        *[client.post(ENDPOINT + "/oauth/start", headers=headers()) for _ in range(2)]
    )
    assert all(r.status_code == 200 for r in responses)
    started = responses[0].json()
    assert started == responses[1].json()
    assert started["user_code"] == "DEMO-0000"
    assert "never-return-this-device-code" not in responses[0].text
    start.assert_awaited_once_with(
        entry["connector_id"], uid, domains=[], scopes=list(PERSONAL_FEISHU_MIN_SCOPES)
    )
    poll_path = ENDPOINT + "/oauth/status/" + started["attempt_id"]
    assert (await client.get(poll_path, headers=headers(PILOT[1], "on_other"))).status_code == 404
    release.set()
    await onboarding.onboarding_for(srv)._attempts[PILOT[0]].task
    for _ in range(2):
        receipt = await client.post(ENDPOINT + "/welcome", headers=headers())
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
    assert (await client.get(poll_path, headers=headers())).json()["status"] == "ready"
    assert len(advisor._scoped_hubs()) == 1
    assert repos.user_brief_repo.latest_push_log(uid, aid) is None


@pytest.mark.asyncio
async def test_snooze_dismiss_and_resume(pilot_server) -> None:
    client, _, _, _, _ = pilot_server
    for mode, visible in (("snooze", False), ("dismiss", False), ("resume", True)):
        result = await client.post(ENDPOINT + "/reminder", headers=headers(), json={"mode": mode})
        assert result.status_code == 200
        assert result.json()["auto_prompt"] is visible


@pytest.mark.asyncio
async def test_existing_local_private_hub_is_quiet(
    tmp_octop_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from octop.api.routers import proactive_onboarding as router_module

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
        result = await client.get("/api/briefs/proactive/onboarding", headers=auth)
        assert result.status_code == 200
        assert result.json() == {
            "eligible": True,
            "auto_prompt": False,
            "status": "already_onboarded_local",
            "local_migration_available": True,
        }


@pytest.mark.asyncio
async def test_center_forwards_only_verified_member_identity(
    tmp_octop_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from octop.api.routers import proactive_onboarding as router_module

    token_file = tmp_octop_home / "pilot-token"
    token_file.write_text(TOKEN)
    write_octop_config(
        tmp_octop_home,
        enterprise_center_enabled=True,
        proactive_onboarding_enabled=True,
        proactive_authority=AUTHORITY,
        proactive_allowlist={PILOT[0]: "08:30"},
        proactive_internal_token_file=str(token_file),
    )

    def member(token: str) -> tuple[str, str, str]:
        subject = PILOT[0] if token == "pilot-device" else "9" * 64
        return subject, "tenant", "on_verified"

    monkeypatch.setattr(
        router_module, "center_for", lambda srv: SimpleNamespace(proactive_member=member)
    )
    delegated = []

    def node_request(request):
        delegated.append(request)
        return httpx.Response(200, json={"eligible": True, "auto_prompt": True})

    async with octop_client(tmp_octop_home) as (client, _):
        await bootstrap_admin(client, tmp_octop_home)
        original_client = httpx.AsyncClient

        def fake_async_client(**kwargs):
            return original_client(transport=httpx.MockTransport(node_request), **kwargs)

        monkeypatch.setattr(router_module.httpx, "AsyncClient", fake_async_client)
        path = "/api/enterprise/proactive/onboarding"
        spoof = {**headers(), "Authorization": "Bearer outside-device"}
        assert (await client.get(path, headers=spoof)).json() == {
            "eligible": False,
            "auto_prompt": False,
        }
        assert not delegated
        spoof["Authorization"] = "Bearer pilot-device"
        spoof["X-Octop-Proactive-Subject"] = "9" * 64
        assert (await client.get(path, headers=spoof)).status_code == 200
        assert len(delegated) == 1
        target = delegated[0]
        assert str(target.url) == "http://127.0.0.1:18288" + ENDPOINT
        assert target.headers["X-Octop-Proactive-Subject"] == PILOT[0]
        assert target.headers["X-Octop-Proactive-Union"] == "on_verified"
        assert target.headers["X-Octop-Proactive-Token"] == TOKEN
        assert "Authorization" not in target.headers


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
