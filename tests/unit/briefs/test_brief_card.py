from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from octop.infra.briefs.card import (
    CARD_MAX_BYTES,
    build_brief_card,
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


@pytest.mark.parametrize(
    "has_anomaly,template,icon", [(True, "orange", "📊"), (False, "blue", "☀️")]
)
def test_feishu_card_structure(has_anomaly: bool, template: str, icon: str) -> None:
    generated = _ANOMALY + _STABLE.split("\n", 1)[1] if has_anomaly else _STABLE
    detected, body = detect_anomaly_status(generated)
    assert detected == has_anomaly
    brief = present_brief(
        body,
        expert_name="售后质量专家",
        has_anomaly=detected,
        timezone_name="Asia/Shanghai",
        preference="偏好已应用：结论优先",
    )

    card = build_brief_card(brief, biz_date=_BIZ_DATE, has_anomaly=detected)
    assert json.loads(json.dumps(card, ensure_ascii=False)) == card
    assert card["config"]["wide_screen_mode"] is True
    assert card["config"]["enable_forward"] is False
    assert card["header"]["template"] == template
    assert card["header"]["title"]["content"] == f"{icon} 每日专家早报 · 售后质量专家"
    assert card["header"]["subtitle"]["content"].startswith("2026-12-28 周一 · ")
    elements = card["elements"]
    assert elements[0]["elements"] == [{"tag": "plain_text", "content": "偏好已应用：结论优先"}]
    assert sum(element["tag"] == "hr" for element in elements) == (2 if has_anomaly else 1)
    assert elements[-2] == {
        "tag": "note",
        "elements": [{"tag": "plain_text", "content": "截至 12 月 27 日，数据齐全。"}],
    }
    assert elements[-1]["tag"] == "note"
    assert elements[-1]["elements"][0]["content"] == "💬 直接回复本消息即可继续追问任意指标明细"
    assert "###" not in json.dumps(card, ensure_ascii=False)
    if has_anomaly:
        assert elements[1]["text"]["content"] == "🔴 **异常关注**"
        assert elements[2]["text"] == {
            "tag": "lark_md",
            "content": "**交付时效**\n**2.1 天**，环比多 **0.4 天**。",
        }
        assert elements[3] == {
            "tag": "note",
            "elements": [{"tag": "plain_text", "content": "口径：12 月第 4 周，自收货到交付。"}],
        }
    else:
        assert elements[1]["text"]["content"] == "🟢 **平稳追踪**"
    assert all(
        "\n" not in part["content"]
        for element in elements
        for part in element.get("elements", [])
        if part["tag"] == "plain_text"
    )


def test_feishu_card_escapes_dynamic_text_and_caps_utf8_size() -> None:
    metric = "### 指标 [链接](https://example.com)\n" + "🚚质" * 1600 + "\n"
    brief = present_brief(
        f"## 异常项\n{metric * 10}## 水位线与口径说明\n已核验的数据水位线",
        expert_name="质检专家",
        has_anomaly=True,
        timezone_name="Asia/Shanghai",
    )
    card = build_brief_card(brief, biz_date=_BIZ_DATE, has_anomaly=True, locale="en")
    content = json.dumps(card, ensure_ascii=False)
    assert len(content.encode("utf-8")) <= CARD_MAX_BYTES
    assert "［链接］" not in content  # Link syntax was normalized before entering lark_md.
    assert "[链接](" not in content
    assert "🔴 **Needs attention**" in content
    assert "指标 链接（https://example.com）" in content
    assert "已核验的数据水位线" in content
    assert "Some content was shortened. Reply for more details." in content
    assert content.count("指标 链接") < 10


def test_fallback_cleans_markdown_and_keeps_metric_details() -> None:
    brief = present_brief(
        "## 异常项\n### **回收 <b>数据</b>**\n- **120 台**，_环比少 5 台_。\n"
        "阈值：大于 0。\n> 100 台为高位。\n口径：12 月第 4 周。\n## 水位线与口径说明\n截至 12 月 27 日，[查询](https://example.com)。",
        expert_name="质检专家",
        has_anomaly=True,
        timezone_name="Asia/Shanghai",
    )
    fallback = render_brief_fallback(brief, biz_date=_BIZ_DATE, has_anomaly=True)
    assert "• 回收 数据\n120 台，环比少 5 台。" in fallback
    assert "＞ 100 台为高位。\n口径：12 月第 4 周。" in fallback
    assert "截至 12 月 27 日，查询（https://example.com）。" in fallback
    assert all(markup not in fallback for markup in ("**", "###", "_", "<b>", "[查询]"))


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
