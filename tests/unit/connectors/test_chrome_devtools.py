import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
from mcp.types import CallToolResult, TextContent

from octop.api.routers import internal_mcp
from octop.infra.connectors import chrome_devtools
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.users.identity import User


@pytest.mark.asyncio
async def test_login_keeps_tab_when_navigation_is_slow(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = chrome_devtools.ChromeDevTools()
    session = SimpleNamespace(
        call_tool=AsyncMock(
            side_effect=[
                CallToolResult(
                    content=[TextContent(type="text", text="2: about:blank [selected]")]
                ),
                CallToolResult(content=[TextContent(type="text", text="Navigation timed out")]),
            ]
        )
    )
    monkeypatch.setattr(connector, "_session", AsyncMock(return_value=session))
    entry = SimpleNamespace(login_tasks=set())
    monkeypatch.setitem(connector._sessions, 1, entry)

    await connector.open_login(1, ("docs.example.com",))

    session.call_tool.assert_awaited_once_with("new_page", {"url": "about:blank"})
    await asyncio.gather(*entry.login_tasks)
    assert [call.args for call in session.call_tool.await_args_list] == [
        ("new_page", {"url": "about:blank"}),
        (
            "navigate_page",
            {"pageId": 2, "type": "url", "url": "https://docs.example.com/", "timeout": 30_000},
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("evaluate_script", {"function": "() => 1"}),
        ("take_screenshot", {"pageId": 1, "filePath": "outside.png"}),
        ("new_page", {"url": "https://docs.example.com.other.example/"}),
        ("new_page", {"url": "https://person:password@docs.example.com/"}),
        ("new_page", {"url": "https://docs.example.com:8443/"}),
        ("navigate_page", {"pageId": 1, "type": "back"}),
    ],
)
async def test_chrome_rejects_unsupported_tools_and_targets_before_launching(
    monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict
) -> None:
    chrome = chrome_devtools.ChromeDevTools()
    resolve_session = AsyncMock()
    monkeypatch.setattr(chrome, "_session", resolve_session)
    with pytest.raises(ValueError):
        await chrome.tools(
            1, ("docs.example.com",), "tools/call", {"name": tool, "arguments": arguments}
        )
    resolve_session.assert_not_awaited()


def test_chrome_installer_checks_archive_paths(tmp_path: Path) -> None:
    target = tmp_path / "target"
    archive = tmp_path / "download.zip"
    with ZipFile(archive, "w") as output:
        output.writestr("chrome-win64/chrome.exe", b"expected")
    chrome_devtools._extract_chrome(archive, target, "chrome-win64")
    assert (target / "chrome.exe").read_bytes() == b"expected"

    with ZipFile(archive, "w") as output:
        output.writestr("chrome-win64/../unexpected.exe", b"unexpected")
    with pytest.raises(ValueError, match="Invalid Chrome archive member"):
        chrome_devtools._extract_chrome(archive, target, "chrome-win64")
    assert not (tmp_path / "unexpected.exe").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("browser_allowed", [True, False])
async def test_chrome_gateway_uses_live_enterprise_permissions(
    monkeypatch: pytest.MonkeyPatch, browser_allowed: bool
) -> None:
    owner = User(id=1, username="owner", display_name="Owner", role="user")
    authorized = User(
        id=1,
        username="owner",
        display_name="Owner",
        role="user",
        permissions=["browser"] if browser_allowed else [],
    )
    enterprise = SimpleNamespace(authorize=AsyncMock(return_value=authorized))
    sessions = SimpleNamespace(tools=AsyncMock(return_value={"tools": []}))
    repo = SimpleNamespace(
        get=lambda _: SimpleNamespace(kind=chrome_devtools.KIND, status="active", user_id=1),
        connector_feature_allows=lambda _: True,
    )
    server = SimpleNamespace(
        services=SimpleNamespace(repos=SimpleNamespace(connector_repo=repo)),
        user_manager=SimpleNamespace(get_by_id=lambda _: owner),
        chrome_devtools=sessions,
    )
    request = SimpleNamespace(
        headers={},
        json=AsyncMock(return_value={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
    )
    service = SimpleNamespace(verify_internal_token=lambda *_: {"domains": "docs.example.com"})
    monkeypatch.setattr(internal_mcp, "_service", lambda _: service)
    monkeypatch.setattr(internal_mcp, "client_for", lambda _: enterprise)

    if browser_allowed:
        response = await internal_mcp.internal_mcp_post(
            chrome_devtools.KIND, "private", request, "test-grant", server
        )
        assert response.status_code == 200
        sessions.tools.assert_awaited_once_with(1, ("docs.example.com",), "tools/list", {})
    else:
        with pytest.raises(OctopError) as denied:
            await internal_mcp.internal_mcp_post(
                chrome_devtools.KIND, "private", request, "test-grant", server
            )
        assert denied.value.code == ErrorCode.FORBIDDEN
        sessions.tools.assert_not_awaited()
    enterprise.authorize.assert_awaited_once_with(owner)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("用 Chrome 打开 https://docs.example.com/docx/a", True),
        ("帮我替换这个文档 https://docs.example.com/wiki/a", True),
        ("用 Chrome 打开飞书网页", True),
        ("请不要打开 https://docs.example.com/docx/a", False),
        ("打开 https://docs.example.com.other.example/docx/a", False),
        ("这几个 Chrome 版本有什么区别", False),
        ("https://docs.example.com/docx/a", False),
    ],
)
def test_chrome_auto_selection_respects_intent_and_site_scope(text: str, expected: bool) -> None:
    assert chrome_devtools.requests_browser(text, ("docs.example.com",)) is expected


@pytest.mark.asyncio
async def test_chat_automatically_adds_the_private_chrome_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from octop.api.routers.chat import turn
    from octop.api.routers.chat.models import ChatTurnBody
    from octop.infra.enterprise_resources import companion

    row = SimpleNamespace(default_model=None)
    chrome_name = "chrome-devtools__local"
    agent_registry = SimpleNamespace(
        chrome_server_for_request=lambda uid, text, **_: (
            chrome_name
            if uid == 1 and chrome_devtools.requests_browser(text, ("docs.example.com",))
            else None
        ),
        prepare_chat_mcp=AsyncMock(return_value=[]),
    )
    server = SimpleNamespace(
        app_runtime=SimpleNamespace(
            agent_registry=agent_registry,
            gateway=SimpleNamespace(thread_registry=object()),
        ),
    )
    user = User(id=1, username="owner", display_name="Owner", role="user", permissions=["browser"])
    monkeypatch.setattr(companion, "assert_companion_agent", AsyncMock())
    monkeypatch.setattr(turn, "require_agent_row", lambda *args, **kwargs: row)
    monkeypatch.setattr(turn, "desktop_available", lambda: True)
    monkeypatch.setattr(turn, "validate_chat_skills", AsyncMock(return_value=None))
    monkeypatch.setattr(
        turn, "validate_chat_mcp_servers", AsyncMock(side_effect=lambda _, **kw: kw["names"])
    )
    monkeypatch.setattr(turn, "resolve_thread_id", AsyncMock(return_value=("thread", "session")))

    prepared = await turn.prepare_dashboard_turn(
        server,
        agent_id="agent",
        user=user,
        turn=ChatTurnBody(
            text="用 Chrome 打开 https://docs.example.com/docx/a", mcp_servers=["manual"]
        ),
    )

    assert prepared.mcp_servers == ["manual", chrome_name]
    agent_registry.prepare_chat_mcp.assert_awaited_once_with(
        "agent", ["manual", chrome_name], connector_user_id=1
    )


@pytest.mark.parametrize(
    ("text", "continuation"),
    [
        ("重新再打开一下", True),
        ("再打开刚才的页面", True),
        ("继续浏览", True),
        ("重新打开 https://docs.example.com/another", False),
        ("请不要重新打开", False),
        ("重新打开远程浏览器", False),
        ("总结这份资料", False),
    ],
)
def test_browser_follow_up_only_inherits_an_existing_browsing_task(
    text: str, continuation: bool
) -> None:
    assert chrome_devtools.continues_browser_request(text) is continuation


@pytest.mark.parametrize("owner", [1, 2])
def test_browser_follow_up_only_reuses_context_from_the_current_users_thread(owner: int) -> None:
    from octop.infra.agents.manager import AgentManager

    chrome_name = "chrome-devtools__private"
    history = [
        SimpleNamespace(
            message_json=json.dumps({"data": {"tool_calls": [{"name": f"{chrome_name}_new_page"}]}})
        ),
        SimpleNamespace(message_json='{"data":{"tool_calls":[{"name":"browser_use"}]}}'),
    ]
    service = SimpleNamespace(
        chrome_server_for_request=lambda _, text, previous_messages=None: (
            chrome_name
            if chrome_devtools.continues_browser_request(text)
            and chrome_devtools.previous_turn_used_browser(previous_messages or [], chrome_name)
            else None
        )
    )
    manager = SimpleNamespace(
        _connector_svc=service,
        _repos=SimpleNamespace(
            thread_repo=SimpleNamespace(
                get=lambda _: SimpleNamespace(user_id=owner, agent_id="agent")
            ),
            thread_message_repo=SimpleNamespace(latest_turn_messages=lambda _: history),
        ),
    )

    actual = AgentManager.chrome_server_for_request(
        manager, 1, "重新再打开一下", thread_id="thread", agent_id="agent"
    )
    assert actual == (chrome_name if owner == 1 else None)
