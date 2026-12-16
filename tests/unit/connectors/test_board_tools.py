"""Business MCP discovery is scoped to a member, a binding, and the live tool contract."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from mcp.types import Tool, ToolAnnotations
from tests.unit.connectors.test_enterprise_mcp_sync import authorize, definition, snapshot
from tests.unit.connectors.test_enterprise_mcp_sync import node as node

from octop.infra.connectors import board_tools
from octop.infra.connectors.accounts.actor import authenticated_vault_actor
from octop.infra.connectors.board_tools import BoardTools
from octop.infra.errors import OctopError


def tool(name="query_summary", *, readonly=True, schema=None):
    return Tool(
        name=name,
        description="Group transactions by warehouse",
        inputSchema=schema
        or {
            "type": "object",
            "properties": {"warehouse": {"type": "string"}, "filters": {"type": "object"}},
            "required": ["warehouse"],
        },
        annotations=ToolAnnotations(readOnlyHint=readonly) if readonly is not None else None,
    )


@pytest.fixture
async def reader(node, monkeypatch):
    await authorize(node)
    node.calls = []
    node.catalog = [tool()]
    node.revoke = False
    node.reader = BoardTools(node.sync, node.alice.id)

    async def listed(cursor):
        return SimpleNamespace(tools=node.catalog, nextCursor=None)

    async def call(name, args):
        node.calls.append((name, args))
        if node.revoke:
            node.remote[node.alice.id] = snapshot([], revision=2)
        return {"structuredContent": {"result": '{"counts":[0,17]}'}}

    @asynccontextmanager
    async def session(spec):
        assert spec["headers"] == {"Authorization": "Bearer alice-private-token"}
        yield SimpleNamespace(list_tools=listed, call_tool=call)

    monkeypatch.setattr(board_tools, "_open_session", session)
    return node


async def test_discovers_new_tools_and_refreshes_without_model_or_stored_result(reader):
    with authenticated_vault_actor(reader.alice.id):
        assert await reader.reader.entries() == {"quality": "quality Company tools"}
        (selected,) = await reader.reader.tools("quality")
        assert selected.name == "query_summary"
        assert "alice-private-token" not in repr(selected)
        for instance in [reader.reader, BoardTools(reader.sync, reader.alice.id)]:
            result = await instance.call(
                "quality", selected.name, {"warehouse": "上海"}, expected=selected.fingerprint
            )
            assert result == {"counts": [0, 17]}
        assert reader.calls == [("query_summary", {"warehouse": "上海"})] * 2


async def test_rejects_missing_identity_wrong_actor_and_other_members_grant(reader):
    with pytest.raises(OctopError):
        await reader.reader.entries()
    with authenticated_vault_actor(reader.bob.id):
        with pytest.raises(OctopError):
            await reader.reader.tools("quality")
        bob = BoardTools(reader.sync, reader.bob.id)
        assert await bob.entries() == {}
        with pytest.raises(OctopError):
            await bob.call("quality", "query_summary", {"warehouse": "上海"})
    assert not reader.calls


async def test_does_not_admit_writes_credentials_or_unknown_unannotated_tools(reader):
    reader.catalog = [
        tool("delete_records"),
        tool("runSql"),
        tool("get_invoices", readonly=False),
        tool("dj_overview", readonly=None),
        tool(
            "query_raw",
            schema={
                "type": "object",
                "required": ["sql"],
                "properties": {"sql": {"type": "string"}},
            },
        ),
        tool(
            "query_by_id",
            schema={
                "type": "object",
                "properties": {"id": {"$ref": "https://untrusted.invalid/id"}},
            },
        ),
        tool(
            "get_data",
            schema={
                "type": "object",
                "properties": {"apiKey": {"type": "string", "default": "private"}},
            },
        ),
    ]
    with authenticated_vault_actor(reader.alice.id):
        (selected,) = await reader.reader.tools("quality")
        assert selected.name == "get_data"
        assert "private" not in repr(selected)
        with pytest.raises(ValueError):
            await reader.reader.call("quality", "delete_records", {"warehouse": "上海"})
    assert not reader.calls


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"warehouse": 11},
        {"warehouse": "上海", "extra": False},
        {"warehouse": "https://somewhere.invalid"},
        {"warehouse": "上海", "filters": {"as_user": "bob"}},
        {"warehouse": "上海", "filters": {"api_key": "private"}},
        {"warehouse": "上海", "filters": {"orderBy": "select a from b"}},
        {"warehouse": "上海", "filters": {"code": "untrusted"}},
    ],
)
async def test_rejects_invalid_or_unsafe_parameters_without_dispatch(reader, args):
    with authenticated_vault_actor(reader.alice.id), pytest.raises(ValueError):
        await reader.reader.call("quality", "query_summary", args)
    assert not reader.calls


async def test_existing_unannotated_binding_requires_reviewed_pair_and_explicit_false_wins(reader):
    entry = definition("dianjian", url="https://corp.example/dianjian")
    reader.remote[reader.alice.id] = snapshot([entry], revision=2)
    await authorize(reader, entry=entry)
    reader.catalog = [tool("dj_overview", readonly=None), tool("dj_get_stats", readonly=False)]
    with authenticated_vault_actor(reader.alice.id):
        (selected,) = await reader.reader.tools("dianjian")
        assert selected.name == "dj_overview"
        with pytest.raises(OctopError):
            await reader.reader.tools("quality")


async def test_recheck_denies_contract_change_approval_and_changed_access(reader):
    with authenticated_vault_actor(reader.alice.id):
        (selected,) = await reader.reader.tools("quality")
        reader.catalog = [
            tool(schema={"type": "object", "properties": {"warehouse": {"enum": ["上海"]}}})
        ]
        for instance in [reader.reader, BoardTools(reader.sync, reader.alice.id)]:
            with pytest.raises(ValueError):
                await instance.call(
                    "quality", selected.name, {"warehouse": "上海"}, expected=selected.fingerprint
                )
        reader.reader.policy.save({"hitl": {"enabled": True}})
        with pytest.raises(OctopError):
            await reader.reader.recheck("quality")
        reader.reader.policy.save({"hitl": {"enabled": False}})
        reader.remote[reader.alice.id] = snapshot(
            [definition(url="https://corp.example/new")], revision=2
        )
        with pytest.raises(OctopError):
            await reader.reader.recheck("quality")
    assert not reader.calls


async def test_revoke_in_flight_discards_live_result(reader):
    reader.revoke = True
    with authenticated_vault_actor(reader.alice.id), pytest.raises(OctopError):
        await reader.reader.call("quality", "query_summary", {"warehouse": "上海"})
    assert len(reader.calls) == 1


async def test_structured_table_query_allows_grouping_but_not_raw_sql_or_identity(reader):
    entry = definition("shuchao", url="https://corp.example/shuchao")
    reader.remote[reader.alice.id] = snapshot([entry], revision=2)
    await authorize(reader, entry=entry)
    reader.catalog = [
        tool(
            "table.query",
            readonly=None,
            schema={
                "type": "object",
                "properties": {
                    "table": {"type": "string"},
                    "select": {"type": "array", "items": {"type": "object"}},
                    "groupBy": {"type": "array", "items": {"type": "string"}},
                    "userQuestion": {"type": "string"},
                },
                "required": ["table", "select", "userQuestion"],
            },
        )
    ]
    args = {
        "table": "source.business",
        "select": [{"field": "*", "aggregation": "COUNT"}],
        "groupBy": ["user"],
        "userQuestion": "按用户统计",
    }
    with authenticated_vault_actor(reader.alice.id):
        (selected,) = await reader.reader.tools("shuchao")
        assert await reader.reader.call("shuchao", selected.name, args) == {"counts": [0, 17]}
        for override in ({"sql": "SELECT * FROM source.business"}, {"select": [{"userId": "bob"}]}):
            with pytest.raises(ValueError):
                await reader.reader.call("shuchao", selected.name, args | override)
    assert reader.calls == [("table.query", args)]
