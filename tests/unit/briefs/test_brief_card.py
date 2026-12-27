from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from octop.infra.briefs.card import (
    CARD_MAX_BYTES,
    BriefMetric,
    BriefPresentation,
    BriefSection,
    build_brief_card,
    clean_expert_display_name,
    present_brief,
    render_brief_fallback,
)
from octop.infra.briefs.runner import detect_anomaly_status
from octop.infra.gateway.feishu_delivery import FeishuCardPush, send_feishu_card

_BIZ_DATE = "2026-12-28"

_STABLE = """[ALL_STABLE]
## 平稳项
### 返修率
**0.8%**，环比持平，未发现异常。
口径：12 月第 4 周，出库设备。
## 水位线与口径说明
截至 12 月 27 日，数据齐全。
"""

_ANOMALY = """[ANOMALY]
## 异常项
### **交付时效**
2.1 天，环比多 0.4 天。
口径：12 月第 4 周，自收货到交付。
"""


@pytest.mark.parametrize("has_anomaly,template", [(True, "orange"), (False, "turquoise")])
def test_feishu_card_structure(has_anomaly: bool, template: str) -> None:
    generated = _ANOMALY + _STABLE.split("\n", 1)[1] if has_anomaly else _STABLE
    detected, body = detect_anomaly_status(generated)
    assert detected == has_anomaly
    brief = present_brief(
        body,
        expert_name="售后质量专家 · 2a48f3dd",
        has_anomaly=detected,
        timezone_name="Asia/Shanghai",
        preference="偏好已应用：结论优先",
    )

    card = build_brief_card(brief, biz_date=_BIZ_DATE, has_anomaly=detected)
    assert json.loads(json.dumps(card, ensure_ascii=False)) == card
    assert card["config"]["wide_screen_mode"] is True
    assert card["config"]["enable_forward"] is False
    assert card["header"]["template"] == template
    assert card["header"]["title"]["content"] == "📊 每日早报 · 售后质量"
    status = "发现 1 项需关注" if has_anomaly else "核心指标平稳"
    assert card["header"]["subtitle"]["content"] == f"2026-12-28 周一 · {status}"
    elements = card["elements"]
    assert elements[0]["text"]["content"].startswith("📌 汇总 **1** 个板块（售后质量）")
    assert sum(element["tag"] == "hr" for element in elements) == (2 if has_anomaly else 1)
    assert elements[-2] == {
        "tag": "note",
        "elements": [{"tag": "plain_text", "content": "📅 售后质量：截至 12 月 27 日，数据齐全"}],
    }
    assert elements[-1]["elements"][0]["content"] == "💬 直接回复本消息可追问任意指标明细"
    if has_anomaly:
        assert elements[1]["text"]["content"] == "🔴 **异常关注**"
        assert elements[2]["text"] == {
            "tag": "lark_md",
            "content": "• **交付时效**　<font color='red'>**2.1 天**</font>\n环比多 0.4 天。",
        }
    else:
        assert elements[1]["text"]["content"] == "🟢 **平稳追踪**"
    serialized = json.dumps(card, ensure_ascii=False)
    assert "偏好已应用" not in serialized
    assert "口径：" not in serialized
    assert "2a48f3dd" not in serialized


@pytest.mark.parametrize(
    "name,expected",
    [
        ("一线生产看板专家 · 319cce93", "一线生产看板"),
        ("售后质量专家-2A48F3DD", "售后质量"),
        ("供应商绩效专家", "供应商绩效"),
        ("C端质检-2026", "C端质检-2026"),
        ("专家", "专家"),
    ],
)
def test_clean_expert_display_name(name: str, expected: str) -> None:
    assert clean_expert_display_name(name) == expected


