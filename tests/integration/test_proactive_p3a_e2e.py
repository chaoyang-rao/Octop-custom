"""Exercise the P3-A slices together with SQLite and simulated HTTP services."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from mcp.client import streamable_http
from octop_gateway.channels.feishu import FeishuChannel

from octop.infra.briefs.personal_feishu import PersonalFeishuDigest, SourceFetchStatus
from octop.infra.db.migrate import run_migrations
from octop.infra.db.repos.thread_messages import ThreadMessageInput
from octop.infra.proactive.engine import ScanInput
from octop.infra.proactive.service import ProactiveAdvisorService
from octop.infra.server import OctopServer
from tests.support.auth import create_agent, create_user, resolve_user_id

pytestmark = pytest.mark.asyncio
NOW = int(datetime(2026, 12, 28, 6, 20, tzinfo=UTC).timestamp())
MORNING = datetime(2026, 12, 28, 0, 30, tzinfo=UTC)


@dataclass
class Person:
    name: str
    uid: int
    hub: str
    auth: dict[str, str]
    channel: FeishuChannel
    messages: dict[str, dict[str, Any]] = field(default_factory=dict)
    patches: asyncio.Queue[tuple[str, dict[str, Any]]] = field(default_factory=asyncio.Queue)
    results: asyncio.Queue[dict[str, Any]] = field(default_factory=asyncio.Queue)
    pending: int = 0

    @property
    def channel_id(self) -> str:
        return f"ch_{self.name}"

    @property
    def union_id(self) -> str:
        return f"on_{self.name}"


@dataclass
class World:
    client: httpx.AsyncClient
    server: OctopServer
    advisor: ProactiveAdvisorService
    alice: Person
    bob: Person
    mcp_requests: list[tuple[str, str]]
    mcp_snapshot: dict[str, Any]


@pytest.fixture(autouse=True)
def enable_api_docs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OCTOP_ENABLE_API_DOCS", "1")


@pytest.fixture
async def world(
    env_with_provider: tuple[httpx.AsyncClient, OctopServer, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[World]:
    client, server, admin = env_with_provider
    rt = server.app_runtime
    assert rt is not None and rt.proactive_advisor is not None
    assert server.services is not None
    repos = server.services.repos
    advisor = rt.proactive_advisor
    await advisor.stop()
    assert (
        server.proactive_engine is advisor.engine and server.proactive_repo is repos.proactive_repo
    )
    monkeypatch.setattr(advisor.engine, "clock", lambda: NOW)
    mcp_clock = Mock(wraps=datetime)
    mcp_clock.now.side_effect = lambda tz: datetime.fromtimestamp(advisor.engine.clock(), tz)
    monkeypatch.setattr("octop.infra.connectors.proactive_policy.datetime", mcp_clock)

    mcp_requests: list[tuple[str, str]] = []
    mcp_snapshot: dict[str, Any] = {}
    original = streamable_http.streamablehttp_client

    def mcp_handler(request: httpx.Request) -> httpx.Response:
        msg = json.loads(request.content)
        method = msg["method"]
        mcp_requests.append((request.url.host, method))
        if method == "initialize":
            result = {
                "protocolVersion": msg["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "colleague", "version": "1"},
            }
        elif method == "notifications/initialized":
            return httpx.Response(202)
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "health",
                        "inputSchema": {"type": "object", "properties": {}},
                        "annotations": {"readOnlyHint": True},
                    },
                    {
                        "name": "delete_all",
                        "inputSchema": {"type": "object", "properties": {}},
                        "annotations": {"readOnlyHint": False},
                    },
                ],
            }
        else:
            assert method == "tools/call" and msg["params"]["name"] == "health"
            result = {
                "content": [],
                "structuredContent": {
                    "proactive_snapshot": mcp_snapshot,
                    "_time_meta": {
                        "watermark": mcp_clock.now(UTC).isoformat(),
                        "completeness": "verified",
                    },
                },
            }
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": result})

    def httpx_client(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
    ) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(mcp_handler),
            headers=headers,
            timeout=timeout,
            auth=auth,
        )

    def streamable_client(url: str, **kwargs: Any) -> Any:
        return original(url, **kwargs, httpx_client_factory=httpx_client)

    monkeypatch.setattr(streamable_http, "streamablehttp_client", streamable_client)

    async def calendar(**kwargs: Any) -> PersonalFeishuDigest:
        return PersonalFeishuDigest(
            kwargs["user_id"],
            "2026-12-28",
            "Asia/Shanghai",
            "2026-12-28 14:20",
            ("calendar",),
            True,
            source_statuses=(SourceFetchStatus("calendar", True),),
        )

    monkeypatch.setattr(advisor._calendar, "collect", calendar)

    async def start_channel(channel: FeishuChannel) -> None:
        channel._running = True
        channel._main_loop = asyncio.get_running_loop()
        channel._ensure_proactive_card_workers()

    monkeypatch.setattr(FeishuChannel, "start", start_channel)

    async def add_person(name: str) -> Person:
        auth = await create_user(client, admin, username=name)
        uid = await resolve_user_id(client, admin, name)
        hub = await create_agent(client, auth, name=f"Hub {name}")
        repos.settings_repo.set(f"enterprise.feishu.{uid}", json.dumps({"subject": f"on_{name}"}))
        repos.user_brief_repo.upsert_preference(
            user_id=uid,
            agent_id=hub,
            preferences={"brief_hub_mode": True},
            daily_brief_enabled=True,
            push_time="08:30",
            delivery_channel="feishu",
        )
        channel_id = f"ch_{name}"
        repos.channel_repo.create(
            channel_id=channel_id,
            agent_id=hub,
            user_id=uid,
            kind="feishu",
            name=f"dm-{name}",
            config_json=json.dumps({"app_id": f"cli_{name}", "app_secret": "test-only"}),
        )
        row = repos.channel_repo.get(channel_id)
        assert row is not None
        await rt.gateway._safe_register_channel(row)
        manager = rt.gateway.channel_manager
        assert manager is not None
        channel = manager.get_channel(channel_id)
        assert isinstance(channel, FeishuChannel)
        assert channel._proactive_card_handler == advisor.handle_feishu_card_action
        target = Person(name, uid, hub, auth, channel)

        async def send(
            *,
            receive_id: str,
            receive_id_type: str,
            msg_type: str,
            content: str,
            delivery_key: str = "",
        ) -> dict[str, Any]:
            assert (receive_id, receive_id_type) == (target.union_id, "union_id")
            message_id = f"om_{name}_{len(target.messages) + 1}"
            target.messages[message_id] = json.loads(content)
            if "幕僚" in target.messages[message_id].get("header", {}).get("title", {}).get(
                "content", ""
            ):
                assert delivery_key
            return {"code": 0, "data": {"message_id": message_id, "msg_type": msg_type}}

        async def patch(
            message_id: str, card: dict[str, Any], generation: int | None = None
        ) -> None:
            await target.patches.put((message_id, card))

        monkeypatch.setattr(channel, "_send_message", send)
        monkeypatch.setattr(channel, "_patch_interactive_card", patch)
        apply = channel._apply_proactive_patch_result
        loop = asyncio.get_running_loop()

        def applied(**kwargs: Any) -> None:
            apply(**kwargs)
            loop.call_soon_threadsafe(target.results.put_nowait, kwargs["result"])

        monkeypatch.setattr(channel, "_apply_proactive_patch_result", applied)
        return target

    alice = await add_person("p3_alice")
    bob = await add_person("p3_bob")
    yield World(client, server, advisor, alice, bob, mcp_requests, mcp_snapshot)


def buttons(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        button = value.get("value")
        if isinstance(button, dict) and button.get("kind") == "proactive_card_action":
            yield button
        for child in value.values():
            yield from buttons(child)
    elif isinstance(value, list):
        for child in value:
            yield from buttons(child)


def click(
    app: Person,
    actor: Person,
    message_id: str,
    value: dict[str, Any],
    suffix: str,
    *,
    union_id: str | None = None,
    open_id: str = "",
) -> dict[str, Any]:
    response = app.channel._card_action_response(
        SimpleNamespace(
            header=SimpleNamespace(app_id=f"cli_{app.name}", event_id=f"evt_{suffix}"),
            event=SimpleNamespace(
                operator=SimpleNamespace(
                    union_id=actor.union_id if union_id is None else union_id,
                    open_id=open_id,
                    tenant_key="test",
                ),
                context=SimpleNamespace(open_message_id=message_id),
                action=SimpleNamespace(tag="button", value=value),
            ),
        )
    )
    if response.get("toast", {}).get("content") == "处理中，请稍候…":
        app.pending += 1
    return response


async def drained(*people: Person) -> None:
    for person in people:
        for _ in range(person.pending):
            await asyncio.wait_for(person.results.get(), timeout=5)
        person.pending = 0
    await asyncio.wait_for(
        asyncio.gather(*(task for p in people for task in p.channel._async_patch_tasks.values())),
        timeout=5,
    )


async def test_discovery_health_accept_and_cross_app_isolation(world: World) -> None:
    advisor, alice, bob = world.advisor, world.alice, world.bob
    # Bob publishes his own connector. Alice has no local copy of this MCP.
    advisor._connectors.put_custom_servers(
        bob.uid,
        {
            "peer-board": {
                "transport": "streamable_http",
                "url": "https://colleague.test/mcp",
                "display_name": "同事共享看板",
                "shared": True,
                "persistent_id": "peer-board",
            },
        },
    )
    assert advisor._connectors.get_custom_servers(alice.uid) == {}
    for person in (alice, bob):
        first_call = len(world.mcp_requests)
        hub = advisor._repos.user_brief_repo.get_preference(person.uid, person.hub)
        await advisor.scan_hub(hub, now=NOW)
        # The second slot can deliver E3, using the persisted first-day report.
        await advisor.scan_hub(hub, now=NOW + 900)
        assert len(person.messages) == 2
        assert world.mcp_requests[first_call:] == [
            ("colleague.test", method)
            for method in ("initialize", "notifications/initialized", "tools/list", "tools/call")
        ]

    def admission(person: Person) -> tuple[str, dict[str, Any]]:
        [(message, value)] = [
            (msg, value)
            for msg, card in person.messages.items()
            for value in buttons(card)
            if value["action"] == "proactive_accept_source"
        ]
        assert len(value["action_id"]) >= 32 and value["finding_id"] not in value["action_id"]
        return message, value

    msg_a, button_a = admission(alice)
    msg_b, button_b = admission(bob)
    click(alice, bob, msg_a, button_a, "foreign_actor")
    click(bob, bob, msg_a, button_a, "foreign_app")
    click(alice, alice, msg_b, button_a, "foreign_message")
    await drained(alice, bob)
    assert alice.patches.empty() and bob.patches.empty()
    assert advisor.engine.repo.list_rules(alice.uid, alice.hub) == []
    assert advisor.engine.repo.list_rules(bob.uid, bob.hub) == []

    click(alice, alice, msg_a, {**button_a, "action": "proactive_done"}, "accept_a")
    click(bob, bob, msg_b, button_b, "accept_b")
    await drained(alice, bob)
    for person, message in ((alice, msg_a), (bob, msg_b)):
        patched_id, card = person.patches.get_nowait()
        assert patched_id == message and card["header"]["template"] == "green"
        assert "已纳入" in card["header"]["title"]["content"]
        [rule] = advisor.engine.repo.list_rules(person.uid, person.hub)
        findings = advisor.engine.repo.list_findings(person.uid, person.hub)
        assert {finding["scenario_code"] for finding in findings} == {"R6", "E3"}
        approved = next(finding for finding in findings if finding["scenario_code"] == "E3")
        assert rule["target"] == approved["fingerprint"]
        assert rule["kind"] == "accept_source"
        assert approved["source_name"] == "同事共享看板"
        assert approved["source_id"].endswith(":peer-board")

    assert (
        advisor.engine.repo.list_rules(alice.uid, alice.hub)[0]["target"]
        == advisor.engine.repo.list_rules(bob.uid, bob.hub)[0]["target"]
    )

    result = await world.client.get("/api/briefs/proactive/findings", headers=alice.auth)
    assert result.status_code == 200
    assert {item["scenario_code"] for item in result.json()["items"]} == {"R6", "E3"}
    assert all(
        item["user_id"] == alice.uid and item["hub_agent_id"] == alice.hub
        for item in result.json()["items"]
    )

    click(alice, alice, msg_a, button_a, "repeat_new_event")
    await drained(alice)
    assert alice.patches.empty()


@pytest.mark.parametrize("degrade", [None, "select_morning_brief_findings", "render"])
async def test_morning_brief_top_three_and_degradation(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    degrade: str | None,
) -> None:
    advisor, alice = world.advisor, world.alice
    service = advisor._briefs
    advisor._repos.user_brief_repo.create_manual_subscription(
        user_id=alice.uid,
        agent_id=alice.hub,
        template_key="quality",
        template_title="质量日报",
        canonical_prompt="读取当日质量数据",
    )

    async def gen(*_args: Any) -> str:
        return "[ALL_STABLE]\n## 平稳项\n### **质退率**\n质退率为 2.2%"

    monkeypatch.setattr(service, "_brief_generator", gen)
    now = int(MORNING.timestamp())
    findings = advisor.engine.discover(
        alice.uid,
        alice.hub,
        ScanInput(
            metrics=[
                {
                    "source_id": f"source-{i}",
                    "source_name": "质量",
                    "metric_id": f"quality-{i}",
                    "metric_name": f"事项{i}",
                    "unit": "%",
                    "comparison_period": "上周同日",
                    "value": 90,
                    "baseline": 10,
                    "threshold": 1,
                    "priority": "P1",
                    "_time_meta": {"watermark": MORNING.isoformat()},
                    "collected_at": now,
                }
                for i in range(4)
            ]
        ),
        now=now,
    )
    assert len(findings) == 4

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("optional proactive block unavailable")

    if degrade == "render":
        monkeypatch.setattr(
            "octop.infra.briefs.proactive_card.build_brief_proactive_elements", fail
        )
    elif degrade:
        monkeypatch.setattr(advisor.engine, degrade, fail)
    result = await service.run_for_user_agent(
        user_id=alice.uid, agent_id=alice.hub, now_utc=MORNING
    )
    assert result.delivered and result.status == "pushed"
    [card] = alice.messages.values()
    encoded = json.dumps(card, ensure_ascii=False)
    assert "质退率" in encoded
    with advisor._repos.db.connect() as conn:
        delivery = conn.execute(
            "SELECT * FROM proactive_deliveries WHERE kind='morning' AND user_id=?",
            (alice.uid,),
        ).fetchone()
    assert delivery is not None and delivery["status"] == "sent"
    hashes = json.loads(delivery["fingerprints_json"])
    assert sum(finding["fingerprint"] in hashes for finding in findings) == (0 if degrade else 3)
    assert ("幕僚" in encoded) is (degrade is None)


async def test_private_c7_expand_done_uses_authoritative_revision(world: World) -> None:
    advisor, alice, bob = world.advisor, world.alice, world.bob
    repos = advisor._repos
    thread_id, session_id = "th_p3_c7", "p3:feishu:private"
    last_user_at = NOW - 5600
    repos.thread_repo.insert(
        thread_id=thread_id,
        agent_id=alice.hub,
        user_id=alice.uid,
        channel_type="feishu",
        session_key=session_id,
        title="交付草稿",
        last_active=last_user_at,
    )
    repos.session_repo.upsert(
        session_key=session_id,
        agent_id=alice.hub,
        user_id=alice.uid,
        channel_type="feishu",
        chat_type="dm",
        thread_id=thread_id,
        channel_id=alice.channel_id,
        channel_subject_id=alice.union_id,
        channel_chat_type="p2p",
    )
    with repos.db.transaction() as conn:
        conn.execute(
            "UPDATE sessions SET updated_at=? WHERE session_key=?", (last_user_at, session_id)
        )
    repos.thread_message_repo.append_if_ready(
        thread_id,
        [
            ThreadMessageInput(
                "user_msg", "human", '{"data":{"content":"帮我拟一份交付计划"}}', last_user_at
            ),
            ThreadMessageInput(
                "draft_msg",
                "ai",
                '{"data":{"content":"草稿：先核对交付清单，再联系供应商。待你确认。"}}',
                last_user_at + 5,
            ),
        ],
    )
    repos.session_repo.upsert(
        session_key="p3:feishu:misbound",
        agent_id=bob.hub,
        user_id=bob.uid,
        channel_type="feishu",
        chat_type="dm",
        thread_id=thread_id,
        channel_id=bob.channel_id,
        channel_subject_id=bob.union_id,
        channel_chat_type="p2p",
    )
    with repos.db.transaction() as conn:
        conn.execute(
            "UPDATE sessions SET updated_at=? WHERE session_key=?",
            (last_user_at, "p3:feishu:misbound"),
        )
    foreign_hub = repos.user_brief_repo.get_preference(bob.uid, bob.hub)
    await advisor.scan_hub(foreign_hub, now=NOW)
    assert bob.messages == {}
    assert repos.proactive_repo.list_open_loops(bob.uid, bob.hub, biz_date="2026-12-28") == []

    with advisor._memory.open_proactive_memory(alice.uid, alice.hub) as memory:
        fact = memory.capture(
            fact_type="preference",
            domain="private_draft",
            text="交付草稿用核对清单",
            source_session_id=session_id,
            origin="confirmed_summary",
            now=NOW,
        )
        assert fact is not None
        assert (
            memory.capture(
                fact_type="in_progress",
                domain="private_draft",
                text="原始私聊",
                source_session_id=session_id,
                origin="feishu_private_raw",
                now=NOW,
            )
            is None
        )
    hub = repos.user_brief_repo.get_preference(alice.uid, alice.hub)
    await advisor.scan_hub(hub, now=NOW)
    [finding] = advisor.engine.repo.list_findings(alice.uid, alice.hub)
    assert finding["evidence_meta"]["memory_refs"] == [fact.memory_id]
    [(message_id, initial)] = alice.messages.items()
    expand = next(value for value in buttons(initial) if value["action"] == "proactive_expand")
    click(alice, alice, message_id, expand, "expand")
    await drained(alice)
    patched_id, expanded = alice.patches.get_nowait()
    assert patched_id == message_id
    assert "先核对交付清单" in json.dumps(expanded, ensure_ascii=False)
    assert alice.channel._proactive_msg_state[message_id]["applied_rev"] == 1
    finish = next(value for value in buttons(expanded) if value["action"] == "proactive_done")
    assert finish["action_id"] not in {value["action_id"] for value in buttons(initial)}

    click(alice, alice, message_id, finish, "finish")
    await drained(alice)
    patched_id, done = alice.patches.get_nowait()
    assert patched_id == message_id and done["header"]["template"] == "green"
    assert alice.channel._proactive_msg_state[message_id]["applied_rev"] == 2
    with repos.db.connect() as conn:
        loop = conn.execute(
            "SELECT status, followup_count FROM proactive_open_loops WHERE user_id=? AND hub_agent_id=?",
            (alice.uid, alice.hub),
        ).fetchone()
    assert loop is not None and loop["status"] == "closed" and loop["followup_count"] == 1


async def test_real_control_plane_hub_scope_and_rule_restore(world: World) -> None:
    advisor, alice, bob = world.advisor, world.alice, world.bob
    repo = advisor.engine.repo
    repo.set_rule(alice.uid, alice.hub, "mute_source", "quality", True, now=NOW)
    [rule] = repo.list_rules(alice.uid, alice.hub)
    schema = (await world.client.get("/api/openapi.json", headers=alice.auth)).json()
    docs = await world.client.get("/api/docs", headers=alice.auth)
    assert docs.status_code == 200 and "/api/openapi.json" in docs.text
    assert schema["paths"]["/api/briefs/proactive/findings"]["get"]["summary"]
    root = "/api/briefs/proactive"
    for resource in ("findings", "rules"):
        own = await world.client.get(f"{root}/{resource}", headers=alice.auth)
        assert own.status_code == 200 and own.json()["hub_agent_id"] == alice.hub
        foreign = await world.client.get(
            f"{root}/{resource}",
            headers=bob.auth,
            params={"hub_agent_id": alice.hub},
        )
        assert foreign.status_code in (403, 404)
    target = f"{root}/rules/{rule['rule_id']}"
    assert (await world.client.delete(target, headers=bob.auth)).status_code == 404
    assert (
        await world.client.delete(
            target,
            headers=alice.auth,
            params={"hub_agent_id": bob.hub},
        )
    ).status_code in (403, 404)
    assert repo.list_rules(alice.uid, alice.hub) == [rule]
    assert (
        await world.client.delete(
            target,
            headers=alice.auth,
            params={"hub_agent_id": alice.hub},
        )
    ).status_code == 200
    assert not repo.list_rules(alice.uid, alice.hub)
    assert repo.list_rules(alice.uid, alice.hub, active_only=False)[0]["active"] is False


async def test_repairs_imported_037_watermark(world: World) -> None:
    db = world.advisor._repos.db
    with db.transaction() as conn:
        conn.execute("DROP TABLE proactive_action_tokens")
        assert conn.execute("SELECT version FROM _schema_version").fetchone()[0] == 39
    run_migrations(db)
    run_migrations(db)
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM proactive_action_tokens").fetchone()[0] == 0
        assert conn.execute("SELECT version FROM _schema_version").fetchone()[0] == 39
