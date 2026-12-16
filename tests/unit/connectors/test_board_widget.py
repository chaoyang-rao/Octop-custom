"""The widget model controls bindings, not business data or code."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from octop.infra.connectors.board_widget import generate_widget

COLUMNS = ["阶段", "积压量", "变化量", "完成率"]
NUMERIC = COLUMNS[1:]
FLOW = {"kind": "flow", "label": "阶段", "value": "积压量", "color": "blue"}


def models(*blocks, **extra):
    result = {"title": "积压分析", "blocks": blocks, **extra}
    invoke = AsyncMock(return_value=json.dumps(result, ensure_ascii=False))
    return SimpleNamespace(get=lambda _: SimpleNamespace(ainvoke_text=invoke), invoke=invoke)


async def test_widget_matches_schema_and_only_uses_explicit_numbers():
    model = models(
        {**FLOW, "highlight": {"op": "gt", "value": 2000, "color": "red"}},
        {"kind": "rank", "value": "变化量", "label": "阶段", "color": "teal"},
        {"kind": "meter", "value": "积压量", "target": 10000},
        {"kind": "signal", "value": "变化量", "highlight": {"op": "lt", "value": -3.5}},
        {"kind": "summary", "value": "积压量", "aggregate": "sum"},
        layout="grid",
    )
    prompt = "显示各阶段积压流程，超过 2,000 标红，排名变化量，并显示目标为 1 万的进度。变化量低于 -3.5 标红，另显示积压合计。"
    spec = await generate_widget(model, prompt, COLUMNS, NUMERIC, "zh")
    assert spec.layout == "grid" and len(spec.blocks) == 5
    assert spec.blocks[0].highlight.value == 2000
    assert spec.blocks[1].order == "desc"
    assert spec.blocks[2].target == 10000
    assert spec.blocks[3].highlight.value == -3.5
    assert json.loads(model.invoke.await_args.args[0]) == {
        "request": prompt,
        "context": {"columns": COLUMNS, "numeric": NUMERIC},
    }


@pytest.mark.parametrize(
    "invalid",
    [
        {"value": "虚构字段"},
        {"label": "未知字段"},
        {"value": "阶段"},
        {"kind": "html"},
        {"color": "url(example)"},
        {"events": "eval(code)"},
        {"rows": [["A", 100]]},
        {"target": -2},
        {"target": 100},
        {"kind": "meter", "target": 110},
        {"highlight": {"op": "gte", "value": 99}},
        {"highlight": {"op": "run", "value": 100}},
        {"highlight": {"op": "lt", "value": "100"}},
        {"highlight": {"op": "lt", "value": float("nan")}},
        {"aggregate": "sum", "value": "完成率"},
    ],
)
async def test_widget_rejects_unknown_bindings_code_and_unrequested_rules(invalid):
    with pytest.raises(ValueError):
        await generate_widget(models(FLOW | invalid), "阈值为 100", COLUMNS, NUMERIC, "zh")


@pytest.mark.parametrize(
    "extra",
    [{"title": "通过率99%"}, {"title": "<script>alert()</script>"}, {"script": "arbitrary code"}],
)
async def test_widget_does_not_accept_literal_content(extra):
    with pytest.raises(ValueError):
        await generate_widget(models(FLOW, **extra), "状态图", COLUMNS, NUMERIC, "zh")


async def test_widget_rejects_bad_input_schema_before_model_call():
    model = models(FLOW)
    for columns, numeric in [(COLUMNS, ["missing"]), (COLUMNS + COLUMNS, NUMERIC), ([], [])]:
        with pytest.raises(ValueError):
            await generate_widget(model, "flow", columns, numeric, "en")
    model.invoke.assert_not_awaited()