def test_feishu_card_escapes_dynamic_text_and_caps_utf8_size() -> None:
    metric = "### 指标 [链接](https://example.com)\n" + "🚚质" * 1600 + "\n"
    brief = present_brief(
        f"## 异常项\n{metric}## 水位线与口径说明\n已核验的数据水位线",
        expert_name="质检专家",
        has_anomaly=True,
        timezone_name="Asia/Shanghai",
    )
    brief.sections[0].metrics.extend(brief.sections[0].metrics * 99)
    card = build_brief_card(brief, biz_date=_BIZ_DATE, has_anomaly=True, locale="en")
    content = json.dumps(card, ensure_ascii=False)
    assert len(content.encode("utf-8")) <= CARD_MAX_BYTES
    assert "[链接](" not in content
    assert "🔴 **Needs attention**" in content
    assert "指标 链接（https://example.com）" in content
    assert "已核验的数据水位线" in content
    assert "Some content was shortened. Reply for more details." in content
    assert 1 <= content.count("指标 链接") < 100


def test_fallback_uses_same_compact_content_without_font_or_technical_fields() -> None:
    brief = present_brief(
        "## 平稳项\n### **回收 <b>数据</b>**\n"
        "- <font color='green'>120 台（▼ 5 台）</font>\n"
        "口径：12 月第 4 周。\n## 水位线与口径说明\n"
        "截至 12-26；completeness=unverified；crawl_time=12-27\n"
        "公式：qualityReturns / sales；netQualityReturns 口径。\n"
        "这是用于检验脚注字数限制的一段很长的说明文字，包含测试时间截至日期与完整性。\n",
        expert_name="质检专家",
        has_anomaly=False,
        timezone_name="Asia/Shanghai",
    )
    assert len(brief.notes) == 1
    assert len(brief.notes[0]) <= 45
    assert brief.notes[0].startswith("📅 质检：截至 12-26，完整性待核验")
    fallback = render_brief_fallback(brief, biz_date=_BIZ_DATE, has_anomaly=False)
    assert "回收 数据：120 台（▼ 5 台）" in fallback
    assert all(
        markup not in fallback
        for markup in (
            "**",
            "###",
            "口径：",
            "<b>",
            "<font",
            "</font>",
            "completeness",
            "crawl_time",
            "qualityReturns",
            "netQualityReturns",
            "sales",
        )
    )


def test_aggregate_groups_metrics_and_keeps_each_stable_item_on_one_line() -> None:
    brief = BriefPresentation(
        expert_name="小通",
        preference="",
        sections=[
            BriefSection(
                "anomaly",
                [BriefMetric("积压量", ["300 台（▲ 10 台）", "高于上日"], "一线生产看板")],
            ),
            BriefSection(
                "stable",
                [
                    BriefMetric("C端质退率", ["1.47%（▼ 0.22pp，减少 34 单）"], "售后质量"),
                    BriefMetric("返修率", ["0.8%，环比持平"], "售后质量"),
                    BriefMetric("交付时效", ["2 天，环比持平"], "供应商绩效"),
                ],
            ),
        ],
        notes=[
            "📅 一线生产看板：截至 12-26",
            "📅 售后质量：截至 12-26",
            "📅 供应商绩效：截至 12-25",
        ],
        aggregate=True,
    )
    card = build_brief_card(brief, biz_date=_BIZ_DATE, has_anomaly=True)
    assert card["header"]["title"]["content"] == "📊 每日早报"
    divs = [element["text"]["content"] for element in card["elements"] if element["tag"] == "div"]
    assert divs[0] == (
        "📌 汇总 **3** 个板块（一线生产看板、售后质量、供应商绩效）｜ **1 项需关注** · **3 项平稳**"
    )
    assert (
        "**▸ 售后质量**\n• **C端质退率**：**1.47%**（▼ 0.22pp，减少 34 单）\n• **返修率**：**0.8%**，环比持平"
        in divs
    )
    assert "**▸ 供应商绩效**\n• **交付时效**：**2 天**，环比持平" in divs
    footnotes = [element["elements"] for element in card["elements"] if element["tag"] == "note"]
    assert [parts[0]["content"] for parts in footnotes] == [
        *brief.notes,
        "💬 直接回复本消息可追问任意指标明细",
    ]
    assert all(len(parts) == 1 for parts in footnotes)


