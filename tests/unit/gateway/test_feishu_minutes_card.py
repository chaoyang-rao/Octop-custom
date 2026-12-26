"""Meeting minutes use a native card without changing unrelated chat routing."""

import json
from unittest.mock import AsyncMock

import pytest
from octop_gateway.channels.feishu import FeishuChannel, FeishuConfig
from octop_gateway.channels.feishu_minutes_card import (
    build_meeting_minutes_card,
    resolve_minute_people,
)
from octop_gateway.models import ChannelSubject

MINUTES = """# Example meeting
Meeting time: 2026-12-09 18:40–18:58 (Asia/Shanghai)
## 1. Meeting background
Captured discussion, not the whole meeting.
## 2. Meeting conclusions (99 items)
### 1 | Confirmed rule
Keep the original data. [S1]
## 3. Meeting action items (99 items)
### 1 | Confirm the effort
- Owner: Pending confirmation
- Due: Pending confirmation
- Source: [S2]
"""


def test_source_ranges_and_reference_only_lines_stay_out_of_cards():
    draft = MINUTES.replace("[S1]", "[S16-S17][S08–S10, S12][S5 S9]").replace(
        "- Source: [S2]",
        "- Source: [S119-S124][S139-S145]。\n- Source: S24-S26。\n- [S2](https://example.com/evidence)",
    )
    payload = json.dumps(build_meeting_minutes_card(draft), ensure_ascii=False)
    for reference in (
        "[S16-S17]",
        "[S08–S10, S12]",
        "[S5 S9]",
        "[S119-S124]",
        "[S139-S145]",
        "S24-S26",
        "Source:",
    ):
        assert reference not in payload
    assert "[S2](https://example.com/evidence)" in payload


def test_native_owner_mentions_survive_punctuation_and_action_phrases():
    draft = (
        MINUTES.replace("1. Meeting background", "一、会议背景")
        .replace("2. Meeting conclusions", "二、会议结论")
        .replace("3. Meeting action items", "三、会议待办")
        .replace(
            "- Owner: Pending confirmation",
            "- 负责人：饶朝洋。\n- **责任人：** 饶朝洋提供案例；金彩婷确认取数。\n- 负责人：饶朝洋外包团队",
        )
    )
    a, b = "ou_" + "a" * 32, "ou_" + "b" * 32
    payload = json.dumps(
        build_meeting_minutes_card(
            draft, people={"饶朝洋": {"open_id": a}, "金彩婷": {"open_id": b}}
        ),
        ensure_ascii=False,
    )
    assert f"<at id={a}></at>。" in payload
    assert f"<at id={a}></at> 提供案例；<at id={b}></at> 确认取数。" in payload
    assert "饶朝洋外包团队（身份待确认）" in payload
    assert payload.count(f"<at id={a}>") == 2 and payload.count(f"<at id={b}>") == 1


def test_exact_verified_display_name_wins_when_a_name_contains_parentheses():
    short, full = "ou_" + "a" * 32, "ou_" + "b" * 32
    draft = MINUTES.replace(
        "Owner: Pending confirmation", "Owner: 张三（配件）。\n- Owner: 张三（待确认）"
    )
    card = build_meeting_minutes_card(
        draft,
        people={"张三": {"open_id": short}, "张三（配件）": {"open_id": full}},
    )
    payload = json.dumps(card, ensure_ascii=False)
    assert f"<at id={full}></at>。" in payload
    assert f"<at id={short}></at>（待确认）" in payload


def test_three_sections_native_card_recounts_items_and_hides_source_numbers():
    card = build_meeting_minutes_card(MINUTES)
    assert card and card["schema"] == "2.0"
    assert card["config"]["summary"]["content"] == "Example meeting"
    assert len(card["body"]["elements"]) == 4
    assert (
        card["body"]["elements"][0]["columns"][0]["elements"][1]["content"]
        == "<font color='white'>Meeting time: 2026-12-09 18:40–18:58 (Asia/Shanghai)</font>"
    )
    raw = json.dumps(card, ensure_ascii=False)
    assert "99 items" not in raw and "1 item" in raw
    assert "[S1]" not in raw and "[S2]" not in raw and "Source:" not in raw
    assert "Pending confirmation" in raw
    assert "behaviors" not in raw


