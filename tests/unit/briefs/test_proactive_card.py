"""Unit tests for Phase 3 proactive advisor Feishu cards, brief Top-3 embed, and control-plane API."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from octop.api.deps import current_user, get_server
from octop.api.routers import user_briefs as user_briefs_router
from octop.infra.briefs.card import (
    CARD_MAX_BYTES,
    COLOR_ANOMALY,
    COLOR_FINDINGS,
    COLOR_HEALTH,
    COLOR_INFO,
    COLOR_MEMORY,
    COLOR_MUTED,
    COLOR_SUCCESS,
    COLOR_WEEKLY,
    BriefMetric,
    BriefPresentation,
    BriefSection,
    build_brief_card,
    iter_card_nodes,
    render_brief_fallback,
)
from octop.infra.briefs.proactive_card import (
    MAX_PROACTIVE_BUTTONS,
    PROACTIVE_ACTION_ACCEPT_SOURCE,
    PROACTIVE_ACTION_DONE,
    PROACTIVE_ACTION_EXPAND,
    PROACTIVE_ACTION_MEMORY_DISABLE,
    PROACTIVE_ACTION_MEMORY_KEEP,
    PROACTIVE_ACTION_MUTE_CATEGORY,
    PROACTIVE_ACTION_MUTE_SOURCE,
    PROACTIVE_CARD_ACTION_KIND,
    PROACTIVE_CARD_MAX_BYTES,
    PROACTIVE_CARD_VERSION,
    build_proactive_action_result_card,
    build_proactive_card,
    proactive_action_value,
    render_proactive_fallback,
    sanitize_proactive_text,
)
from octop.infra.briefs.runner import DailyBriefService

_BIZ_DATE = "2026-12-28"

_ALL_TOKENS = {
    PROACTIVE_ACTION_EXPAND: "tok_expand_opaque_1",
    PROACTIVE_ACTION_DONE: "tok_done_opaque_1",
    PROACTIVE_ACTION_MUTE_CATEGORY: "tok_mute_cat_opaque_1",
    PROACTIVE_ACTION_MUTE_SOURCE: "tok_mute_src_opaque_1",
    PROACTIVE_ACTION_ACCEPT_SOURCE: "tok_accept_src_opaque_1",
    PROACTIVE_ACTION_MEMORY_KEEP: "tok_mem_keep_opaque_1",
    PROACTIVE_ACTION_MEMORY_DISABLE: "tok_mem_disable_opaque_1",
}


@dataclass
class _FindingDC:
    finding_id: str
    scenario_code: str
    category: str
    priority: str
    source_id: str
    source_name: str
    title: str
    summary: str
    draft_markdown: str = ""
    evidence_meta: dict[str, Any] = field(default_factory=dict)
    status: str = "active"


def _base_brief() -> BriefPresentation:
    return BriefPresentation(
        expert_name="售后质量",
        preference="",
        sections=[
            BriefSection(
                "stable",
                [BriefMetric("返修率", ["0.8%，环比持平"])],
            )
        ],
        notes=["📅 售后质量：截至 12-27，数据齐全"],
    )


def _assert_feishu_json10_card(card: dict[str, Any]) -> None:
    assert json.loads(json.dumps(card, ensure_ascii=False)) == card
    assert "schema" not in card
    assert card["config"]["wide_screen_mode"] is True
    assert card["config"]["update_multi"] is True
    assert card["config"]["enable_forward"] is False
    assert card["header"]["title"]["tag"] == "plain_text"
    assert isinstance(card["elements"], list) and card["elements"]
    boxes = [elem for elem in card["elements"] if elem.get("tag") == "column_set"]
    assert boxes and all(box.get("background_style") for box in boxes)
    raw_bytes = len(json.dumps(card, ensure_ascii=False).encode("utf-8"))
    assert raw_bytes <= PROACTIVE_CARD_MAX_BYTES


def _extract_actions(card: dict[str, Any]) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    for elem in iter_card_nodes(card["elements"]):
        if elem.get("tag") == "action":
            actions.extend(elem.get("actions", []))
    return actions


@pytest.mark.parametrize(
    "scenario,priority,expected_template",
    [
        ("R1", "P0", "red"),
        ("R4", "P0", "red"),
        ("R7", "P1", "orange"),
        ("C2", "P1", "orange"),
    ],
)
def test_risk_outage_auth_card_layout_and_button_contract(
    scenario: str, priority: str, expected_template: str
) -> None:
    finding = {
        "finding_id": "pf_risk_001",
        "scenario_code": scenario,
        "category": "risk",
        "priority": priority,
        "source_id": "mcp_spms",
        "source_name": "供应商绩效专家 · 2a48f3dd",
        "title": "交付时效连续 2 天超红线",
        "summary": "外部供应商平均交付时效 3.2 天，较昨日增加 0.8 天，触发 P0 阈值。",
        "draft_markdown": "建议立即复核 TOP 3 延期供应商。",
        "evidence_meta": {
            "watermark": "2026-12-27 23:00",
            "completeness": "complete",
            "watermark_status": "unknown_external_mcp",
            "source_refs": ["SPMS 交付报表"],
            "memory_refs": ["上周复盘：交付红线为 2.5 天"],
        },
        "status": "active",
    }

    card = build_proactive_card(finding, action_tokens=_ALL_TOKENS)
    _assert_feishu_json10_card(card)
    assert card["header"]["template"] == expected_template
    assert card["elements"][0]["background_style"] == COLOR_ANOMALY
    serialized = json.dumps(card, ensure_ascii=False)
    assert "2a48f3dd" not in serialized
    assert "外部新 MCP（口径待核）" in serialized

    buttons = _extract_actions(card)
    assert len(buttons) == MAX_PROACTIVE_BUTTONS
    assert [b["text"]["content"] for b in buttons] == [
        "📄 展开详情",
        "✅ 已搞定",
        "🔕 不再提醒此类",
        "🚫 排除此业务源",
    ]
    for btn in buttons:
        val = btn["value"]
        assert set(val.keys()) == {"kind", "action", "action_id", "finding_id", "card_version"}
        assert val["kind"] == PROACTIVE_CARD_ACTION_KIND
        assert val["finding_id"] == "pf_risk_001"
        assert val["card_version"] == PROACTIVE_CARD_VERSION
        assert val["action_id"] == _ALL_TOKENS[val["action"]]
        assert "user_id" not in val
        assert "交付时效" not in json.dumps(val, ensure_ascii=False)


def test_missing_or_partial_action_tokens_omits_unissued_buttons() -> None:
    finding = {
        "finding_id": "pf_no_tok_1",
        "scenario_code": "R1",
        "category": "risk",
        "priority": "P0",
        "source_id": "mcp_spms",
        "source_name": "售后质量",
        "title": "异常指标",
        "summary": "退货率 3.1%。",
    }
    # No tokens issued -> no buttons and no empty action bar; never fabricates predictable tokens.
    no_btn_card = build_proactive_card(finding)
    _assert_feishu_json10_card(no_btn_card)
    assert _extract_actions(no_btn_card) == []
    assert all(elem.get("tag") != "action" for elem in no_btn_card["elements"])
    assert "act_pf_no_tok_1" not in json.dumps(no_btn_card, ensure_ascii=False)

    # Partial tokens issued -> only those actions are rendered.
    partial_card = build_proactive_card(
        finding,
        action_tokens={
            PROACTIVE_ACTION_EXPAND: "tok_only_expand",
            PROACTIVE_ACTION_DONE: "   ",
        },
    )
    _assert_feishu_json10_card(partial_card)
    buttons = _extract_actions(partial_card)
    assert len(buttons) == 1
    assert buttons[0]["value"]["action"] == PROACTIVE_ACTION_EXPAND
    assert buttons[0]["value"]["action_id"] == "tok_only_expand"


def test_unfinished_c7_card_layout_accepts_dataclass() -> None:
    finding = _FindingDC(
        finding_id="pf_c7_002",
        scenario_code="C7",
        category="loop",
        priority="P2",
        source_id="feishu_docs",
        source_name="周报草稿箱",
        title="Q4 质退复盘纪要未发出",
        summary="上午 10:40 讨论停在根因归类段落，尚缺责任人与截止日。",
        draft_markdown="## 待补齐项\n- 根因分类：待确认 2 项\n- 责任人：待指定",
        evidence_meta={"collected_at": "2026-12-27 11:30"},
    )
    card = build_proactive_card(finding, action_tokens=_ALL_TOKENS)
    _assert_feishu_json10_card(card)
    assert card["header"]["template"] == "blue"
    assert card["elements"][0]["background_style"] == COLOR_FINDINGS
    serialized = json.dumps(card, ensure_ascii=False)
    assert "上午这件事停在这里" in serialized
    assert "草稿预览" in serialized
    buttons = _extract_actions(card)
    assert len(buttons) == 4
    assert buttons[0]["text"]["content"] == "📄 展开草稿"
    assert buttons[0]["value"]["action"] == PROACTIVE_ACTION_EXPAND


def test_r6_vs_e3_day_one_health_check_only_e3_shows_accept_source() -> None:
    base_finding = {
        "finding_id": "pf_mcp_003",
        "category": "efficiency",
        "priority": "P2",
        "source_id": "mcp_erp_new",
        "source_name": "同事新接入 ERP MCP",
        "title": "新业务源已完成只读探针体检",
        "summary": "发现 8 个只读查询工具，可用于日常异常巡检。",
        "evidence_meta": {
            "readonly_ratio": "80%（8/10 个只读工具）",
            "watermark_supported": False,
            "probe_result": "探针连通通过，未检测到写操作暴露",
            "watermark_status": "unknown_external_mcp",
        },
    }

    # E3 shows accept_source button.
    e3_card = build_proactive_card(
        {**base_finding, "scenario_code": "E3"}, action_tokens=_ALL_TOKENS
    )
    _assert_feishu_json10_card(e3_card)
    assert e3_card["header"]["template"] == "turquoise"
    assert e3_card["elements"][0]["background_style"] == COLOR_HEALTH
    serialized_e3 = json.dumps(e3_card, ensure_ascii=False)
    assert "只读工具占比" in serialized_e3
    assert "水位线支持" in serialized_e3
    assert "外部新 MCP（口径待核）" in serialized_e3
    e3_buttons = _extract_actions(e3_card)
    assert [b["value"]["action"] for b in e3_buttons] == [
        PROACTIVE_ACTION_ACCEPT_SOURCE,
        PROACTIVE_ACTION_MUTE_SOURCE,
        PROACTIVE_ACTION_EXPAND,
    ]
    assert [b["text"]["content"] for b in e3_buttons] == [
        "✅ 纳入主动发现",
        "🚫 排除此业务源",
        "📄 展开体检详情",
    ]

    # R6 keeps day-one health check layout, but MUST NOT show accept_source button.
    r6_card = build_proactive_card(
        {**base_finding, "scenario_code": "R6"}, action_tokens=_ALL_TOKENS
    )
    _assert_feishu_json10_card(r6_card)
    assert r6_card["header"]["template"] == "turquoise"
    assert r6_card["elements"][0]["background_style"] == COLOR_HEALTH
    assert "只读工具占比" in json.dumps(r6_card, ensure_ascii=False)
    r6_actions = [b["value"]["action"] for b in _extract_actions(r6_card)]
    assert PROACTIVE_ACTION_ACCEPT_SOURCE not in r6_actions
    assert r6_actions == [
        PROACTIVE_ACTION_EXPAND,
        PROACTIVE_ACTION_DONE,
        PROACTIVE_ACTION_MUTE_CATEGORY,
        PROACTIVE_ACTION_MUTE_SOURCE,
    ]

    r6_expanded = build_proactive_action_result_card(
        {**base_finding, "scenario_code": "R6"},
        action=PROACTIVE_ACTION_EXPAND,
        action_tokens=_ALL_TOKENS,
    )
    assert PROACTIVE_ACTION_ACCEPT_SOURCE not in [
        b["value"]["action"] for b in _extract_actions(r6_expanded)
    ]


def test_post_action_cards_and_24kb_truncation_cap() -> None:
    huge_draft = "## 完整分析草稿\n" + ("交付延迟明细：华东仓延迟 2 天，涉及 18 单。\n" * 1200)
    finding = {
        "finding_id": "pf_expand_004",
        "scenario_code": "R1",
        "category": "risk",
        "priority": "P0",
        "source_id": "mcp_spms",
        "source_name": "售后质量",
        "title": "退货率异动",
        "summary": "今日退货率 3.4%，环比上升 1.1pp。",
        "draft_markdown": huge_draft,
        "evidence_meta": {
            "watermark": "2026-12-27 08:00",
            "source_refs": ["售后看板日报"],
            "memory_refs": ["历史经验：大促后次周易回升"],
        },
    }
    expanded = build_proactive_action_result_card(
        finding, action=PROACTIVE_ACTION_EXPAND, action_tokens=_ALL_TOKENS
    )
    _assert_feishu_json10_card(expanded)
    raw = json.dumps(expanded, ensure_ascii=False)
    assert len(raw.encode("utf-8")) <= PROACTIVE_CARD_MAX_BYTES
    assert "内容过长已截断" in raw
    assert "证据来源" in raw
    assert "关联记忆" in raw
    exp_actions = [b["value"]["action"] for b in _extract_actions(expanded)]
    assert PROACTIVE_ACTION_EXPAND not in exp_actions
    assert exp_actions == [
        PROACTIVE_ACTION_DONE,
        PROACTIVE_ACTION_MUTE_CATEGORY,
        PROACTIVE_ACTION_MUTE_SOURCE,
    ]

    done_card = build_proactive_action_result_card(finding, action=PROACTIVE_ACTION_DONE)
    _assert_feishu_json10_card(done_card)
    assert done_card["header"]["template"] == "green"
    assert done_card["elements"][0]["background_style"] == COLOR_SUCCESS
    assert done_card["header"]["title"]["content"] == "✅ 已标记搞定，不再追问"
    assert _extract_actions(done_card) == []

    mute_cat = build_proactive_action_result_card(finding, action=PROACTIVE_ACTION_MUTE_CATEGORY)
    _assert_feishu_json10_card(mute_cat)
    assert mute_cat["header"]["template"] == "grey"
    assert mute_cat["elements"][0]["background_style"] == COLOR_MUTED
    assert mute_cat["header"]["title"]["content"] == "🔕 已静音此类提醒，可随时在面板恢复"
    assert _extract_actions(mute_cat) == []

    mute_src = build_proactive_action_result_card(finding, action=PROACTIVE_ACTION_MUTE_SOURCE)
    _assert_feishu_json10_card(mute_src)
    assert mute_src["header"]["template"] == "grey"
    assert mute_src["header"]["title"]["content"] == "🚫 已排除该业务源的主动提醒"
    assert _extract_actions(mute_src) == []

    accept_src = build_proactive_action_result_card(finding, action=PROACTIVE_ACTION_ACCEPT_SOURCE)
    _assert_feishu_json10_card(accept_src)
    assert accept_src["header"]["template"] == "green"
    assert accept_src["header"]["title"]["content"] == "✅ 已纳入每日主动发现范围"
    assert _extract_actions(accept_src) == []


def test_long_dirty_source_name_is_sanitized_and_capped_under_24kb() -> None:
    huge_dirty_source = (
        "售后看板 _time_meta={k:1} 550e8400-e29b-41d4-a716-446655440000 "
        "deadbeef1234567890abcd "
        + ("超长业务源名称" * 2000)
        + "\nTraceback (most recent call last):\n"
        '  File "/srv/secret.py", line 10, in x\n'
        "RuntimeError: boom"
    )
    finding = {
        "finding_id": "pf_long_src_1",
        "scenario_code": "R1",
        "category": "risk",
        "priority": "P0",
        "source_id": "s_long",
        "source_name": huge_dirty_source,
        "title": "源名超长测试 " + ("标题" * 200),
        "summary": "摘要测试 " + ("波动 2 天 " * 500),
        "evidence_meta": {"watermark": "2026-12-27 09:00"},
    }
    for card in (
        build_proactive_card(finding, action_tokens=_ALL_TOKENS),
        build_proactive_action_result_card(
            finding, action=PROACTIVE_ACTION_EXPAND, action_tokens=_ALL_TOKENS
        ),
        build_proactive_action_result_card(finding, action=PROACTIVE_ACTION_DONE),
        build_proactive_action_result_card(finding, action=PROACTIVE_ACTION_MUTE_SOURCE),
        build_proactive_action_result_card(finding, action=PROACTIVE_ACTION_ACCEPT_SOURCE),
    ):
        _assert_feishu_json10_card(card)
        dumped = json.dumps(card, ensure_ascii=False)
        assert len(dumped.encode("utf-8")) <= PROACTIVE_CARD_MAX_BYTES
        for forbidden in (
            "Traceback",
            "secret.py",
            "_time_meta",
            "550e8400-e29b-41d4-a716-446655440000",
            "deadbeef1234567890abcd",
        ):
            assert forbidden not in dumped


def test_security_sanitization_strips_traceback_tags_hashes_and_bare_numbers() -> None:
    dirty = (
        "[ANOMALYZ] 我会先加载工具 schema，然后拉取数据。\n"
        "交付时效 2.6 天（内部追踪 550e8400-e29b-41d4-a716-446655440000 "
        "deadbeef1234567890abcd xxx_1a2b3c4d5e6f foo_a1b2c3d4e5_bar 看板_a1b2c3d4e5f6）。\n"
        "internal_id=987654321\n"
        "0.09\n"
        '行内报错：Traceback (most recent call last): File "/app/inline.py", line 9, in go\n'
        "RuntimeError: inline secret\n\n"
        "保留正文：report_20261227 abc 正常，20261227 def 也保留。\n"
        "Traceback (most recent call last):\n"
        '  File "/app/src/worker.py", line 42, in run\n'
        "    raise RuntimeError('secret db fail')\n"
        "RuntimeError: secret db fail\n"
    )
    cleaned = sanitize_proactive_text(dirty)
    assert "交付时效 2.6 天" in cleaned
    assert "report_20261227 abc" in cleaned
    assert "20261227 def" in cleaned
    for forbidden in (
        "Traceback",
        "worker.py",
        "inline.py",
        "RuntimeError",
        "[ANOMALY",
        "schema",
        "550e8400-e29b-41d4-a716-446655440000",
        "deadbeef1234567890abcd",
        "xxx_1a2b3c4d5e6f",
        "1a2b3c4d5e6f",
        "a1b2c3d4e5",
        "a1b2c3d4e5f6",
        "internal_id",
        "0.09",
    ):
        assert forbidden not in cleaned

    finding = {
        "finding_id": "pf_clean_005",
        "scenario_code": "R1",
        "category": "risk",
        "priority": "P0",
        "source_id": "s1",
        "source_name": "风控专家 · a1b2c3d4",
        "title": "[ANOMALY] 异常波动",
        "summary": dirty,
    }
    card = build_proactive_card(finding, action_tokens=_ALL_TOKENS)
    raw = json.dumps(card, ensure_ascii=False)
    assert "Traceback" not in raw
    assert "[ANOMALY" not in raw
    assert "a1b2c3d4" not in raw
    assert "deadbeef1234567890abcd" not in raw
    assert "Traceback" not in render_proactive_fallback(finding)


def test_proactive_action_value_rejects_invalid_inputs() -> None:
    with pytest.raises(ValueError, match="unsupported"):
        proactive_action_value(action="drop_table", action_id="a1", finding_id="f1")
    with pytest.raises(ValueError, match="action_id"):
        proactive_action_value(action=PROACTIVE_ACTION_DONE, action_id=" ", finding_id="f1")
    with pytest.raises(ValueError, match="finding_id"):
        proactive_action_value(action=PROACTIVE_ACTION_DONE, action_id="a1", finding_id="")


def test_daily_brief_embeds_top3_proactive_findings_and_degrades_cleanly() -> None:
    brief = _base_brief()
    baseline = build_brief_card(brief, biz_date=_BIZ_DATE, has_anomaly=False)
    assert (
        build_brief_card(brief, biz_date=_BIZ_DATE, has_anomaly=False, proactive_findings=None)
        == baseline
    )
    assert (
        build_brief_card(brief, biz_date=_BIZ_DATE, has_anomaly=False, proactive_findings=[])
        == baseline
    )

    findings = [
        {
            "finding_id": f"pf_{i}",
            "priority": prio,
            "source_name": f"源{i}",
            "title": f"发现{i}",
            "summary": f"核心变化 {i} 次",
        }
        for i, prio in enumerate(["P0", "P1", "P2", "P3", "P3"], start=1)
    ]
    enriched = build_brief_card(
        brief, biz_date=_BIZ_DATE, has_anomaly=False, proactive_findings=findings
    )
    raw = json.dumps(enriched, ensure_ascii=False)
    assert "💡 **今日幕僚发现**" in raw
    assert "🔴 **源1**" in raw
    assert "🟠 **源2**" in raw
    assert "🟡 **源3**" in raw
    assert "源4" not in raw
    assert "源5" not in raw
    assert "另有 2 条幕僚发现" in raw
    assert "今日幕僚发现" in render_brief_fallback(
        brief, biz_date=_BIZ_DATE, has_anomaly=False, proactive_findings=findings
    )

    # Invalid Unicode (lone surrogate) in proactive findings MUST roll back with zero pollution.
    surrogate_card = build_brief_card(
        brief,
        biz_date=_BIZ_DATE,
        has_anomaly=False,
        proactive_findings=[
            {
                "finding_id": "pf_bad_u",
                "priority": "P0",
                "source_name": "异常源\ud800",
                "title": "含孤立代理项\udfff",
                "summary": "测试回滚",
            }
        ],
    )
    assert surrogate_card == baseline
    assert json.dumps(surrogate_card, ensure_ascii=False).encode("utf-8")

    # Even if renderer emits a lone surrogate block directly, original brief stays completely clean.
    with patch(
        "octop.infra.briefs.proactive_card.build_brief_proactive_elements",
        return_value=[{"tag": "div", "text": {"tag": "lark_md", "content": "坏字符\ud800"}}],
    ):
        rolled_back = build_brief_card(
            brief, biz_date=_BIZ_DATE, has_anomaly=False, proactive_findings=findings
        )
    assert rolled_back == baseline
    assert json.dumps(rolled_back, ensure_ascii=False).encode("utf-8")

    # Budget overflow (> 24 KB for enhanced brief with Top 3) falls back cleanly to exact base brief.
    near_24k_brief = BriefPresentation(
        expert_name="售后质量",
        preference="",
        sections=[
            BriefSection(
                "stable",
                [BriefMetric(f"指标{i}", ["数据正常 " + ("稳" * 184)]) for i in range(39)],
            )
        ],
        notes=["📅 售后质量：截至 12-27"],
    )
    near_24k_base = build_brief_card(near_24k_brief, biz_date=_BIZ_DATE, has_anomaly=False)
    base_24k_bytes = len(json.dumps(near_24k_base, ensure_ascii=False).encode("utf-8"))
    assert PROACTIVE_CARD_MAX_BYTES - 600 <= base_24k_bytes <= PROACTIVE_CARD_MAX_BYTES
    overflow_card = build_brief_card(
        near_24k_brief,
        biz_date=_BIZ_DATE,
        has_anomaly=False,
        proactive_findings=[
            {
                "finding_id": f"pf_ov_{i}",
                "priority": "P0",
                "source_name": f"超长业务源{i}",
                "title": "超预算发现" * 15,
                "summary": "详细说明" * 30,
            }
            for i in range(3)
        ],
    )
    assert overflow_card == near_24k_base
    assert "今日幕僚发现" not in json.dumps(overflow_card, ensure_ascii=False)

    # Pure base brief (without proactive_findings) still uses CARD_MAX_BYTES (28 KB) unchanged.
    pure_26k_brief = BriefPresentation(
        expert_name="售后质量",
        preference="",
        sections=[
            BriefSection(
                "stable",
                [BriefMetric(f"指标{i}", ["数据正常 " + ("稳" * 180)]) for i in range(44)],
            )
        ],
        notes=["📅 售后质量：截至 12-27"],
    )
    pure_26k_card = build_brief_card(pure_26k_brief, biz_date=_BIZ_DATE, has_anomaly=False)
    pure_26k_bytes = len(json.dumps(pure_26k_card, ensure_ascii=False).encode("utf-8"))
    assert PROACTIVE_CARD_MAX_BYTES < pure_26k_bytes <= CARD_MAX_BYTES

    # Broken iterable / bool degrades cleanly to baseline.
    class _BrokenList:
        def __bool__(self) -> bool:
            return True

        def __iter__(self) -> Any:
            raise RuntimeError("boom during iteration")

    assert (
        build_brief_card(
            brief,
            biz_date=_BIZ_DATE,
            has_anomaly=False,
            proactive_findings=_BrokenList(),  # type: ignore[arg-type]
        )
        == baseline
    )


def test_proactive_control_plane_api_validation_and_unavailable_db() -> None:
    app = FastAPI()
    app.include_router(user_briefs_router.router, prefix="/api")
    app.dependency_overrides[current_user] = lambda: SimpleNamespace(id=101, is_admin=False)
    app.dependency_overrides[get_server] = lambda: SimpleNamespace(services=None)
    client = TestClient(app)

    assert client.get("/api/briefs/proactive/findings?status=invalid_state").status_code == 400
    assert client.get("/api/briefs/proactive/findings?limit=201").status_code == 422
    assert client.get("/api/briefs/proactive/rules?hub_agent_id=").status_code == 422
    assert client.get("/api/briefs/proactive/findings").status_code == 503
    assert client.get("/api/briefs/proactive/rules").status_code == 503
    assert client.delete("/api/briefs/proactive/rules/rule_1").status_code == 503


def test_e5_memory_health_card_and_memory_action_result_cards() -> None:
    finding = {
        "finding_id": "pf_e5_001",
        "scenario_code": "E5",
        "category": "efficiency",
        "priority": "P3",
        "source_id": "proactive_memory_guard",
        "source_name": "记忆体检",
        "title": "周日记忆体检：待核实/过期 2 条",
        "summary": "发现 1 条已过期、1 条待核实（展示 Top 2 条）。",
        "draft_markdown": "1. 【业务快照】华东仓结案量 128 单\n2. 【进行中事项】华南仓方案待确认",
        "evidence_meta": {
            "watermark": "2026-12-27 10:00",
            "panel_url": "https://octop.internal/memory",
            "memory_refs": [
                "业务快照：华东仓结案量 128 单 deadbeef1234567890abcd",
                "进行中事项：华南仓方案待确认",
            ],
            "memory_items": [
                {
                    "fact_type": "业务快照",
                    "summary": "华东仓结案量 128 单",
                    "written_date": "2026-12-25",
                    "reason": "业务快照已跨日，需重新读取最新业务源",
                },
                {
                    "fact_type": "进行中事项",
                    "summary": "华南仓方案待确认",
                    "written_date": "2026-12-15",
                    "reason": "距上次核验已超 7 天",
                },
            ],
        },
    }

    card = build_proactive_card(finding, action_tokens=_ALL_TOKENS)
    _assert_feishu_json10_card(card)
    assert card["header"]["template"] == "indigo"
    assert card["elements"][0]["background_style"] == COLOR_MEMORY
    serialized = json.dumps(card, ensure_ascii=False)
    assert "华东仓结案量 128 单" in serialized
    assert "🧠 本条参考了 2 条记忆" in serialized
    assert "deadbeef1234567890abcd" not in serialized

    buttons = _extract_actions(card)
    assert len(buttons) == 4
    assert [b["text"]["content"] for b in buttons] == [
        "✅ 仍有效",
        "🗑️ 已过时停用",
        "📄 展开详情",
        "🧭 查看记忆面板",
    ]
    assert buttons[0]["value"]["action"] == PROACTIVE_ACTION_MEMORY_KEEP
    assert buttons[1]["value"]["action"] == PROACTIVE_ACTION_MEMORY_DISABLE
    assert buttons[2]["value"]["action"] == PROACTIVE_ACTION_EXPAND
    assert buttons[3]["url"] == "https://octop.internal/memory"

    # Unissued action_tokens omits callback buttons; javascript: URL is rejected.
    no_tok = build_proactive_card(
        {
            **finding,
            "evidence_meta": {**finding["evidence_meta"], "panel_url": "javascript:alert(1)"},
        }
    )
    _assert_feishu_json10_card(no_tok)
    assert _extract_actions(no_tok) == []

    keep_card = build_proactive_action_result_card(finding, action=PROACTIVE_ACTION_MEMORY_KEEP)
    _assert_feishu_json10_card(keep_card)
    assert keep_card["header"]["template"] == "green"
    assert "仍有效" in keep_card["header"]["title"]["content"]
    assert _extract_actions(keep_card) == []

    disable_card = build_proactive_action_result_card(
        finding, action=PROACTIVE_ACTION_MEMORY_DISABLE
    )
    _assert_feishu_json10_card(disable_card)
    assert disable_card["header"]["template"] == "grey"
    assert "已停用过期记忆" in disable_card["header"]["title"]["content"]
    assert _extract_actions(disable_card) == []


def test_c5_pre_meeting_and_o5_e4_weekly_cards_with_memory_footer() -> None:
    c5 = {
        "finding_id": "pf_c5_001",
        "scenario_code": "C5",
        "category": "loop",
        "priority": "P2",
        "source_id": "feishu_calendar",
        "source_name": "会前智能备忘",
        "title": "会前备忘：售后质量周例会",
        "summary": "将于 10:00 开始，关联 1 场历史妙记与 2 项今日业务指标。",
        "draft_markdown": "**上次相关会议结论**\n- 华东仓返修率压降至 0.8%\n**今日最新相关业务指标**\n- 返修率：0.92%",
        "evidence_meta": {
            "watermark": "2026-12-28 08:00",
            "memory_refs": ["长期偏好：周会重点盯返修率"],
        },
    }
    c5_card = build_proactive_card(c5, action_tokens=_ALL_TOKENS)
    _assert_feishu_json10_card(c5_card)
    assert c5_card["header"]["template"] == "wathet"
    assert c5_card["elements"][0]["background_style"] == COLOR_INFO
    assert "会前要点速览" in json.dumps(c5_card, ensure_ascii=False)
    assert "🧠 本条参考了 1 条记忆" in json.dumps(c5_card, ensure_ascii=False)
    assert _extract_actions(c5_card)[0]["text"]["content"] == "📄 展开备忘"

    for code, expected_template, expected_preview in (
        ("O5", "purple", "周度复盘预览"),
        ("E4", "blue", "周报素材预览"),
    ):
        weekly = {
            "finding_id": f"pf_{code.lower()}_1",
            "scenario_code": code,
            "category": "opportunity" if code == "O5" else "efficiency",
            "priority": "P3",
            "source_id": "weekly_synthesizer",
            "source_name": "周度复盘" if code == "O5" else "周报素材预写",
            "title": "本周复盘摘要" if code == "O5" else "周五周报素材预写",
            "summary": "已汇总本周重点推进与关键数据。",
            "draft_markdown": "**一、本周重点推进**\n- 完成华东仓复检流程优化\n**二、关键数据**\n- 返修率 0.9%（来源：售后质量 12-24）",
            "evidence_meta": {"watermark": "2026-12-25 16:00"},
        }
        w_card = build_proactive_card(weekly, action_tokens=_ALL_TOKENS)
        _assert_feishu_json10_card(w_card)
        assert w_card["header"]["template"] == expected_template
        assert w_card["elements"][0]["background_style"] == (
            COLOR_WEEKLY if code == "O5" else COLOR_INFO
        )
        assert expected_preview in json.dumps(w_card, ensure_ascii=False)
        assert _extract_actions(w_card)[0]["text"]["content"] == "📄 展开完整草稿"


def test_memory_refs_footer_and_expanded_card_redact_plaintext_pii() -> None:
    finding = {
        "finding_id": "pf_pii_mem_1",
        "scenario_code": "R1",
        "category": "risk",
        "priority": "P1",
        "source_id": "mcp_spms",
        "source_name": "售后质量",
        "title": "退货率波动提醒",
        "summary": "华东仓退货率上升 0.6pp。",
        "draft_markdown": "建议复核重点 SKU。",
        "evidence_meta": {
            "watermark": "2026-12-28 08:00",
            "memory_refs": [
                "对接人邮箱 alice@example.com 电话 13812345678",
                "Bearer sk-secret1234567890abcdef 偏好按区域汇总",
            ],
        },
    }
    initial = build_proactive_card(finding, action_tokens=_ALL_TOKENS)
    expanded = build_proactive_action_result_card(
        finding, action=PROACTIVE_ACTION_EXPAND, action_tokens=_ALL_TOKENS
    )
    for card in (initial, expanded):
        _assert_feishu_json10_card(card)
        raw = json.dumps(card, ensure_ascii=False)
        assert "🧠 本条参考了 2 条记忆" in raw
        assert "alice@example.com" not in raw
        assert "13812345678" not in raw
        assert "sk-secret1234567890abcdef" not in raw
        assert "a***@example.com" in raw
        assert "138****5678" in raw


def test_e5_expanded_card_body_redacts_plaintext_pii() -> None:
    finding = {
        "finding_id": "pf_e5_pii_expand",
        "scenario_code": "E5",
        "category": "efficiency",
        "priority": "P3",
        "source_id": "proactive_memory_guard",
        "source_name": "记忆体检",
        "title": "周日记忆体检：待核实/过期 1 条",
        "summary": "待核实联系 bob@example.com（电话 13900001111）。",
        "draft_markdown": "1. 【进行中事项】联系 bob@example.com 或 13900001111 核对方案",
        "evidence_meta": {
            "watermark": "2026-12-27 10:00",
            "memory_refs": ["进行中事项：联系 bob@example.com"],
        },
    }
    initial = build_proactive_card(finding, action_tokens=_ALL_TOKENS)
    expanded = build_proactive_action_result_card(
        finding, action=PROACTIVE_ACTION_EXPAND, action_tokens=_ALL_TOKENS
    )
    for card in (initial, expanded):
        _assert_feishu_json10_card(card)
        raw = json.dumps(card, ensure_ascii=False)
        assert "bob@example.com" not in raw
        assert "13900001111" not in raw
        assert "b***@example.com" in raw
        assert "139****1111" in raw


def test_proactive_card_visible_paths_sanitize_probe_secrets() -> None:
    dirty = (
        "alice.probe@example.com 13812345678 deadbeef1234567890abcd "
        "550e8400-e29b-41d4-a716-446655440000\n"
        "Traceback (most recent call last):\n"
        '  File "/srv/secret.py", line 10, in boom\n'
        "RuntimeError: leak\n"
        "TypeError: js leak\n"
        "    at foo (/app/secret.js:12:3)"
    )
    finding = {
        "finding_id": "pf_probe_sanitize",
        "scenario_code": "R1",
        "category": "risk",
        "priority": "P1",
        "source_id": "mcp_spms",
        "source_name": f"售后质量 {dirty}",
        "title": f"退货率波动 {dirty}",
        "summary": f"华东仓退货率上升 0.6pp。{dirty}",
        "draft_markdown": f"建议复核重点 SKU。{dirty}",
        "evidence_meta": {
            "watermark": dirty,
            "collected_at": dirty,
            "memory_refs": [dirty],
        },
    }
    cards = [
        build_proactive_card(finding, action_tokens=_ALL_TOKENS),
        build_proactive_action_result_card(
            finding, action=PROACTIVE_ACTION_EXPAND, action_tokens=_ALL_TOKENS
        ),
        build_brief_card(
            BriefPresentation(
                expert_name="售后质量",
                preference="",
                sections=[BriefSection("stable", [BriefMetric("返修率", ["0.8%，环比持平"])])],
                notes=["📅 售后质量：截至 12-27"],
            ),
            biz_date=_BIZ_DATE,
            has_anomaly=False,
            proactive_findings=[finding],
        ),
    ]
    forbidden = (
        "alice.probe@example.com",
        "13812345678",
        "deadbeef1234567890abcd",
        "550e8400-e29b-41d4-a716-446655440000",
        "Traceback",
        "secret.py",
        "secret.js",
        "[ANOMALY]",
    )
    for card in cards:
        raw = json.dumps(card, ensure_ascii=False)
        for token in forbidden:
            assert token not in raw
    fallback = render_proactive_fallback(finding)
    for token in forbidden:
        assert token not in fallback


def test_sentence_period_email_is_redacted_on_proactive_expand_and_top3() -> None:
    finding = {
        "finding_id": "pf_email_period",
        "scenario_code": "R1",
        "category": "risk",
        "priority": "P1",
        "source_id": "mcp_spms",
        "source_name": "售后质量",
        "title": "请联系alice@example.com.",
        "summary": "对接人邮箱 alice@example.com.",
        "draft_markdown": "请回复 alice@example.com.",
        "evidence_meta": {"watermark": "2026-12-28 08:00"},
    }
    cards = [
        build_proactive_card(finding, action_tokens=_ALL_TOKENS),
        build_proactive_action_result_card(
            finding, action=PROACTIVE_ACTION_EXPAND, action_tokens=_ALL_TOKENS
        ),
        build_brief_card(
            _base_brief(),
            biz_date=_BIZ_DATE,
            has_anomaly=False,
            proactive_findings=[finding],
        ),
    ]
    for card in cards:
        raw = json.dumps(card, ensure_ascii=False)
        assert "alice@example.com" not in raw
        assert "a***@example.com." in raw


def test_proactive_expand_and_top3_keep_decimal_negative_amounts() -> None:
    finding = {
        "finding_id": "pf_neg_amount",
        "scenario_code": "R1",
        "category": "risk",
        "priority": "P1",
        "source_id": "mcp_spms",
        "source_name": "售后质量",
        "title": "利润波动提醒",
        "summary": "金额 -123456 元，差值 -98765432 元",
        "draft_markdown": "金额 -123456 元，差值 -98765432 元",
        "evidence_meta": {"watermark": "2026-12-28 08:00"},
    }
    cards = [
        build_proactive_card(finding, action_tokens=_ALL_TOKENS),
        build_proactive_action_result_card(
            finding, action=PROACTIVE_ACTION_EXPAND, action_tokens=_ALL_TOKENS
        ),
        build_brief_card(
            _base_brief(),
            biz_date=_BIZ_DATE,
            has_anomaly=False,
            proactive_findings=[finding],
        ),
    ]
    for card in cards:
        raw = json.dumps(card, ensure_ascii=False)
        assert "-123456 元" in raw
        assert "-98765432 元" in raw
        assert sanitize_proactive_text("金额 -123456 元") == "金额 -123456 元"
        assert sanitize_proactive_text("差值 -98765432 元") == "差值 -98765432 元"


def test_morning_overlay_budget_or_illegal_chars_falls_back_without_retry() -> None:
    brief = BriefPresentation(
        expert_name="售后质量",
        preference="",
        sections=[
            BriefSection(
                "stable",
                [BriefMetric(f"指标{i}", ["数据正常 " + ("稳" * 184)]) for i in range(39)],
            )
        ],
        notes=["📅 售后质量：截至 12-27"],
    )
    base = build_brief_card(brief, biz_date=_BIZ_DATE, has_anomaly=False)
    overflow_findings = [
        {
            "finding_id": f"pf_ov_{i}",
            "priority": "P0",
            "source_name": f"超长业务源{i}",
            "title": "超预算发现" * 15,
            "summary": "详细说明" * 30,
        }
        for i in range(3)
    ]
    engine = MagicMock()
    engine.select_morning_brief_findings.return_value = overflow_findings
    engine.reserve_delivery.return_value = "morning-base"
    svc = DailyBriefService(repos=MagicMock(), proactive_engine=engine)
    with patch("octop.infra.briefs.runner.build_brief_card", wraps=build_brief_card) as build_card:
        card, reservation, includes_findings = svc._build_morning_card(
            brief,
            user_id=1,
            hub_agent_id="hub",
            biz_date=_BIZ_DATE,
            has_anomaly=False,
            locale="zh",
            now=1,
        )
    overlay_calls = [
        call for call in build_card.call_args_list if call.kwargs.get("proactive_findings")
    ]
    assert includes_findings is False
    assert reservation == "morning-base"
    assert card == base
    assert len(overlay_calls) == 1
    reserved_ids = [
        call.kwargs.get("finding_ids") for call in engine.reserve_delivery.call_args_list
    ]
    assert reserved_ids == [None]

    surrogate_engine = MagicMock()
    surrogate_engine.select_morning_brief_findings.return_value = [
        {
            "finding_id": "pf_bad_u",
            "priority": "P0",
            "source_name": "异常源\ud800",
            "title": "含孤立代理项\udfff",
            "summary": "测试回滚",
        },
        {
            "finding_id": "pf_ok",
            "priority": "P1",
            "source_name": "售后质量",
            "title": "正常发现",
            "summary": "可展示摘要",
        },
    ]
    surrogate_engine.reserve_delivery.return_value = "morning-base"
    surrogate_svc = DailyBriefService(repos=MagicMock(), proactive_engine=surrogate_engine)
    clean_brief = BriefPresentation(
        expert_name="售后质量",
        preference="",
        sections=[BriefSection("stable", [BriefMetric("返修率", ["0.8%，环比持平"])])],
        notes=["📅 售后质量：截至 12-27"],
    )
    clean_base = build_brief_card(clean_brief, biz_date=_BIZ_DATE, has_anomaly=False)
    with patch("octop.infra.briefs.runner.build_brief_card", wraps=build_brief_card) as build_card:
        card, reservation, includes_findings = surrogate_svc._build_morning_card(
            clean_brief,
            user_id=1,
            hub_agent_id="hub",
            biz_date=_BIZ_DATE,
            has_anomaly=False,
            locale="zh",
            now=1,
        )
    overlay_calls = [
        call for call in build_card.call_args_list if call.kwargs.get("proactive_findings")
    ]
    assert includes_findings is False
    assert card == clean_base
    assert len(overlay_calls) == 1
    assert [
        call.kwargs.get("finding_ids") for call in surrogate_engine.reserve_delivery.call_args_list
    ] == [None]