def test_dirty_entries_and_unitless_metrics_do_not_contribute_to_anomaly_count() -> None:
    generated = """[AnomalyZ]
## 异常项
我会先加载工具 schema，然后拉取数据。[ANOMALY]
### [ANOMALYZ]
### 先拉取供应商数据
### 外部供应商合计交付时效
0.09
### 整体通过率
87.30%（▼ 0.05pp）
### 到货延迟
3 天（▲ 2 天）
截至 12-27 08:30，已逾期。
### 数据断更
待核验
### 额外风险
延迟 4 天。
## 平稳项
### 待初检
866 件（▲ 30 件）
### 另一指标
0.05 小时
### 次要观察
9 单
## 水位线与口径说明
截至 12-27 08:30。
"""
    detected, clean = detect_anomaly_status(generated)
    assert detected
    assert not any(phrase in clean.casefold() for phrase in ("[anomaly", "schema", "先拉取"))
    presentation = present_brief(
        clean,
        expert_name="供应商绩效",
        has_anomaly=detected,
        timezone_name="Asia/Shanghai",
        preference="偏好已应用：结论优先",
    )
    assert [[metric.title for metric in section.metrics] for section in presentation.sections] == [
        ["到货延迟", "数据断更"],
        ["整体通过率", "待初检"],
    ]
    card = build_brief_card(presentation, biz_date=_BIZ_DATE, has_anomaly=detected)
    assert card["header"]["subtitle"]["content"].endswith("发现 2 项需关注")
    rendered = json.dumps(card, ensure_ascii=False)
    assert all(
        part not in rendered
        for part in ("schema", "[ANOMALY", "0.09", "偏好已应用", "color='green'")
    )
    assert "**866 件**（▲ 30 件）" in rendered
    assert "**87.30%**（▼ 0.05pp）" in rendered
    assert "截至 12-27 08:30" in rendered
    assert "偏好已应用" not in render_brief_fallback(
        presentation, biz_date=_BIZ_DATE, has_anomaly=detected
    )


def test_wrong_markers_and_small_rate_fluctuation_do_not_trigger_alert() -> None:
    has_anomaly, body = detect_anomaly_status(
        "## 异常项\n### [ANOMALYZ]\n正在查询[all_stableXX]\n### 初检通过率\n87.30%（▼ 0.04pp）"
    )
    assert not has_anomaly
    assert "正在查询" not in body and "[" not in body
    brief = present_brief(
        body, expert_name="一线生产看板", has_anomaly=False, timezone_name="Asia/Shanghai"
    )
    card = build_brief_card(brief, biz_date=_BIZ_DATE, has_anomaly=True)
    assert card["header"]["template"] == "turquoise"
    assert card["header"]["subtitle"]["content"].endswith("核心指标平稳")
    assert "color='red'" not in json.dumps(card, ensure_ascii=False)


def test_markerless_negation_ignores_section_title() -> None:
    has_anomaly, _ = detect_anomaly_status("## 异常项\n无异常，未发现滞后，失败率为 0%。")
    assert not has_anomaly


@pytest.mark.parametrize("rejected", [False, True])
async def test_acknowledged_feishu_card_or_plain_text(rejected: bool) -> None:
    manager = MagicMock()
    channel = manager.get_channel.return_value
    channel.channel_type = "feishu"
    responses = [{"code": 230001}, {"code": 0}] if rejected else [{"code": 0}]
    channel._acquire_rate_slot = AsyncMock()
    channel._send_message = AsyncMock(side_effect=responses)
    card = {"header": {"template": "blue"}, "elements": []}
    push = FeishuCardPush("on_verified", card, "每日专家早报\n核心指标平稳")

    assert await send_feishu_card(manager, "ch1", push) == {"code": 0}
    channel._acquire_rate_slot.assert_awaited_once()
    calls = [call.kwargs for call in channel._send_message.await_args_list]
    assert [call["msg_type"] for call in calls] == (
        ["interactive", "text"] if rejected else ["interactive"]
    )
    assert {call["receive_id"] for call in calls} == {"on_verified"}
    assert {call["receive_id_type"] for call in calls} == {"union_id"}
    assert json.loads(calls[0]["content"]) == card
    if rejected:
        assert json.loads(calls[1]["content"]) == {"text": push.fallback_text}