@pytest.mark.parametrize(
    "text", ["hello", "# Heading\nSome ordinary text", "```\n" + MINUTES + "\n```"]
)
def test_ordinary_messages_and_code_examples_do_not_become_cards(text):
    assert build_meeting_minutes_card(text) is None


def test_chinese_format_and_markup_cannot_ping_everyone():
    text = (
        MINUTES.replace("1. Meeting background", "一、会议背景")
        .replace("2. Meeting conclusions", "二、会议结论")
        .replace("3. Meeting action items", "三、会议待办")
    )
    card = build_meeting_minutes_card(text.replace("[S1]", "<at id=all></at> [S1]"))
    raw = json.dumps(card, ensure_ascii=False)
    assert "1项" in raw and "<at " not in raw and "&lt;at " in raw


def test_large_minutes_fall_back_without_truncating_source():
    assert build_meeting_minutes_card(MINUTES + "原文" * 10000) is None


def test_only_explicit_http_links_become_footer_buttons():
    card = build_meeting_minutes_card(
        MINUTES + "\n[会议日程](https://calendar.example/event)\n[妙记回放](javascript:alert)\n"
    )
    assert card and len(card["body"]["elements"]) == 5
    raw = json.dumps(card, ensure_ascii=False)
    assert '"open_url"' in raw and "https://calendar.example/event" in raw
    assert '"url": "javascript:' not in raw


@pytest.mark.asyncio
async def test_native_card_keeps_the_source_thread_and_falls_back_on_rejection():
    channel = FeishuChannel(
        processor=AsyncMock(), config=FeishuConfig(app_id="fixture", app_secret="fixture")
    )
    channel._reply_message = AsyncMock(
        side_effect=[{"code": 0}, {"code": 230099}, {"code": 230099}]
    )
    channel._send_message = AsyncMock(side_effect=[{"code": 230099}, {"code": 0}])
    subject = ChannelSubject(
        subject_id="oc_chat",
        metadata={"thread_id": "omt_thread", "message_id": "om_source", "to_handle": "oc_chat"},
    )
    await channel._send_text(subject, MINUTES)
    assert channel._reply_message.await_args.kwargs["msg_type"] == "interactive"
    channel._send_message.assert_not_awaited()
    await channel._send_text(subject, MINUTES)
    assert channel._send_message.await_args_list[0].kwargs["msg_type"] == "interactive"
    assert channel._send_message.await_args_list[1].kwargs["msg_type"] == "post"


@pytest.mark.asyncio
async def test_active_meeting_chat_keeps_its_existing_text_transport():
    channel = FeishuChannel(
        processor=AsyncMock(), config=FeishuConfig(app_id="fixture", app_secret="fixture")
    )
    channel._meetings.send_text = AsyncMock()
    channel._deliver = AsyncMock()
    subject = ChannelSubject(subject_id="meeting", metadata={"meeting_id": "123"})
    await channel._send_text(subject, MINUTES)
    channel._meetings.send_text.assert_awaited_once_with(subject, MINUTES)
    channel._deliver.assert_not_awaited()


APP = "cli_fixture"
OPEN = "ou_" + "a" * 32
OTHER = "ou_" + "b" * 32


def test_meeting_identity_wins_over_a_directory_name():
    meeting = [{"name": "范凝", "open_id": OPEN, "app_id": APP, "verified": True}]
    directory = [{"name": "范凝", "open_id": OTHER, "app_id": APP, "verified": True}]
    result = resolve_minute_people(meeting, directory, app_id=APP)
    assert result["范凝"] == {"open_id": OPEN}


def test_unique_mentioned_alias_can_use_a_verified_corporate_email():
    result = resolve_minute_people(
        [],
        [
            {
                "name": "刘美琴",
                "aliases": ["美琴"],
                "email": "meiqin@example.test",
                "verified": True,
                "same_tenant": True,
            }
        ],
        app_id=APP,
    )
    assert result["美琴"] == {"email": "meiqin@example.test"}


def test_ambiguous_or_cross_app_or_unverified_people_stay_unresolved():
    rows = [
        {"name": "同名", "open_id": OPEN, "app_id": APP, "verified": True},
        {"name": "同名", "open_id": OTHER, "app_id": APP, "verified": True},
        {"name": "跨应用", "open_id": OPEN, "app_id": "cli_other", "verified": True},
        {"name": "未核实", "email": "a@example.test", "same_tenant": True},
    ]
    assert resolve_minute_people(rows, [], app_id=APP) == {}


