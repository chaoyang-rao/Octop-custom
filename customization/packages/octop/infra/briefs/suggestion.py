"""Feishu suggestion cards that let a user subscribe to a daily brief in one tap."""

from __future__ import annotations

from typing import Any

from octop.infra.briefs.card import (
    COLOR_FINDINGS,
    COLOR_MUTED,
    COLOR_SUCCESS,
    clean_expert_display_name,
    feishu_color_box,
    plain_brief_line,
    safe_brief_markdown,
)

BRIEF_SUB_CONFIRM = "brief_sub_confirm"
BRIEF_SUB_DISMISS = "brief_sub_dismiss"
BRIEF_SUB_ACTIONS = frozenset({BRIEF_SUB_CONFIRM, BRIEF_SUB_DISMISS})

SUGGESTION_WINDOW_DAYS = 14
SUGGESTION_DAY_START_HOUR = 8
SUGGESTION_DAY_END_HOUR = 21
MAX_SUBSCRIBED_PER_EXPERT = 5


def _plain_text(text: str) -> dict[str, str]:
    return {"tag": "plain_text", "content": text}


def _rich_text(content: str) -> dict[str, Any]:
    return {"tag": "div", "text": {"tag": "lark_md", "content": content}}


def _note(*lines: str) -> dict[str, Any]:
    return {"tag": "note", "elements": [_plain_text(line) for line in lines if line]}


def suggestion_action_value(
    *,
    action: str,
    subscription_id: str,
    user_id: int,
    agent_id: str,
) -> dict[str, Any]:
    return {
        "action": action,
        "subscription_id": subscription_id,
        "user_id": user_id,
        "agent_id": agent_id,
    }


def build_suggestion_card(
    *,
    expert_name: str,
    template_title: str,
    hit_count: int,
    subscription_id: str,
    user_id: int,
    agent_id: str,
    push_time: str = "08:30",
    weekdays_only: bool = True,
    hub_mode: bool = False,
) -> dict[str, Any]:
    """Build the interactive Feishu card that offers daily-brief subscribe/dismiss."""
    title = (
        safe_brief_markdown(" ".join(plain_brief_line(template_title).split())[:160]) or "高频问题"
    )
    expert = clean_expert_display_name(expert_name)[:80] or "专家"
    hits = max(1, int(hit_count))
    schedule = suggestion_schedule_label(push_time=push_time, weekdays_only=weekdays_only)
    if hub_mode:
        hint = f"点击下方按钮后，{schedule} 将由总助手统一汇总推送总早报（异常置顶，无网页配置）"
        confirm_label = f"✅ 加入每日总早报（{schedule}）"
    else:
        hint = (
            f"点击下方按钮后，{schedule} 将自动查最新生产数据并推早报卡片（异常置顶，无网页配置）"
        )
        confirm_label = f"✅ 加入每日早报（{schedule}）"
    return {
        "config": {"wide_screen_mode": True, "update_multi": True, "enable_forward": False},
        "header": {
            "template": "turquoise",
            "title": _plain_text("💡 发现你最近常关注这个问题"),
            "subtitle": _plain_text(f"{expert} · 近 {SUGGESTION_WINDOW_DAYS} 天已问 {hits} 次"),
        },
        "elements": [
            feishu_color_box(
                [_rich_text(f"**{title}**"), _rich_text(hint)],
                COLOR_FINDINGS,
            ),
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": _plain_text(confirm_label),
                        "type": "primary",
                        "value": suggestion_action_value(
                            action=BRIEF_SUB_CONFIRM,
                            subscription_id=subscription_id,
                            user_id=user_id,
                            agent_id=agent_id,
                        ),
                    },
                    {
                        "tag": "button",
                        "text": _plain_text("暂不需要"),
                        "type": "default",
                        "value": suggestion_action_value(
                            action=BRIEF_SUB_DISMISS,
                            subscription_id=subscription_id,
                            user_id=user_id,
                            agent_id=agent_id,
                        ),
                    },
                ],
            },
            _note("仅推送给你本人，随时可取消"),
        ],
    }


def suggestion_schedule_label(*, push_time: str, weekdays_only: bool) -> str:
    period = "工作日" if weekdays_only else "每天"
    clock = " ".join(str(push_time or "08:30").split()) or "08:30"
    return f"{period} {clock}"


def build_suggestion_result_card(
    *,
    confirmed: bool,
    template_title: str = "",
    push_time: str = "08:30",
    weekdays_only: bool = True,
    brief_enabled: bool = True,
    hub_mode: bool = False,
    expert_name: str = "",
    total_subscribed: int = 0,
    next_push: str = "",
) -> dict[str, Any]:
    """Replace action buttons with the latest subscribe/dismiss state."""
    title = safe_brief_markdown(" ".join(plain_brief_line(template_title).split())[:160])
    schedule = suggestion_schedule_label(push_time=push_time, weekdays_only=weekdays_only)
    paused = "已订阅此主题（当前每日早报已暂停推送）"
    expert = clean_expert_display_name(expert_name)[:80]
    topic = f"**{title}**" if title else "此主题"
    if expert:
        topic += f"（{safe_brief_markdown(expert)}）"
    if confirmed and hub_mode:
        header = {"template": "green", "title": _plain_text("✅ 已生效 · 加入每日总早报")}
        timing = f"**{next_push}**" if next_push else "待确认"
        body = f"已添加：{topic}\n当前状态：总早报共生效 **{total_subscribed} 项**订阅 ｜ 下次推送：{timing}"
        color = COLOR_SUCCESS
    elif confirmed and not brief_enabled:
        header = {"template": "green", "title": _plain_text(paused)}
        body = f"已订阅：{topic}"
        color = COLOR_SUCCESS
    elif confirmed:
        header = {"template": "green", "title": _plain_text("✅ 已加入每日早报")}
        body = f"已添加：{topic}\n推送时间：**{schedule}**"
        color = COLOR_SUCCESS
    else:
        header = {"template": "grey", "title": _plain_text("已忽略，后续不再推荐此项")}
        body = topic
        color = COLOR_MUTED
    return {
        "config": {"wide_screen_mode": True, "update_multi": True, "enable_forward": False},
        "header": header,
        "elements": [feishu_color_box([_rich_text(body)], color)],
    }


def suggestion_fallback_text(*, expert_name: str, template_title: str, hit_count: int) -> str:
    return (
        f"发现你最近常关注这个问题\n"
        f"{clean_expert_display_name(expert_name)} · 近 {SUGGESTION_WINDOW_DAYS} 天已问 {hit_count} 次\n"
        f"{template_title}\n"
        "请在飞书卡片中选择「加入每日早报」或「暂不需要」。"
    )
