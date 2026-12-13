from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents.middleware import ModelRequest
from langgraph.prebuilt.tool_node import ToolCallRequest

from octop.infra.agents.middleware import browser_profile


def _request(name: str, args: dict[str, object]) -> ToolCallRequest:
    return ToolCallRequest(
        tool_call={"name": name, "args": args, "id": "call-1"},
        tool=None,
        state={},
        runtime=None,  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
async def test_browser_profile_is_forced_from_current_user(monkeypatch) -> None:
    monkeypatch.setattr(
        browser_profile,
        "get_config",
        lambda: {"configurable": {"user": "42"}},
    )
    handler = AsyncMock(return_value=object())
    request = _request("browser_use", {"action": "navigate", "profile": "default"})

    await browser_profile.BrowserProfileMiddleware().awrap_tool_call(request, handler)

    forwarded = handler.await_args.args[0]
    assert forwarded.tool_call["args"] == {
        "action": "navigate",
        "profile": "user-42",
    }


@pytest.mark.asyncio
async def test_non_browser_tool_is_unchanged(monkeypatch) -> None:
    monkeypatch.setattr(
        browser_profile,
        "get_config",
        lambda: {"configurable": {"user": "42"}},
    )
    handler = AsyncMock(return_value=object())
    request = _request("read_file", {"path": "notes.txt"})

    await browser_profile.BrowserProfileMiddleware().awrap_tool_call(request, handler)

    assert handler.await_args.args[0] is request


@pytest.mark.asyncio
async def test_browser_profile_blocks_until_bundled_browser_is_enabled(monkeypatch) -> None:
    monkeypatch.setattr(browser_profile, "browser_enabled", lambda: False)
    monkeypatch.setattr(
        browser_profile,
        "get_config",
        lambda: {"configurable": {"user": "42"}},
    )
    handler = AsyncMock(return_value=object())
    request = _request("browser_use", {"action": "navigate", "profile": "default"})

    result = await browser_profile.BrowserProfileMiddleware().awrap_tool_call(request, handler)

    handler.assert_not_awaited()
    assert getattr(result, "status", None) == "error"
    assert "not enabled" in str(result.content)


@pytest.mark.asyncio
async def test_browser_profile_blocks_when_user_missing(monkeypatch) -> None:
    monkeypatch.setattr(browser_profile, "get_config", lambda: {"configurable": {}})
    handler = AsyncMock(return_value=object())
    request = _request("browser_use", {"action": "navigate", "profile": "default"})

    result = await browser_profile.BrowserProfileMiddleware().awrap_tool_call(request, handler)

    handler.assert_not_awaited()
    assert getattr(result, "status", None) == "error"
    assert "no Octop user id" in str(result.content)


@pytest.mark.asyncio
async def test_browser_profile_blocks_placeholder_user_zero(monkeypatch) -> None:
    monkeypatch.setattr(
        browser_profile,
        "get_config",
        lambda: {"configurable": {"user": "0"}},
    )
    handler = AsyncMock(return_value=object())
    request = _request("browser_use", {"action": "navigate"})

    result = await browser_profile.BrowserProfileMiddleware().awrap_tool_call(request, handler)

    handler.assert_not_awaited()
    assert getattr(result, "status", None) == "error"


@pytest.mark.asyncio
@pytest.mark.parametrize("owner,forwarded", [(42, True), (27, False), (None, False)])
async def test_chrome_connector_only_uses_the_current_users_session(
    monkeypatch: pytest.MonkeyPatch, owner: int | None, forwarded: bool
) -> None:
    monkeypatch.setattr(browser_profile, "get_config", lambda: {"configurable": {"user": "42"}})
    instance = "01K0SFYMP5W60JMF1TV87BT5VV"
    request = _request(f"chrome-devtools__{instance}_take_snapshot", {"pageId": 1})
    handler = AsyncMock(return_value=object())
    guard = browser_profile.BrowserProfileMiddleware(lambda key: owner if key == instance else None)

    result = await guard.awrap_tool_call(request, handler)

    if forwarded:
        handler.assert_awaited_once_with(request)
    else:
        handler.assert_not_awaited()
        assert getattr(result, "status", None) == "error"


@pytest.mark.asyncio
async def test_chrome_connector_blocks_writes_when_approval_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(browser_profile, "get_config", lambda: {"configurable": {"user": "42"}})
    request = _request("chrome-devtools__01K0SFYMP5W60JMF1TV87BT5VV_fill", {"pageId": 1})
    handler = AsyncMock()
    guard = browser_profile.BrowserProfileMiddleware(lambda _: 42, lambda _: False)

    result = await guard.awrap_tool_call(request, handler)

    handler.assert_not_awaited()
    assert getattr(result, "status", None) == "error"


@pytest.mark.asyncio
@pytest.mark.parametrize("selected", [True, False])
async def test_chrome_turn_exposes_only_the_selected_browser(
    monkeypatch: pytest.MonkeyPatch, selected: bool
) -> None:
    server = "chrome-devtools__01K0SFYMP5W60JMF1TV87BT5VV"
    config = {"configurable": {"user": "42", "mcp_servers": [server] if selected else []}}
    monkeypatch.setattr(browser_profile, "runtime_config", lambda _: config)
    request = ModelRequest(
        model=SimpleNamespace(),
        messages=[],
        tools=[
            {"type": "tool", "name": "browser_use"},
            {"type": "tool", "name": "browser_control"},
            {"type": "tool", "name": server + "_new_page"},
            {"type": "tool", "name": "read_file"},
        ],
    )
    handler = AsyncMock(return_value=object())

    await browser_profile.BrowserProfileMiddleware().awrap_model_call(request, handler)

    forwarded = handler.await_args.args[0]
    if selected:
        assert [tool["name"] for tool in forwarded.tools] == [server + "_new_page", "read_file"]
    else:
        assert forwarded is request


@pytest.mark.asyncio
async def test_legacy_browser_call_is_rejected_during_a_chrome_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        browser_profile,
        "get_config",
        lambda: {
            "configurable": {
                "user": "42",
                "mcp_servers": ["chrome-devtools__01K0SFYMP5W60JMF1TV87BT5VV"],
            },
        },
    )
    handler = AsyncMock()
    request = _request("browser_use", {"action": "navigate"})
    result = await browser_profile.BrowserProfileMiddleware().awrap_tool_call(request, handler)

    handler.assert_not_awaited()
    assert getattr(result, "status", None) == "error"
