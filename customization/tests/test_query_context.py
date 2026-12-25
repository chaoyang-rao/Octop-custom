"""Exercise the shipped request-local stack offline, with real workspace writes."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from deepagents.backends import FilesystemBackend
from deepagents.middleware.summarization import create_summarization_middleware
from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from octop_harness.middleware.context_budget import ContextBudgetGuardMiddleware
from octop_harness.middleware.summarization_limits import harden_summarization_middleware
from pydantic import Field

NAME = "corp_e8b7ea3acfa20076_query_negative_orders"


class Recorder(FakeListChatModel):
    prompts: list[str] = Field(default_factory=list)

    def _call(self, messages, **kwargs):
        self.prompts.append(messages[0].content)
        return "业务摘要：12-23 笔记本，剔除美容，亏损 21409 元，待核对基线。"


def setup_stack(tmp_path, cap=1_000_000):
    model = Recorder(responses=["unused"], profile={"max_input_tokens": cap})
    mw = harden_summarization_middleware(
        create_summarization_middleware(model, FilesystemBackend(root_dir=tmp_path, virtual_mode=True))
    )
    mw._harness_auto_context_defaults = True
    return model, mw


def history(size, *, name=NAME):
    args = {"date": "12-23", "exclude": "美容"}
    return [
        HumanMessage(content="目标：核对笔记本负毛利，待核对基线"),
        AIMessage(content="", tool_calls=[{"id": "query", "name": name, "args": args}]),
        ToolMessage(content="亏损 21409 元", tool_call_id="query", name=name),
        *[AIMessage(content="x" * 4000) for _ in range(size)],
        HumanMessage(content="继续核对口径"),
    ]


@pytest.mark.parametrize("count,compact", [(80, False), (105, True), (310, True)])
def test_query_summary_retains_goal_and_raw_history(tmp_path, count, compact):
    model, mw = setup_stack(tmp_path)
    messages = history(count)
    request = ModelRequest(model=model, messages=messages, state={"messages": messages})
    seen = []

    def handler(req):
        seen.append(req)
        return ModelResponse(result=[AIMessage(content="ok")])

    response = mw.wrap_model_call(request, handler)
    assert bool(model.prompts) == compact
    assert seen[0].messages[-1].content == "继续核对口径"
    assert model.profile["max_input_tokens"] == 1_000_000
    if compact:
        assert mw._count_tokens(seen[0].messages, None, []) <= 30_000
        assert "21409" in seen[0].messages[0].content
        prompts = "".join(model.prompts)
        assert all(word in prompts for word in ("12-23", "美容", "21409", "待核对基线", "units", "filters"))
        event = response.command.update["_summarization_event"]
        assert event["file_path"] and event["coverage_version"] == 2
        assert (tmp_path / event["file_path"].lstrip("/")).is_file()
        assert len(messages) == count + 4 and "目标" in messages[0].content
        assert "messages" not in response.command.update
        # Only the effective tail should count on the next step.
        before = len(model.prompts)
        mw.wrap_model_call(request.override(state={"messages": messages, "_summarization_event": event}), handler)
        assert len(model.prompts) == before
        assert all(len(prompt) < 500_000 for prompt in model.prompts)


@pytest.mark.asyncio
@pytest.mark.parametrize("size,offload", [(47, False), (64, True)])
async def test_blocks_are_recoverable_and_not_replaced_in_history(tmp_path, size, offload):
    model, mw = setup_stack(tmp_path)
    messages = history(size)
    raw = json.dumps({"data": {"total": 142, "list": [{"x": "value" * 30}] * 48, "summary": {"loss": -21409}}})
    messages[2].content = [{"type": "text", "text": raw}]
    request = ModelRequest(model=model, messages=messages, state={})
    handler = AsyncMock(return_value=ModelResponse(result=[]))
    for _ in range(2):
        await mw.awrap_model_call(request, handler)
        result = handler.await_args.args[0].messages[2]
        assert result.tool_call_id == "query"
        if offload:
            assert "large_tool_results" in result.text and "-21409" in result.text and "142" in result.text
            assert next(tmp_path.rglob("query")).read_text() == raw
            assert len(result.text) < 2000
        else:
            assert result.content == messages[2].content
    assert messages[2].content[0]["text"] == raw
    assert not model.prompts


@pytest.mark.asyncio
async def test_write_failure_keeps_original_result(tmp_path, monkeypatch):
    model, mw = setup_stack(tmp_path)
    messages = history(65)
    messages[2].content = "raw data" * 1200
    backend = mw._backend
    monkeypatch.setattr(backend, "awrite", AsyncMock(side_effect=OSError("offline")))
    handler = AsyncMock(return_value=ModelResponse(result=[]))
    await mw.awrap_model_call(ModelRequest(model=model, messages=messages, state={}), handler)
    backend.awrite.assert_awaited_once()
    assert handler.await_args.args[0].messages[2].content == messages[2].content


@pytest.mark.asyncio
async def test_final_budget_and_non_query_isolation(tmp_path):
    model, mw = setup_stack(tmp_path)
    guard = ContextBudgetGuardMiddleware()
    seen = []

    async def handler(req):
        seen.append(req)
        guard._check(req.override(messages=[HumanMessage(content="x" * 660000)]))
        return ModelResponse(result=[])

    with pytest.raises(ContextOverflowError):
        await mw.awrap_model_call(ModelRequest(model=model, messages=history(101), state={}), handler)
    assert model.prompts and len(seen[0].messages) < 100
    before = len(model.prompts)
    await mw.awrap_model_call(ModelRequest(model=model, messages=history(170, name="read_file"), state={}), handler)
    assert len(seen[1].messages) == 174 and len(model.prompts) == before


def test_chinese_query_uses_the_same_conservative_budget_as_the_final_guard(tmp_path):
    from octop_harness.context_usage import breakdown_from_model_request

    model, mw = setup_stack(tmp_path)
    messages = history(0)
    messages[3:3] = [AIMessage(content="中文报表" * 1000) for _ in range(44)]
    request = ModelRequest(model=model, messages=messages, state={}, system_prompt="业务规则" * 1000)
    assert sum(breakdown_from_model_request(request).values()) > 100_000
    received = []

    def handler(req):
        received.append(req)
        return ModelResponse(result=[])

    mw.wrap_model_call(request, handler)
    assert model.prompts
    assert sum(breakdown_from_model_request(received[0]).values()) <= 30_000


def test_small_route_and_mixed_media_do_not_lose_content(tmp_path):
    model, mw = setup_stack(tmp_path, cap=32000)
    messages = history(19)
    messages[2].content = [
        {"type": "text", "text": "evidence" * 700},
        {"type": "image_url", "image_url": {"url": "https://example.invalid/image.png"}},
    ]
    received = []

    def handler(req):
        received.extend(req.messages)
        return ModelResponse(result=[])

    mw.wrap_model_call(ModelRequest(model=model, messages=messages, state={}), handler)
    assert not model.prompts
    assert received[2].content == messages[2].content
    assert not list(tmp_path.rglob("query"))


def test_unsplittable_input_is_rejected_before_model_call(tmp_path):
    model, mw = setup_stack(tmp_path)
    messages = history(1)
    messages[-1].content = "x" * 700000
    with pytest.raises(ContextOverflowError):
        mw.wrap_model_call(
            ModelRequest(model=model, messages=messages, state={}), lambda _: pytest.fail("oversized request escaped")
        )
    assert len(messages[-1].content) == 700000


@pytest.mark.asyncio
async def test_multi_turn_table_pressure_does_not_reinject_raw_rows(tmp_path):
    from octop_harness.context_usage import breakdown_from_model_request

    model, mw = setup_stack(tmp_path)
    messages = [HumanMessage(content="核对报表")]
    for i in range(75):
        call_id = f"call-{i}"
        messages.extend(
            [
                AIMessage(content="", tool_calls=[{"id": call_id, "name": NAME, "args": {"page": i}}]),
                ToolMessage(content=[{"type": "text", "text": "raw" * 1800}], tool_call_id=call_id, name=NAME),
                AIMessage(content="本页已核对。" * 100),
            ]
        )
    state = {"messages": messages}
    seen = []

    async def handler(req):
        seen.append(sum(breakdown_from_model_request(req).values()))
        return ModelResponse(result=[])

    for _ in range(3):
        messages.append(HumanMessage(content="继续说明"))
        response = await mw.awrap_model_call(ModelRequest(model=model, messages=messages, state=state), handler)
        if getattr(response, "command", None):
            state.update(response.command.update)
        messages.append(AIMessage(content="已核对"))
    assert all(size <= 30_000 for size in seen), seen
    assert "_summarization_event" in state
    assert len(model.prompts) == 1
    assert messages[2].content[0]["text"] == "raw" * 1800


@pytest.mark.asyncio
async def test_query_archive_failure_does_not_install_inaccessible_checkpoint(tmp_path):
    model, mw = setup_stack(tmp_path)
    messages = history(102)
    mw._aoffload_to_backend = AsyncMock(return_value=None)
    state = {"messages": messages}
    with pytest.warns(UserWarning, match="Offloading conversation history"):
        response = await mw.awrap_model_call(
            ModelRequest(model=model, messages=messages, state=state),
            AsyncMock(return_value=ModelResponse(result=[AIMessage(content="ok")])),
        )
    assert not getattr(response, "command", None)
    assert len(state["messages"]) == 106
    assert "_summarization_event" not in state


@pytest.mark.asyncio
async def test_business_and_document_calls_share_no_policy(tmp_path):
    import asyncio

    model, mw = setup_stack(tmp_path)

    async def measure(name):
        observed = []

        async def handler(req):
            await asyncio.sleep(0)
            observed.append((len(req.messages), getattr(req.model, "_harness_query_budget", None)))
            return ModelResponse(result=[])

        await mw.awrap_model_call(ModelRequest(model=model, messages=history(101, name=name), state={}), handler)
        return observed[0]

    query, document = await asyncio.gather(measure(NAME), measure("read_file"))
    assert query[0] < 32 and query[1].maximum == 150000
    assert document == (105, None)
    assert not hasattr(model, "_harness_query_budget")
    assert not hasattr(mw, "_query_budget")