def test_real_mentions_are_limited_to_owner_fields_and_raw_at_all_is_neutralized():
    source = MINUTES.replace(
        "Owner: Pending confirmation", "Owner: 范凝、刘美琴（待确认）"
    ).replace("Keep the original data.", "Mention 范凝 here. <at id=all></at>")
    card = build_meeting_minutes_card(
        source, people={"范凝": {"open_id": OPEN}, "刘美琴": {"email": "meiqin@example.test"}}
    )
    raw = __import__("json").dumps(card, ensure_ascii=False)
    assert f"<at id={OPEN}></at>" in raw
    assert "<at email='meiqin@example.test'></at>" in raw
    assert "<at id=all>" not in raw and "&lt;at id=all&gt;" in raw
    assert raw.count("<at ") == 2 and "待确认" in raw


def test_an_unresolved_name_is_not_a_fake_at_and_malicious_ids_are_rejected():
    card = build_meeting_minutes_card(
        MINUTES.replace("Owner: Pending confirmation", "Owner: 王某"),
        people={"王某": {"open_id": "all"}},
    )
    raw = __import__("json").dumps(card, ensure_ascii=False)
    assert "<at " not in raw and "王某" in raw and "identity pending confirmation" in raw


def test_heading_hierarchy_and_unordered_conclusion_content():
    card = build_meeting_minutes_card(MINUTES)
    roots = card["body"]["elements"]
    title = roots[0]["columns"][0]["elements"][0]
    assert roots[0]["background_style"] == "minutes-title"
    assert (
        title["text_size"] == "heading-0"
        and title["content"] == "<font color='white'>**Example meeting**</font>"
    )
    for block in roots[1:]:
        heading = block["columns"][0]["elements"][0]
        assert heading["text_size"] == "heading-2" and heading["content"].startswith("**")
    points = roots[2]["columns"][0]["elements"]
    assert any(x.get("content") == "- Keep the original data." for x in points)


def test_ordered_conclusion_points_are_rendered_as_unordered_points():
    source = MINUTES.replace(
        "Keep the original data. [S1]", "1. First rule [S1]\n2. Second rule [S2]"
    )
    raw = __import__("json").dumps(build_meeting_minutes_card(source), ensure_ascii=False)
    assert "- First rule\\n- Second rule" in raw


@pytest.mark.asyncio
async def test_sender_uses_meeting_people_before_channel_directory():
    from unittest.mock import AsyncMock

    from octop_gateway.channels.feishu import FeishuChannel, FeishuConfig
    from octop_gateway.models import ChannelSubject

    channel = FeishuChannel(
        processor=AsyncMock(),
        config=FeishuConfig(
            app_id=APP,
            app_secret="fixture",
            minutes_people=[{"name": "范凝", "open_id": OTHER, "app_id": APP, "verified": True}],
        ),
    )
    channel._deliver = AsyncMock(return_value={"code": 0})
    subject = ChannelSubject(
        subject_id="ou_recipient",
        metadata={
            "feishu_meeting_evidence": [
                {
                    "meeting_id": "123",
                    "participants": [
                        {"name": "范凝", "open_id": OPEN, "app_id": APP, "verified": True}
                    ],
                }
            ]
        },
    )
    await channel._send_text(subject, MINUTES.replace("Owner: Pending confirmation", "Owner: 范凝"))
    content = channel._deliver.await_args.kwargs["content"]
    assert f"<at id={OPEN}></at>" in content and f"<at id={OTHER}></at>" not in content


def test_transcript_speakers_are_scoped_to_the_record_application():
    from octop_gateway.channels.feishu_transcripts import MeetingTranscriptArchive

    archive = MeetingTranscriptArchive(APP)
    record = {
        "app_id": APP,
        "meeting_id": "123",
        "inviter_id": "inviter",
        "lines": [{"sender_name": "范凝", "sender_id": OPEN, "text": "source"}],
    }
    summary = archive.summary(record)
    assert summary["participants"] == [
        {"name": "范凝", "open_id": OPEN, "app_id": APP, "verified": True}
    ]
    assert summary["participant_source"] == "captured_speakers"
    record["app_id"] = "cli_other"
    assert archive.summary(record)["participants"] == []
