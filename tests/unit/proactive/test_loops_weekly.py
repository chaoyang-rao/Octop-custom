"""Unit tests for P3-B Slice 2 deterministic evaluators (C1/C4/C5/C6/E4/E5)."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from octop_memory import Memory

from octop.infra.agents.memory.thread_cleanup import close_memory
from octop.infra.proactive.loops_weekly import (
    LoopsWeeklyInputs,
    evaluate_c1_unlanded_meeting_actions,
    evaluate_c4_stagnant_projects,
    evaluate_c5_pre_meeting_memo,
    evaluate_c6_overdue_tickets,
    evaluate_e4_weekly_report_draft,
    evaluate_e5_memory_health_check,
    evaluate_loops_and_weekly,
)
from octop.infra.proactive.memory_guard import ProactiveMemory

_SH = ZoneInfo("Asia/Shanghai")
# 2026-12-25 is Friday; 2026-12-27 is Sunday; 2026-12-28 is Monday
_FRIDAY_NOW = int(datetime(2026, 12, 25, 16, 0, tzinfo=_SH).timestamp())
_SUNDAY_NOW = int(datetime(2026, 12, 27, 10, 0, tzinfo=_SH).timestamp())
_MONDAY_NOW = int(datetime(2026, 12, 28, 9, 30, tzinfo=_SH).timestamp())


def test_c1_detects_unlanded_meeting_actions_after_24h_and_dedups_fuzzy_tasks() -> None:
    actions = [
        # Unlanded > 24h, verified attendance -> MUST report
        {
            "action_id": "act_unlanded_1",
            "title": "输出华东仓质退复盘根因方案",
            "owner": "张三",
            "meeting_title": "售后质量周例会",
            "published_at": _MONDAY_NOW - 30 * 3600,
            "verified_attendance": True,
        },
        # Synonym/fuzzy matched in existing_tasks -> MUST be cleared (销账)
        {
            "action_id": "act_landed_fuzzy",
            "title": "待办：推进供应商交付时效看板上线",
            "owner": "李四",
            "meeting_title": "供应链复盘会",
            "published_at": _MONDAY_NOW - 36 * 3600,
            "verified_attendance": True,
        },
        # Published < 24h -> MUST NOT trigger yet
        {
            "action_id": "act_too_fresh",
            "title": "整理门店巡检清单",
            "owner": "王五",
            "meeting_title": "晨会",
            "published_at": _MONDAY_NOW - 10 * 3600,
            "verified_attendance": True,
        },
        # Unverified attendance -> MUST skip
        {
            "action_id": "act_unverified",
            "title": "未参会会议行动项",
            "owner": "赵六",
            "meeting_title": "别人开的会",
            "published_at": _MONDAY_NOW - 48 * 3600,
            "verified_attendance": False,
        },
    ]
    existing_tasks = [
        {
            "task_id": "t_101",
            "title": "供应商交付时效看板上线推进",
            "owner": "李四",
            "source_id": "promanage",
        }
    ]

    findings = evaluate_c1_unlanded_meeting_actions(
        101, "hub_1", actions, existing_tasks, now=_MONDAY_NOW
    )
    assert len(findings) == 1
    f = findings[0]
    assert f["scenario_code"] == "C1"
    assert f["category"] == "loop"
    assert f["priority"] == "P2"
    assert "输出华东仓质退复盘根因方案" in f["draft_markdown"]
    assert "张三" in f["draft_markdown"]
    assert "售后质量周例会" in f["draft_markdown"]
    assert "待确认的任务创建草稿" in f["draft_markdown"]
    assert "不会自动创建任务" in f["draft_markdown"]
    assert "供应商交付时效看板" not in f["draft_markdown"]
    assert "整理门店巡检清单" not in f["draft_markdown"]
    assert "未参会会议行动项" not in f["draft_markdown"]

    # When all items are landed, return empty list
    all_landed = evaluate_c1_unlanded_meeting_actions(
        101,
        "hub_1",
        [actions[1]],
        existing_tasks,
        now=_MONDAY_NOW,
    )
    assert all_landed == []


def test_c4_detects_stagnant_and_empty_weekly_progress_projects() -> None:
    items = [
        {
            "item_id": "proj_1",
            "source_id": "promanage",
            "source_name": "项目管理系统",
            "name": "退货质检自动化二期",
            "status": "in_progress",
            "owner": "陈工",
            "last_updated_at": _MONDAY_NOW - 10 * 86400,
            "last_progress": "已完成接口联调，联系人 13812345678 待验收",
            "_time_meta": {"watermark": "2026-12-28 08:00"},
        },
        {
            "item_id": "dem_2",
            "source_id": "demand",
            "source_name": "需求管理系统",
            "name": "门店点检表单升级",
            "status": "active",
            "owner": "林同学",
            "last_updated_at": _MONDAY_NOW - 3 * 86400,
            "weekly_progress": "  ",
            "_time_meta": {"watermark": "2026-12-28 08:30"},
        },
        # Closed project -> skip
        {
            "item_id": "proj_closed",
            "source_id": "promanage",
            "name": "已结项历史项目",
            "status": "closed",
            "last_updated_at": _MONDAY_NOW - 30 * 86400,
        },
        # Healthy active project -> skip
        {
            "item_id": "proj_healthy",
            "source_id": "promanage",
            "name": "正常推进项目",
            "status": "in_progress",
            "last_updated_at": _MONDAY_NOW - 2 * 86400,
            "weekly_progress": "本周完成联调并通过冒烟测试",
        },
    ]

    findings = evaluate_c4_stagnant_projects(101, "hub_1", items, now=_MONDAY_NOW)
    assert len(findings) == 2
    assert findings[0]["scenario_code"] == "C4"
    assert findings[0]["category"] == "loop"
    assert findings[0]["priority"] == "P1"
    assert "退货质检自动化二期" in findings[0]["title"]
    assert "10 天" in findings[0]["title"]
    assert "13812345678" not in findings[0]["draft_markdown"]
    assert "2026-12-28 08:00" in findings[0]["draft_markdown"]

    assert "门店点检表单升级" in findings[1]["title"]
    assert "本周进展为空" in findings[1]["title"]


def test_c5_pre_meeting_memo_requires_real_context_and_caps_metrics_to_two() -> None:
    upcoming = [
        # 25 min away, links to historical meeting + 3 metrics -> keep top 2 valid metrics
        {
            "event_id": "evt_aftersales",
            "title": "售后质量周例会",
            "domain": "aftersales",
            "start_at": _MONDAY_NOW + 25 * 60,
            "status": "confirmed",
        },
        # 30 min away, NO linked history or metrics -> MUST NOT emit empty shell!
        {
            "event_id": "evt_empty",
            "title": "临时咖啡闲聊",
            "domain": "random_chat",
            "start_at": _MONDAY_NOW + 30 * 60,
            "status": "confirmed",
        },
        # 5 min away (outside 15-40 min window) -> skip
        {
            "event_id": "evt_too_soon",
            "title": "售后质量周例会",
            "domain": "aftersales",
            "start_at": _MONDAY_NOW + 5 * 60,
            "status": "confirmed",
        },
    ]
    history = [
        {
            "title": "售后质量周例会",
            "domain": "aftersales",
            "verified_attendance": True,
            "ended_at": _MONDAY_NOW - 7 * 86400,
            "conclusions": ["华东仓返修率目标压降至 0.8% 以下"],
            "open_action_items": ["确认电池件供应商复检方案"],
        }
    ]
    metrics = [
        # Valid metric 1
        {
            "domain": "aftersales",
            "metric_name": "返修率",
            "value": 0.92,
            "unit": "%",
            "source_name": "售后质量看板",
            "_time_meta": {"watermark": "2026-12-28 08:00"},
        },
        # Missing value -> MUST NOT fabricate, skip!
        {
            "domain": "aftersales",
            "metric_name": "缺数指标",
            "value": None,
            "unit": "%",
            "source_name": "售后质量看板",
            "_time_meta": {"watermark": "2026-12-28 08:00"},
        },
        # Valid metric 2
        {
            "domain": "aftersales",
            "metric_name": "质退时长",
            "value": 2.4,
            "unit": "天",
            "source_name": "售后质量看板",
            "_time_meta": {"watermark": "2026-12-28 08:00"},
        },
        # Valid metric 3 -> capped at <= 2
        {
            "domain": "aftersales",
            "metric_name": "超额第三项指标",
            "value": 99,
            "unit": "单",
            "source_name": "售后质量看板",
            "_time_meta": {"watermark": "2026-12-28 08:00"},
        },
    ]

    findings = evaluate_c5_pre_meeting_memo(
        101, "hub_1", upcoming, history, metrics, now=_MONDAY_NOW
    )
    assert len(findings) == 1
    f = findings[0]
    assert f["scenario_code"] == "C5"
    assert f["category"] == "loop"
    assert f["priority"] == "P2"
    assert "华东仓返修率目标压降至 0.8% 以下" in f["draft_markdown"]
    assert "确认电池件供应商复检方案" in f["draft_markdown"]
    assert "返修率" in f["draft_markdown"] and "0.92%" in f["draft_markdown"]
    assert "质退时长" in f["draft_markdown"] and "2.4天" in f["draft_markdown"]
    assert "缺数指标" not in f["draft_markdown"]
    assert "超额第三项指标" not in f["draft_markdown"]
    assert "临时咖啡闲聊" not in f["title"]


def test_c6_overdue_tickets_summarizes_total_max_age_and_top3() -> None:
    tickets = [
        {
            "ticket_id": f"dj_{i}",
            "source_id": "dianjian",
            "source_name": "门店点检",
            "title": f"门店陈列整改工单 #{i}",
            "status": "open",
            "owner": f"店长{i}",
            "store_name": f"上海{i}店",
            "due_at": _MONDAY_NOW - (i * 2) * 86400,
            "_time_meta": {"watermark": "2026-12-28 07:30"},
        }
        for i in range(1, 5)
    ]
    # Add a closed ticket and a non-overdue ticket -> ignored
    tickets.append(
        {
            "ticket_id": "dj_closed",
            "source_id": "dianjian",
            "title": "已闭环工单",
            "status": "closed",
            "due_at": _MONDAY_NOW - 20 * 86400,
        }
    )
    tickets.append(
        {
            "ticket_id": "dj_future",
            "source_id": "dianjian",
            "title": "未到期工单",
            "status": "open",
            "due_at": _MONDAY_NOW + 3 * 86400,
        }
    )

    findings = evaluate_c6_overdue_tickets(101, "hub_1", tickets, now=_MONDAY_NOW)
    assert len(findings) == 1
    f = findings[0]
    assert f["scenario_code"] == "C6"
    assert f["category"] == "loop"
    assert f["priority"] == "P1"
    assert "4 条" in f["draft_markdown"]
    assert "8 天" in f["draft_markdown"]
    assert "门店陈列整改工单 #4" in f["draft_markdown"]
    assert "门店陈列整改工单 #3" in f["draft_markdown"]
    assert "门店陈列整改工单 #2" in f["draft_markdown"]
    assert "门店陈列整改工单 #1" not in f["draft_markdown"]
    assert "已闭环工单" not in f["draft_markdown"]


def test_e4_friday_weekly_report_attributes_every_number_and_blocks_private_raw() -> None:
    meetings = [
        {
            "title": "售后质量评审",
            "verified_attendance": True,
            "ended_at": _FRIDAY_NOW - 2 * 86400,
            "conclusions": ["完成华东仓复检流程优化，退货率下降 0.3pp"],
            "open_action_items": ["下周三复核华南仓试点数据"],
        },
        {
            "title": "私聊敏感记录",
            "origin": "feishu_private_raw",
            "ended_at": _FRIDAY_NOW - 3600,
            "conclusions": ["私聊原文绝不能进入周报 999"],
        },
    ]
    tasks = [
        {
            "title": "完成自动化点检规则上线",
            "status": "completed",
            "source_name": "项目管理",
            "completed_at": _FRIDAY_NOW - 86400,
        }
    ]
    weekly_findings = [
        {
            "summary": "返修率 0.9%，环比下降 0.2pp",
            "source_name": "售后质量",
            "_time_meta": {"watermark": "2026-12-24 23:00"},
            "created_at": _FRIDAY_NOW - 86400,
        },
        # Numeric finding WITHOUT source_name -> MUST be skipped (no unattributed numbers)
        {
            "summary": "无出处数字 88.8%",
            "source_name": "",
            "created_at": _FRIDAY_NOW - 3600,
        },
    ]

    # Non-Friday without force -> returns []
    assert (
        evaluate_e4_weekly_report_draft(
            101,
            "hub_1",
            historical_meetings=meetings,
            tasks=tasks,
            weekly_findings=weekly_findings,
            now=_MONDAY_NOW,
        )
        == []
    )

    # Friday with valid material -> returns copy-ready 3-part draft
    findings = evaluate_e4_weekly_report_draft(
        101,
        "hub_1",
        historical_meetings=meetings,
        tasks=tasks,
        weekly_findings=weekly_findings,
        now=_FRIDAY_NOW,
    )
    assert len(findings) == 1
    f = findings[0]
    assert f["scenario_code"] == "E4"
    assert f["category"] == "efficiency"
    assert f["priority"] == "P3"
    draft = f["draft_markdown"]
    assert "一、本周重点推进" in draft
    assert "二、关键数据与风险处理" in draft
    assert "三、下周重点计划" in draft
    assert "（来源：售后质量 12-24）" in draft
    assert "私聊原文绝不能进入周报" not in draft
    assert "无出处数字 88.8%" not in draft

    # Friday with NO valid material -> returns [] (never forces an empty report)
    assert evaluate_e4_weekly_report_draft(101, "hub_1", now=_FRIDAY_NOW) == []


def test_e5_sunday_memory_health_check_uses_memory_guard_and_skips_when_clean(
    tmp_path: Path,
) -> None:
    memory = Memory(
        namespace="test-e5-guard",
        backend_config={"db_path": str(tmp_path / "memory.sqlite")},
    )
    try:
        guard = ProactiveMemory(memory)
        # Clean memory -> no E5 card even on Sunday
        guard.capture(
            fact_type="preference",
            domain="售后",
            text="周报优先按区域拆分",
            source_session_id="sess_1",
            origin="confirmed_summary",
            now=_SUNDAY_NOW - 2 * 86400,
        )
        assert (
            evaluate_e5_memory_health_check(101, "hub_1", memory_guard=guard, now=_SUNDAY_NOW) == []
        )

        # Add an expired business_snapshot and an unverified (>7d) in_progress memory
        snap = guard.capture(
            fact_type="business_snapshot",
            domain="售后",
            text="华东仓结案量 128 单",
            source_session_id="sess_2",
            origin="verified_business_summary",
            now=_SUNDAY_NOW - 2 * 86400,
        )
        stale_item = guard.capture(
            fact_type="in_progress",
            domain="售后",
            text="华南仓质检流程切换方案待确认",
            source_session_id="sess_3",
            origin="confirmed_summary",
            now=_SUNDAY_NOW - 10 * 86400,
        )
        assert snap is not None and stale_item is not None

        # Non-Sunday without recall_hit_stale -> silent
        assert (
            evaluate_e5_memory_health_check(101, "hub_1", memory_guard=guard, now=_MONDAY_NOW) == []
        )

        # Sunday -> emits E5 with both items & panel_url
        findings = evaluate_e5_memory_health_check(
            101,
            "hub_1",
            memory_guard=guard,
            panel_url="https://octop.internal/memory",
            now=_SUNDAY_NOW,
        )
        assert len(findings) == 1
        f = findings[0]
        assert f["scenario_code"] == "E5"
        assert f["category"] == "efficiency"
        assert f["priority"] == "P3"
        assert "业务快照" in f["draft_markdown"]
        assert "进行中事项" in f["draft_markdown"]
        assert "华东仓结案量 128 单" in f["draft_markdown"]
        assert "华南仓质检流程切换方案待确认" in f["draft_markdown"]
        meta = dict(f["evidence_meta"])
        assert meta.get("panel_url") == "https://octop.internal/memory"
        assert len(meta.get("memory_items", [])) == 2

        # Non-Sunday WITH recall_hit_stale=True -> also emits E5
        hit_findings = evaluate_e5_memory_health_check(
            101,
            "hub_1",
            memory_guard=guard,
            recall_hit_stale=True,
            now=_MONDAY_NOW,
        )
        assert len(hit_findings) == 1
        assert hit_findings[0]["scenario_code"] == "E5"
    finally:
        close_memory(memory)


def test_unified_evaluate_loops_and_weekly_sorts_by_priority_and_scenario() -> None:
    friday_ts = int((datetime(2026, 12, 25, 16, 0, tzinfo=_SH)).timestamp())
    inputs = LoopsWeeklyInputs(
        meeting_action_items=[
            {
                "action_id": "a1",
                "title": "梳理大促售后预案",
                "owner": "张三",
                "meeting_title": "复盘会",
                "published_at": friday_ts - 48 * 3600,
                "verified_attendance": True,
            }
        ],
        projects_and_demands=[
            {
                "item_id": "p1",
                "source_id": "promanage",
                "name": "质检自动化",
                "status": "in_progress",
                "owner": "李四",
                "last_updated_at": friday_ts - 9 * 86400,
            }
        ],
        overdue_tickets=[
            {
                "ticket_id": "t1",
                "source_id": "weekly-dashboard",
                "title": "门店冷链异常整改",
                "status": "open",
                "due_at": friday_ts - 5 * 86400,
            }
        ],
        historical_meetings=[
            {
                "title": "售后周会",
                "verified_attendance": True,
                "ended_at": friday_ts - 86400,
                "conclusions": ["明确质退标准"],
            }
        ],
        stale_memories=[
            {
                "memory_id": "m1",
                "fact_type": "business_snapshot",
                "text": "旧业务快照已过期",
                "written_at": int(
                    (datetime(2026, 12, 10, tzinfo=_SH) + timedelta(hours=9)).timestamp()
                ),
                "last_verified_at": int(
                    (datetime(2026, 12, 10, tzinfo=_SH) + timedelta(hours=9)).timestamp()
                ),
                "state": "expired",
            }
        ],
        recall_hit_stale=True,
    )
    findings = evaluate_loops_and_weekly(101, "hub_1", inputs, now=friday_ts)
    codes = [f["scenario_code"] for f in findings]
    assert codes == ["C4", "C6", "C1", "E4", "E5"]


def test_c1_fail_closed_missing_attendance_and_synonym_matching() -> None:
    actions = [
        # Missing verified_attendance -> fail-closed (skip!)
        {
            "action_id": "act_missing_flag",
            "title": "缺失参会核实标记的行动项",
            "owner": "张三",
            "meeting_title": "未知会议",
            "published_at": _MONDAY_NOW - 48 * 3600,
        },
        # Non-bool truthy verified_attendance -> fail-closed (skip!)
        {
            "action_id": "act_truthy_str",
            "title": "字符串参会标记行动项",
            "owner": "张三",
            "meeting_title": "未知会议",
            "published_at": _MONDAY_NOW - 48 * 3600,
            "verified_attendance": "true",
        },
        # Synonym rephrasing ("修复...延迟" vs "解决...超时问题" with same owner) -> cleared (销账)
        {
            "action_id": "act_synonym",
            "title": "【行动项】修复华东仓质检延迟",
            "owner": "王五",
            "meeting_title": "仓储例会",
            "published_at": _MONDAY_NOW - 30 * 3600,
            "verified_attendance": True,
        },
    ]
    existing_tasks = [
        {
            "task_id": "dem_99",
            "title": "解决华东仓质检超时问题",
            "owner": "王五",
            "source_id": "demand",
        }
    ]
    assert (
        evaluate_c1_unlanded_meeting_actions(101, "hub_1", actions, existing_tasks, now=_MONDAY_NOW)
        == []
    )


def test_c4_structured_weekly_progress_not_falsely_flagged_empty() -> None:
    items = [
        # Non-empty list weekly_progress -> healthy, MUST NOT trigger
        {
            "item_id": "p_list_ok",
            "source_id": "promanage",
            "name": "列表结构进展项目",
            "status": "in_progress",
            "owner": "张三",
            "last_updated_at": _MONDAY_NOW - 2 * 86400,
            "weekly_progress": ["完成数据库迁移", "通过压测"],
        },
        # Non-empty dict weekly_progress -> healthy, MUST NOT trigger
        {
            "item_id": "p_dict_ok",
            "source_id": "demand",
            "name": "字典结构进展需求",
            "status": "active",
            "owner": "李四",
            "last_updated_at": _MONDAY_NOW - 1 * 86400,
            "weekly_progress": {"summary": "接口联调完成", "percent": 80},
        },
        # Empty list/dict weekly_progress -> MUST trigger as empty weekly progress
        {
            "item_id": "p_empty_struct",
            "source_id": "promanage",
            "name": "空列表进展项目",
            "status": "in_progress",
            "owner": "王五",
            "last_updated_at": _MONDAY_NOW - 1 * 86400,
            "weekly_progress": [],
        },
    ]
    findings = evaluate_c4_stagnant_projects(101, "hub_1", items, now=_MONDAY_NOW)
    assert len(findings) == 1
    assert "空列表进展项目" in findings[0]["title"]


def test_c5_blocks_empty_shell_title_only_meeting_and_invalid_metrics() -> None:
    upcoming = [
        {
            "event_id": "evt_shell",
            "title": "售后质量周例会",
            "domain": "aftersales",
            "start_at": _MONDAY_NOW + 25 * 60,
            "status": "confirmed",
        }
    ]
    # Same title, verified attendance, but NO conclusions and NO open_action_items -> empty shell!
    empty_history = [
        {
            "title": "售后质量周例会",
            "domain": "aftersales",
            "verified_attendance": True,
            "ended_at": _MONDAY_NOW - 7 * 86400,
            "conclusions": [],
            "open_action_items": [],
        }
    ]
    # Metrics missing unit or watermark -> invalid!
    invalid_metrics = [
        {
            "domain": "aftersales",
            "metric_name": "返修率",
            "value": 0.9,
            "unit": "",
            "_time_meta": {"watermark": "2026-12-28 08:00"},
        },
        {
            "domain": "aftersales",
            "metric_name": "质退率",
            "value": 1.2,
            "unit": "%",
        },
    ]
    assert (
        evaluate_c5_pre_meeting_memo(
            101, "hub_1", upcoming, empty_history, invalid_metrics, now=_MONDAY_NOW
        )
        == []
    )


def test_c6_excludes_future_deadlines_and_never_fabricates_missing_age() -> None:
    tickets = [
        # Future deadline even with is_overdue=True & overdue_days=5 -> MUST skip!
        {
            "ticket_id": "t_future_flagged",
            "source_id": "dianjian",
            "title": "未来截止日误标工单",
            "status": "open",
            "due_at": _MONDAY_NOW + 2 * 86400,
            "is_overdue": True,
            "overdue_days": 5,
        },
        # Missing due_at + is_overdue=True -> include, but MUST NOT fabricate "1 天"
        {
            "ticket_id": "t_no_due",
            "source_id": "dianjian",
            "title": "缺失截止日的超期工单",
            "status": "open",
            "is_overdue": True,
            "owner": "店长A",
        },
    ]
    findings = evaluate_c6_overdue_tickets(101, "hub_1", tickets, now=_MONDAY_NOW)
    assert len(findings) == 1
    draft = findings[0]["draft_markdown"]
    assert "未来截止日误标工单" not in draft
    assert "缺失截止日的超期工单" in draft
    assert "1 天" not in draft
    assert "待补齐" in draft


def test_e4_drops_missing_source_unattributed_numbers_and_private_text() -> None:
    meetings = [
        # Missing meeting title -> MUST drop (never fabricate "已核实妙记")
        {
            "title": "",
            "verified_attendance": True,
            "ended_at": _FRIDAY_NOW - 86400,
            "conclusions": ["无来源数字指标提升 15%"],
        },
        # Suspected private chat text -> MUST drop
        {
            "title": "普通会议",
            "verified_attendance": True,
            "ended_at": _FRIDAY_NOW - 86400,
            "conclusions": ["私聊原文：老板说先压一压 20%"],
        },
    ]
    tasks = [
        # Task missing source_name & source_id -> MUST drop (never fabricate "任务进展")
        {
            "title": "完成了 12 项缺陷修复",
            "status": "completed",
            "completed_at": _FRIDAY_NOW - 3600,
        },
        # Private p2p chat task -> MUST drop
        {
            "title": "私聊任务同步",
            "status": "completed",
            "source_name": "飞书",
            "chat_type": "p2p",
            "completed_at": _FRIDAY_NOW - 3600,
        },
    ]
    findings = [
        # Numeric finding with source_name but NO date/watermark -> MUST drop
        {
            "summary": "返修率 1.5%",
            "source_name": "售后质量",
        }
    ]
    assert (
        evaluate_e4_weekly_report_draft(
            101,
            "hub_1",
            historical_meetings=meetings,
            tasks=tasks,
            weekly_findings=findings,
            now=_FRIDAY_NOW,
        )
        == []
    )


def test_e5_sanitizes_pii_and_separates_sunday_vs_weekday_expired_hit() -> None:
    memories_input = [
        {
            "memory_id": "m_unverified_only",
            "fact_type": "in_progress",
            "text": "待核实事项 联系 alice@example.com 或 13812345678",
            "written_at": _SUNDAY_NOW - 10 * 86400,
            "last_verified_at": _SUNDAY_NOW - 10 * 86400,
            "state": "needs_verification",
        }
    ]
    # Non-Sunday with recall_hit_stale=True but ONLY needs_verification (no expired) -> silent!
    assert (
        evaluate_e5_memory_health_check(
            101,
            "hub_1",
            stale_memories=memories_input,
            recall_hit_stale=True,
            now=_MONDAY_NOW,
        )
        == []
    )

    # Sunday patrol includes needs_verification AND redacts PII via sanitize_personal_text!
    sunday_findings = evaluate_e5_memory_health_check(
        101,
        "hub_1",
        stale_memories=memories_input,
        now=_SUNDAY_NOW,
    )
    assert len(sunday_findings) == 1
    draft = sunday_findings[0]["draft_markdown"]
    assert "alice@example.com" not in draft
    assert "13812345678" not in draft
    assert "a***@example.com" in draft
    assert "138****5678" in draft


def test_c1_pure_title_match_not_diluted_by_long_task_description() -> None:
    actions = [
        {
            "action_id": "act_short_1",
            "title": "输出华东仓质退方案",
            "owner": "张三",
            "meeting_title": "售后例会",
            "published_at": _MONDAY_NOW - 30 * 3600,
            "verified_attendance": True,
        }
    ]
    existing_tasks = [
        {
            "task_id": "t_long_desc",
            "title": "输出华东仓质退方案",
            "description": (
                "附带非常长的背景说明、历史工单列表、跨部门评审记录、仓库排班表、"
                "物流 SLA 对比、客户满意度调研问卷以及季度预算拆解细节"
            ),
            "owner": "李四",
            "source_id": "promanage",
        }
    ]
    assert (
        evaluate_c1_unlanded_meeting_actions(101, "hub_1", actions, existing_tasks, now=_MONDAY_NOW)
        == []
    )


def test_c4_missing_watermark_never_stamps_patrol_now_as_source_watermark() -> None:
    items = [
        {
            "item_id": "proj_no_wm",
            "source_id": "promanage",
            "source_name": "项目管理",
            "name": "无水位线停滞项目",
            "status": "in_progress",
            "owner": "张三",
            "last_updated_at": _MONDAY_NOW - 10 * 86400,
        }
    ]
    findings = evaluate_c4_stagnant_projects(101, "hub_1", items, now=_MONDAY_NOW)
    assert len(findings) == 1
    f = findings[0]
    assert f["evidence_meta"]["watermark"] is None
    assert f["evidence_meta"]["watermark_status"] == "unknown"
    patrol_time_str = datetime.fromtimestamp(_MONDAY_NOW, _SH).strftime("%Y-%m-%d %H:%M")
    assert patrol_time_str not in f["draft_markdown"]
    assert "未知" in f["draft_markdown"]


def test_c5_rejects_placeholder_conclusions_and_unknown_watermark_metrics() -> None:
    upcoming = [
        {
            "event_id": "evt_placeholder",
            "title": "售后质量周例会",
            "domain": "aftersales",
            "start_at": _MONDAY_NOW + 25 * 60,
            "status": "confirmed",
        }
    ]
    placeholder_history = [
        {
            "title": "售后质量周例会",
            "domain": "aftersales",
            "verified_attendance": True,
            "ended_at": _MONDAY_NOW - 7 * 86400,
            "conclusions": ["暂无。", "N/A.", "—", "无！"],
            "open_action_items": ["无。"],
        },
        # Substantive conclusion but MISSING meeting timestamp -> MUST reject
        {
            "title": "售后质量周例会",
            "domain": "aftersales",
            "verified_attendance": True,
            "conclusions": ["缺失会议时间的历史记录"],
        },
        # Substantive conclusion but FUTURE meeting timestamp -> MUST reject
        {
            "title": "售后质量周例会",
            "domain": "aftersales",
            "verified_attendance": True,
            "ended_at": _MONDAY_NOW + 3600,
            "conclusions": ["未来时间会议结论"],
        },
    ]
    unknown_wm_metrics = [
        {
            "domain": "aftersales",
            "metric_name": "返修率",
            "value": 0.9,
            "unit": "%",
            "watermark_status": "unknown",
            "_time_meta": {"watermark": "2026-12-28 08:00"},
        },
        {
            "domain": "aftersales",
            "metric_name": "质退率",
            "value": 1.1,
            "unit": "%",
            "_time_meta": {"watermark": "—"},
        },
        {
            "domain": "aftersales",
            "metric_name": "超时率",
            "value": 1.4,
            "unit": "%",
            "_time_meta": {"watermark": "暂无。"},
        },
        # Invalid time on otherwise valid date -> MUST reject (no substring date fallback)
        {
            "domain": "aftersales",
            "metric_name": "非法时间指标",
            "value": 2.3,
            "unit": "%",
            "_time_meta": {"watermark": "2026-12-25 25:61"},
        },
        # Future watermark (> now / > today) -> MUST reject
        {
            "domain": "aftersales",
            "metric_name": "未来时间指标",
            "value": 3.1,
            "unit": "%",
            "_time_meta": {"watermark": "2026-12-28 23:00"},
        },
        {
            "domain": "aftersales",
            "metric_name": "未来日期指标",
            "value": 4.2,
            "unit": "%",
            "_time_meta": {"watermark": "2026-12-29"},
        },
    ]
    assert (
        evaluate_c5_pre_meeting_memo(
            101, "hub_1", upcoming, placeholder_history, unknown_wm_metrics, now=_MONDAY_NOW
        )
        == []
    )


def test_e4_name_and_e5_assertion_block_private_raw_markers() -> None:
    # E4 task using `name` field with private marker MUST be dropped
    e4_findings = evaluate_e4_weekly_report_draft(
        101,
        "hub_1",
        tasks=[
            {
                "name": "私聊原文：老板交代内部调整 30%",
                "status": "completed",
                "source_name": "飞书任务",
                "completed_at": _FRIDAY_NOW - 3600,
            }
        ],
        now=_FRIDAY_NOW,
    )
    assert e4_findings == []

    # E5 memory using `assertion` field with private marker MUST be dropped
    e5_findings = evaluate_e5_memory_health_check(
        101,
        "hub_1",
        stale_memories=[
            {
                "memory_id": "m_priv_assertion",
                "fact_type": "in_progress",
                "assertion": "私聊原文：绝对不能进入记忆体检",
                "written_at": _SUNDAY_NOW - 10 * 86400,
                "last_verified_at": _SUNDAY_NOW - 10 * 86400,
                "state": "needs_verification",
            }
        ],
        now=_SUNDAY_NOW,
    )
    assert e5_findings == []


def test_e5_filters_expired_items_before_top5_truncation(tmp_path: Path) -> None:
    memory = Memory(
        namespace="test-e5-filter-before-top5",
        backend_config={"db_path": str(tmp_path / "memory.sqlite")},
    )
    try:
        guard = ProactiveMemory(memory)
        # Seed 6 older needs_verification items (15-20 days old)
        for idx in range(6):
            fact = guard.capture(
                fact_type="in_progress",
                domain="售后",
                text=f"较早待核实事项 {idx}",
                source_session_id=f"sess_old_{idx}",
                origin="confirmed_summary",
                now=_MONDAY_NOW - (20 - idx) * 86400,
            )
            assert fact is not None

        # Seed 1 newer expired business_snapshot (1 day old, newer than the 6 above!)
        snap = guard.capture(
            fact_type="business_snapshot",
            domain="售后",
            text="昨日华东仓结案量 256 单",
            source_session_id="sess_snap",
            origin="verified_business_summary",
            now=_MONDAY_NOW - 86400,
        )
        assert snap is not None

        # On Monday with recall_hit_stale=True, E5 MUST filter to expired FIRST and find snap!
        findings = evaluate_e5_memory_health_check(
            101,
            "hub_1",
            memory_guard=guard,
            recall_hit_stale=True,
            now=_MONDAY_NOW,
        )
        assert len(findings) == 1
        assert "昨日华东仓结案量 256 单" in findings[0]["draft_markdown"]
        assert "较早待核实事项" not in findings[0]["draft_markdown"]
    finally:
        close_memory(memory)
