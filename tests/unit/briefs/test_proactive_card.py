"""Unit tests for Phase 3 proactive advisor Feishu cards, brief Top-3 embed, and control-plane API."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from octop.api.deps import current_user, get_server
from octop.api.routers import user_briefs as user_briefs_router
from octop.infra.briefs.card import (
    BriefMetric,
    BriefPresentation,
    BriefSection,
    build_brief_card,
    render_brief_fallback,
)
from octop.infra.briefs.proactive_card import (
    MAX_PROACTIVE_BUTTONS,
    PROACTIVE_ACTION_ACCEPT_SOURCE,
    PROACTIVE_ACTION_DONE,
    PROACTIVE_ACTION_EXPAND,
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
from octop.infra.errors import OctopError

_BIZ_DATE = "2026-12-28"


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
    assert card["config"]["wide_screen_mode"] is True
    assert card["config"]["update_multi"] is True
    assert card["config"]["enable_forward"] is False
    assert card["header"]["title"]["tag"] == "plain_text"
    assert isinstance(card["elements"], list) and card["elements"]
    raw_bytes = len(json.dumps(card, ensure_ascii=False).encode("utf-8"))
    assert raw_bytes <= PROACTIVE_CARD_MAX_BYTES


def _extract_actions(card: dict[str, Any]) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    for elem in card["elements"]:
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
    action_ids = {
        PROACTIVE_ACTION_EXPAND: "op_act_exp_1",
        PROACTIVE_ACTION_DONE: "op_act_done_1",
        PROACTIVE_ACTION_MUTE_CATEGORY: "op_act_mc_1",
        PROACTIVE_ACTION_MUTE_SOURCE: "op_act_ms_1",
    }

    card = build_proactive_card(finding, action_ids=action_ids)
    _assert_feishu_json10_card(card)
    assert card["header"]["template"] == expected_template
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
        assert val["action_id"] == action_ids[val["action"]]
        assert "user_id" not in val
        assert "交付时效" not in json.dumps(val, ensure_ascii=False)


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
    card = build_proactive_card(finding, action_id="op_c7_shared")
    _assert_feishu_json10_card(card)
    assert card["header"]["template"] == "blue"
    serialized = json.dumps(card, ensure_ascii=False)
    assert "上午这件事停在这里" in serialized
    assert "草稿预览" in serialized
    buttons = _extract_actions(card)
    assert len(buttons) == 4
    assert buttons[0]["text"]["content"] == "📄 展开草稿"
    assert buttons[0]["value"]["action"] == PROACTIVE_ACTION_EXPAND


@pytest.mark.parametrize("scenario", ["R6", "E3"])
def test_new_mcp_health_check_card_layout(scenario: str) -> None:
    finding = {
        "finding_id": "pf_mcp_003",
        "scenario_code": scenario,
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
    card = build_proactive_card(finding)
    _assert_feishu_json10_card(card)
    assert card["header"]["template"] == "turquoise"
    serialized = json.dumps(card, ensure_ascii=False)
    assert "只读工具占比" in serialized
    assert "水位线支持" in serialized
    assert "外部新 MCP（口径待核）" in serialized

    buttons = _extract_actions(card)
    assert len(buttons) == 3
    assert len(buttons) <= MAX_PROACTIVE_BUTTONS
    assert [b["value"]["action"] for b in buttons] == [
        PROACTIVE_ACTION_ACCEPT_SOURCE,
        PROACTIVE_ACTION_MUTE_SOURCE,
        PROACTIVE_ACTION_EXPAND,
    ]
    assert [b["text"]["content"] for b in buttons] == [
        "✅ 纳入主动发现",
        "🚫 排除此业务源",
        "📄 展开体检详情",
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
    expanded = build_proactive_action_result_card(finding, action=PROACTIVE_ACTION_EXPAND)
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
    assert done_card["header"]["title"]["content"] == "✅ 已标记搞定，不再追问"
    assert _extract_actions(done_card) == []

    mute_cat = build_proactive_action_result_card(finding, action=PROACTIVE_ACTION_MUTE_CATEGORY)
    _assert_feishu_json10_card(mute_cat)
    assert mute_cat["header"]["template"] == "grey"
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


def test_security_sanitization_strips_traceback_tags_hashes_and_bare_numbers() -> None:
    dirty = (
        "[ANOMALYZ] 我会先加载工具 schema，然后拉取数据。\n"
        "交付时效 2.6 天（内部追踪 550e8400-e29b-41d4-a716-446655440000 deadbeef1234567890abcd）。\n"
        "internal_id=987654321\n"
        "0.09\n"
        "Traceback (most recent call last):\n"
        '  File "/app/src/worker.py", line 42, in run\n'
        "    raise RuntimeError('secret db fail')\n"
        "RuntimeError: secret db fail\n"
    )
    cleaned = sanitize_proactive_text(dirty)
    assert "交付时效 2.6 天" in cleaned
    for forbidden in (
        "Traceback",
        "worker.py",
        "RuntimeError",
        "[ANOMALY",
        "schema",
        "550e8400-e29b-41d4-a716-446655440000",
        "deadbeef1234567890abcd",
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
    card = build_proactive_card(finding)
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


def test_daily_brief_embeds_top3_proactive_findings_and_degrades_on_errors() -> None:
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

    # Fault tolerance: malformed objects must gracefully degrade back to baseline.
    class _BrokenList:
        def __bool__(self) -> bool:
            return True

        def __iter__(self) -> Any:
            raise RuntimeError("boom during iteration")

    degraded_iter = build_brief_card(
        brief,
        biz_date=_BIZ_DATE,
        has_anomaly=False,
        proactive_findings=_BrokenList(),  # type: ignore[arg-type]
    )
    assert degraded_iter == baseline

    class _BrokenBool:
        def __bool__(self) -> bool:
            raise RuntimeError("boom during bool")

    degraded_bool = build_brief_card(
        brief,
        biz_date=_BIZ_DATE,
        has_anomaly=False,
        proactive_findings=_BrokenBool(),  # type: ignore[arg-type]
    )
    assert degraded_bool == baseline


def test_proactive_control_plane_api_isolation_and_graceful_fallback() -> None:
    app = FastAPI()
    app.include_router(user_briefs_router.router, prefix="/api")

    @app.exception_handler(OctopError)
    async def _handle_octop_error(_req: Any, exc: OctopError) -> JSONResponse:
        status = 404 if exc.code.name == "NOT_FOUND" else 400
        return JSONResponse(status_code=status, content={"detail": str(exc)})

    active_user = {"obj": SimpleNamespace(id=101, is_admin=False)}
    server_stub = SimpleNamespace(
        proactive_repo=None, services=SimpleNamespace(repos=SimpleNamespace())
    )

    app.dependency_overrides[current_user] = lambda: active_user["obj"]
    app.dependency_overrides[get_server] = lambda: server_stub
    client = TestClient(app)

    # Unmounted repo: safe empty list on GET, 503 on DELETE.
    res_f = client.get("/api/briefs/proactive/findings")
    assert res_f.status_code == 200
    assert res_f.json() == {"user_id": 101, "available": False, "items": []}

    res_r = client.get("/api/briefs/proactive/rules")
    assert res_r.status_code == 200
    assert res_r.json() == {"user_id": 101, "available": False, "items": []}

    res_del_unmounted = client.delete("/api/briefs/proactive/rules/rule_1")
    assert res_del_unmounted.status_code == 503

    # Mount an in-memory stub repo with Alice (101) and Bob (202) rows.
    class _FakeProactiveRepo:
        def __init__(self) -> None:
            self.findings = [
                {"finding_id": "pf_a", "user_id": 101, "status": "active", "title": "Alice项"},
                {"finding_id": "pf_b", "user_id": 202, "status": "active", "title": "Bob项"},
            ]
            self.rules = [
                {"rule_id": "rule_a", "user_id": 101, "kind": "mute_source", "target": "mcp_1"},
                {"rule_id": "rule_b", "user_id": 202, "kind": "mute_category", "target": "risk"},
            ]

        def list_findings(
            self, *, user_id: int, status: str | None = None, limit: int = 50
        ) -> list[dict[str, Any]]:
            return [
                f
                for f in self.findings
                if f["user_id"] == user_id and (status is None or f["status"] == status)
            ][:limit]

        def list_rules(self, *, user_id: int, active_only: bool = True) -> list[dict[str, Any]]:
            return [r for r in self.rules if r["user_id"] == user_id]

        def delete_rule(self, *, user_id: int, rule_id: str) -> bool:
            before = len(self.rules)
            self.rules = [
                r for r in self.rules if not (r["user_id"] == user_id and r["rule_id"] == rule_id)
            ]
            return len(self.rules) < before

    server_stub.proactive_repo = _FakeProactiveRepo()

    # Alice sees only Alice's findings and rules.
    alice_findings = client.get("/api/briefs/proactive/findings")
    assert alice_findings.status_code == 200
    assert [x["finding_id"] for x in alice_findings.json()["items"]] == ["pf_a"]

    bad_status = client.get("/api/briefs/proactive/findings?status=invalid_state")
    assert bad_status.status_code == 400

    alice_rules = client.get("/api/briefs/proactive/rules")
    assert alice_rules.status_code == 200
    assert [x["rule_id"] for x in alice_rules.json()["items"]] == ["rule_a"]

    # Bob cannot see or delete Alice's rule.
    active_user["obj"] = SimpleNamespace(id=202, is_admin=False)
    bob_findings = client.get("/api/briefs/proactive/findings")
    assert [x["finding_id"] for x in bob_findings.json()["items"]] == ["pf_b"]
    bob_del_alice = client.delete("/api/briefs/proactive/rules/rule_a")
    assert bob_del_alice.status_code == 404

    # Alice restores her own rule in one click.
    active_user["obj"] = SimpleNamespace(id=101, is_admin=False)
    alice_del = client.delete("/api/briefs/proactive/rules/rule_a")
    assert alice_del.status_code == 200
    assert alice_del.json() == {
        "restored": True,
        "deleted": True,
        "rule_id": "rule_a",
        "user_id": 101,
    }
    assert client.get("/api/briefs/proactive/rules").json()["items"] == []