async def test_no_immediate_fallback_for_uncertain_feishu_receipt() -> None:
    manager = MagicMock()
    channel = manager.get_channel.return_value
    channel.channel_type = "feishu"
    channel._acquire_rate_slot = AsyncMock()
    channel._send_message = AsyncMock(return_value={"code": -1, "msg": "http_error"})

    with pytest.raises(RuntimeError, match="unconfirmed"):
        await send_feishu_card(manager, "ch1", FeishuCardPush("on_verified", {}, "早报"))
    channel._send_message.assert_awaited_once()


async def test_card_only_delivery_does_not_send_fallback_on_rejection() -> None:
    manager = MagicMock()
    channel = manager.get_channel.return_value
    channel.channel_type = "feishu"
    channel._acquire_rate_slot = AsyncMock()
    channel._send_message = AsyncMock(return_value={"code": 230001})

    with pytest.raises(RuntimeError, match="card rejected"):
        await send_feishu_card(manager, "ch1", FeishuCardPush("on_verified", {}, None))
    channel._send_message.assert_awaited_once()


async def test_send_feishu_card_passes_stable_uuid_and_rechecks_lease() -> None:
    manager = MagicMock()
    channel = manager.get_channel.return_value
    channel.channel_type = "feishu"
    channel._acquire_rate_slot = AsyncMock()
    channel._send_message = AsyncMock(return_value={"code": 0, "data": {"msg_type": "interactive"}})
    push = FeishuCardPush(
        "on_verified",
        {"config": {"update_multi": True}},
        None,
        allow_text_fallback=False,
        delivery_key="brief_sug:sub_1:2026-12-28",
    )
    assert (await send_feishu_card(manager, "ch1", push))["code"] == 0
    assert channel._send_message.await_args.kwargs["delivery_key"] == push.delivery_key

    channel._send_message.reset_mock()
    with pytest.raises(RuntimeError, match="lease lost"):
        await send_feishu_card(manager, "ch1", push, pre_send_check=lambda: False)
    channel._send_message.assert_not_awaited()


async def test_send_feishu_card_skips_unsupported_delivery_key() -> None:
    manager = MagicMock()
    channel = manager.get_channel.return_value
    channel.channel_type = "feishu"
    channel._acquire_rate_slot = AsyncMock()
    calls: list[dict[str, object]] = []

    async def legacy_send(
        *, receive_id: str, receive_id_type: str, msg_type: str, content: str
    ) -> dict[str, object]:
        calls.append(
            {
                "receive_id": receive_id,
                "receive_id_type": receive_id_type,
                "msg_type": msg_type,
                "content": content,
            }
        )
        return {"code": 0, "data": {"msg_type": "interactive"}}

    channel._send_message = legacy_send
    daily = FeishuCardPush("on_verified", {"header": {"template": "blue"}}, "早报")
    suggestion = FeishuCardPush(
        "on_verified",
        {"config": {"update_multi": True}},
        None,
        allow_text_fallback=False,
        delivery_key="brief_sug:sub_1:2026-12-28",
    )
    assert (await send_feishu_card(manager, "ch1", daily))["code"] == 0
    assert (await send_feishu_card(manager, "ch1", suggestion))["code"] == 0
    assert len(calls) == 2
    assert all("delivery_key" not in call for call in calls)


async def test_send_feishu_card_rejects_replaced_adapter_after_rate_wait() -> None:
    manager = MagicMock()
    first = MagicMock()
    first.channel_type = "feishu"
    first._acquire_rate_slot = AsyncMock()
    first._send_message = AsyncMock(return_value={"code": 0, "data": {"msg_type": "interactive"}})
    second = MagicMock()
    second.channel_type = "feishu"
    manager.get_channel.return_value = first

    async def _swap() -> None:
        manager.get_channel.return_value = second

    first._acquire_rate_slot.side_effect = _swap
    with pytest.raises(RuntimeError, match="lease lost"):
        await send_feishu_card(manager, "ch1", FeishuCardPush("on_verified", {}, None))
    first._send_message.assert_not_awaited()
