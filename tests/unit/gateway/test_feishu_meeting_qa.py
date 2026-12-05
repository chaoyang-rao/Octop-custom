"""Real-time meeting questions stay in their meeting and reuse the normal processor."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from octop_gateway.channels.feishu import FeishuChannel, FeishuConfig
from octop_gateway.channels.feishu_meetings import FeishuMeetingRuntime
from octop_gateway.media import MediaBackend
from octop_gateway.models import ChannelSubject, FileContent, MessageEvent


async def _noop(message):
    yield MessageEvent.completed()


class _ArchiveBackend(MediaBackend):
    def __init__(self):
        self.files = {}

    async def save(self, data, key):
        self.files[key] = data

    async def read(self, key):
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    async def exists(self, key):
        return key in self.files


def _meeting_query(channel, sender="ou_inviter"):
    return channel.parse_inbound(
        {
            "message_id": "query",
            "chat_id": "oc_private",
            "chat_type": "p2p",
            "message_type": "text",
            "content": json.dumps({"text": "我刚刚开的会议，你有转写吗"}),
            "sender": {"sender_id": sender},
        }
    )


@pytest.mark.asyncio
async def test_received_transcript_survives_end_and_channel_restart(channel):
    backend = _ArchiveBackend()
    channel.set_media_backend(backend)
    session = _session(channel)
    lines = [_event(f"第{i}句原文", key=str(i)) for i in range(70)]
    lines.append(_event("第0句修订原文", key="0"))
    ended = {
        "payload": {
            "meeting": {"id": session.meeting_id},
            "participant_left_items": [{"leave_reason": 2}],
        }
    }
    _http(channel, {"code": 0, "data": {"events": lines}}, {"code": 0, "data": {"events": [ended]}})
    assert await channel._meetings.poll_once(session)
    assert not await channel._meetings.poll_once(session)
    restarted = FeishuChannel(_noop, FeishuConfig(app_id="qa-test-app", app_secret="test"))
    restarted.set_media_backend(backend)
    query = _meeting_query(restarted)
    await restarted._preprocess_inbound(query)
    evidence = query.metadata.get("feishu_meeting_evidence")
    assert evidence and evidence[0]["meeting_id"] == session.meeting_id
    assert evidence[0]["status"] == "ended" and evidence[0]["sentence_count"] == 70
    transcript = (await backend.read(evidence[0]["transcript_key"])).decode()
    assert "第0句修订原文" in transcript and "第69句原文" in transcript
    assert "第0句原文" not in transcript


@pytest.mark.asyncio
async def test_meeting_archive_is_not_visible_to_another_sender_or_app(channel):
    backend = _ArchiveBackend()
    channel.set_media_backend(backend)
    session = _session(channel)
    _http(channel, {"code": 0, "data": {"events": [_event("实际转写")]}})
    await channel._meetings.poll_once(session)
    other_sender = _meeting_query(channel, "ou_other")
    await channel._preprocess_inbound(other_sender)
    assert not other_sender.metadata.get("feishu_meeting_evidence")
    other_app = FeishuChannel(_noop, FeishuConfig(app_id="another-app", app_secret="test"))
    other_app.set_media_backend(backend)
    query = _meeting_query(other_app)
    await other_app._preprocess_inbound(query)
    assert not query.metadata.get("feishu_meeting_evidence")


@pytest.mark.asyncio
async def test_rejoining_same_meeting_preserves_earlier_received_lines(channel):
    backend = _ArchiveBackend()
    channel.set_media_backend(backend)
    first = _session(channel)
    _http(channel, {"code": 0, "data": {"events": [_event("重启前的原文", key="before")]}})
    await channel._meetings.poll_once(first)
    channel._meetings.end(first.meeting_id)
    second = _session(channel)
    _http(channel, {"code": 0, "data": {"events": [_event("重启后的原文", key="after")]}})
    await channel._meetings.poll_once(second)
    query = _meeting_query(channel)
    await channel._preprocess_inbound(query)
    entry = query.metadata["feishu_meeting_evidence"][0]
    transcript = (await backend.read(entry["transcript_key"])).decode()
    assert entry["sentence_count"] == 2
    assert "重启前的原文" in transcript and "重启后的原文" in transcript


@pytest.mark.asyncio
async def test_storage_failure_does_not_stop_receiving_or_claim_a_saved_transcript(channel):
    backend = _ArchiveBackend()
    backend.save = AsyncMock(side_effect=OSError("disk unavailable"))
    channel.set_media_backend(backend)
    session = _session(channel)
    _http(channel, {"code": 0, "data": {"events": [_event("真实收到的文字")]}})
    assert await channel._meetings.poll_once(session)
    query = _meeting_query(channel)
    await channel._preprocess_inbound(query)
    evidence = query.metadata["feishu_meeting_evidence"][0]
    assert evidence["admitted"] and evidence["transcript_updates"] == 1
    assert not evidence["saved"] and "transcript_key" not in evidence
    assert not session.closed


@pytest.mark.asyncio
async def test_final_packet_keeps_received_text_without_starting_a_late_answer(channel):
    backend = _ArchiveBackend()
    channel.set_media_backend(backend)
    session = _session(channel)
    event = _event("小通，这是最后一句", key="last")
    event["payload"]["meeting"].update(
        start_time=str(int(time.time()) - 60), end_time=str(int(time.time()) - 1)
    )
    _http(channel, {"code": 0, "data": {"events": [event]}})
    assert not await channel._meetings.poll_once(session)
    query = _meeting_query(channel)
    await channel._preprocess_inbound(query)
    entry = query.metadata["feishu_meeting_evidence"][0]
    assert entry["status"] == "ended" and entry["sentence_count"] == 1
    assert "这是最后一句" in (await backend.read(entry["transcript_key"])).decode()
    channel._enqueue_callback.assert_not_called()


@pytest.fixture
async def channel():
    ch = FeishuChannel(_noop, FeishuConfig(app_id="qa-test-app", app_secret="test"))
    ch._running = True
    ch._bot_open_id = "ou_bot"
    ch._bot_name = "小通"
    ch._send_message = AsyncMock(return_value={"code": 0})
    ch._get_auth_headers = AsyncMock(return_value={"Authorization": "Bearer test-app-token"})
    ch._enqueue_callback = MagicMock()
    yield ch
    await ch._meetings.stop()


def _event(
    text,
    *,
    mid="11111111111111111",
    key="s1",
    event_id=None,
    kind="transcript",
    user="ou_human",
    user_type=1,
    age=0,
):
    actor = {"id": user, "user_name": "Tester", "user_type": user_type}
    stamp = str(int((time.time() - age) * 1000))
    payload = {"meeting": {"id": int(mid), "topic": "Meeting"}}
    if kind == "transcript":
        payload["transcript_received_items"] = [
            {
                "speaker": actor,
                "sentence_id": key,
                "text": text,
                "start_time_ms": stamp,
                "end_time_ms": stamp,
            }
        ]
    else:
        payload["chat_received_items"] = [
            {"operator": actor, "message_id": key, "content": text, "send_time": stamp}
        ]
    return {
        "event_id": event_id or key + text,
        "event_type": "transcript_received" if kind == "transcript" else "chat_received",
        "event_time": stamp,
        "payload": payload,
    }


def _session(channel, mid="11111111111111111"):
    assert isinstance(channel._meetings, FeishuMeetingRuntime)
    return channel._meetings.open_session(mid, "ou_inviter", poll=False)


def _http(channel, *bodies, status=200):
    http = MagicMock()
    contexts = []
    for body in bodies:
        response = MagicMock(status=status)
        response.json = AsyncMock(return_value=body)
        response.headers = {"x-tt-logid": "qa-log-id"}
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=False)
        contexts.append(context)
    http.get.side_effect = contexts
    http.post.side_effect = contexts
    channel._ensure_http = AsyncMock(return_value=http)
    return http


@pytest.mark.asyncio
async def test_only_addressed_questions_reach_agent_with_recent_background(channel):
    session = _session(channel)
    channel._meetings.consume(
        session, [_event("本周出库量下降了"), _event("小通，分析一下原因", key="s2")]
    )
    channel._enqueue_callback.assert_not_called()
    channel._meetings.flush_questions(session, now=time.monotonic() + 3)
    message = channel._enqueue_callback.call_args.args[0]
    assert "本周出库量下降了" in message.text
    assert "小通，分析一下原因" in message.text
    assert message.metadata["meeting_id"] == session.meeting_id
    assert message.metadata["bot_mentioned"] is True
    assert message.channel_subject.subject_id == "meeting:" + session.meeting_id


@pytest.mark.asyncio
async def test_transcript_revisions_debounce_and_duplicate_question_is_not_replayed(channel):
    session = _session(channel)
    first = _event("小通", key="s1")
    revised = _event("小通，今天进展怎样", key="s1")
    channel._meetings.consume(session, [first, revised, revised])
    channel._meetings.flush_questions(session, now=time.monotonic() + 3)
    channel._meetings.consume(session, [_event("小通，今天进展怎样？", key="s1")])
    channel._meetings.flush_questions(session, now=time.monotonic() + 3)
    assert channel._enqueue_callback.call_count == 1
    assert len(session.context) == 1


@pytest.mark.asyncio
async def test_actual_api_iso_timestamps_activate_voice_questions(channel):
    session = _session(channel)
    event = _event("小通，请介绍一下", key="iso")
    iso = datetime.now(UTC).isoformat()
    event["event_time"] = iso
    item = event["payload"]["transcript_received_items"][0]
    item["start_time_ms"] = item["end_time_ms"] = iso
    channel._meetings.consume(session, [event])
    channel._meetings.flush_questions(session, now=time.monotonic() + 3)
    channel._enqueue_callback.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("end_offset", [0, -60])
async def test_dirty_meeting_end_time_keeps_transcription_active(channel, end_offset):
    session = _session(channel)
    event = _event("小通，请继续转写")
    start = int(time.time()) - 30
    # The official VC CLI treats end_time <= start_time as an ongoing snapshot.
    event["payload"]["meeting"].update(start_time=str(start), end_time=str(start + end_offset))
    channel._meetings.consume(session, [event])
    channel._meetings.flush_questions(session, now=time.monotonic() + 3)
    assert not session.closed
    channel._enqueue_callback.assert_called_once()


@pytest.mark.asyncio
async def test_poll_continues_from_join_snapshot_to_live_transcript(channel):
    session = _session(channel)
    stamp = str(int(time.time()) - 10)
    meeting = {"id": session.meeting_id, "start_time": stamp, "end_time": stamp}
    joined = {"event_id": "join", "payload": {"meeting": meeting, "participant_joined_items": []}}
    speech = _event("小通，请介绍一下", user={"open_id": "ou_speaker"})
    speech["payload"]["meeting"] = meeting
    http = _http(
        channel,
        {"code": 0, "data": {"events": [joined], "page_token": "joined"}},
        {"code": 0, "data": {"events": [speech], "page_token": "spoken"}},
    )
    assert await channel._meetings.poll_once(session)
    assert await channel._meetings.poll_once(session)
    channel._meetings.flush_questions(session, now=time.monotonic() + 3)
    assert http.get.call_args_list[1].kwargs["params"]["page_token"] == "joined"
    assert session.transcript_updates == 1
    assert channel._enqueue_callback.call_args.args[0].metadata["sender_id"] == "ou_speaker"


@pytest.mark.asyncio
async def test_real_end_time_still_closes_transcription(channel):
    session = _session(channel)
    event = _event("小通，不能在结束后回复")
    event["payload"]["meeting"].update(
        start_time=str(int(time.time()) - 60), end_time=str(int(time.time()) - 5)
    )
    channel._meetings.consume(session, [event])
    assert session.closed
    channel._enqueue_callback.assert_not_called()


@pytest.mark.asyncio
async def test_meeting_ended_leave_reason_closes_dirty_snapshot(channel):
    session = _session(channel)
    event = _event("不能发送")
    event["event_type"] = "participant_left"
    event["payload"]["meeting"].update(start_time="1776410100", end_time="1776410100")
    event["payload"]["participant_left_items"] = [
        {"participant": {"id": "ou_other"}, "leave_reason": 2}
    ]
    channel._meetings.consume(session, [event])
    assert session.closed


@pytest.mark.asyncio
async def test_nested_speaker_open_id_routes_the_question(channel):
    session = _session(channel)
    event = _event(
        "小通，请总结", kind="chat", user={"open_id": "ou_human", "union_id": "on_human"}
    )
    channel._meetings.consume(session, [event])
    assert channel._enqueue_callback.call_args.args[0].metadata["sender_id"] == "ou_human"


@pytest.mark.asyncio
async def test_nested_bot_id_is_not_treated_as_a_human_question(channel):
    session = _session(channel)
    channel._meetings.consume(
        session, [_event("小通，请总结", kind="chat", user={"open_id": "ou_bot"})]
    )
    channel._enqueue_callback.assert_not_called()
    assert not session.context


@pytest.mark.asyncio
async def test_transcription_diagnostics_count_updates_without_logging_speech(channel, caplog):
    caplog.set_level(logging.INFO, logger="octop_gateway.channels.feishu_meetings")
    session = _session(channel)
    channel._meetings.consume(
        session, [_event("会议私密内容不要写入运行日志", key="s1"), _event("下一句", key="s2")]
    )
    channel._meetings.end(session.meeting_id)
    assert "transcription started" in caplog.text
    assert "transcript_updates=2" in caplog.text
    assert "reason=closed" in caplog.text
    assert "会议私密内容" not in caplog.text


@pytest.mark.asyncio
async def test_read_error_records_platform_request_id(channel, caplog):
    session = _session(channel)
    _http(channel, {"code": 122001, "msg": "meeting status unexpected"}, status=400)
    assert await channel._meetings.poll_once(session) is False
    assert "qa-log-id" in caplog.text and "122001" in caplog.text


@pytest.mark.asyncio
async def test_meeting_end_cancels_model_turn_without_cancelling_channel_worker(channel):
    session = _session(channel)
    entered, closed = asyncio.Event(), asyncio.Event()

    async def processor(message):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()
        yield MessageEvent.completed()

    channel._processor = processor
    channel._meetings.consume(session, [_event("小通，分析一下", kind="chat")])
    message = channel._enqueue_callback.call_args.args[0]
    worker = asyncio.create_task(channel.handle_inbound(message))
    await entered.wait()
    channel._meetings.end(session.meeting_id)
    await worker
    assert closed.is_set()
    assert not worker.cancelled()


@pytest.mark.asyncio
@pytest.mark.parametrize("user,user_type", [("ou_bot", 1), ("another_bot", 2), ("another_bot", 10)])
async def test_bot_messages_do_not_create_self_reply_loops(channel, user, user_type):
    session = _session(channel)
    channel._meetings.consume(
        session, [_event("小通，请继续", kind="chat", user=user, user_type=user_type)]
    )
    channel._enqueue_callback.assert_not_called()
    assert not session.context


@pytest.mark.asyncio
async def test_chat_question_is_immediate_and_old_questions_only_supply_context(channel):
    session = _session(channel)
    channel._meetings.consume(session, [_event("小通，旧的问题", key="old", kind="chat", age=3600)])
    channel._enqueue_callback.assert_not_called()
    channel._meetings.consume(session, [_event("/ask 总结这次会议", key="fresh", kind="chat")])
    assert channel._enqueue_callback.call_count == 1
    assert "旧的问题" in channel._enqueue_callback.call_args.args[0].text
    assert channel._enqueue_callback.call_args.args[0].text.startswith("总结这次会议")


@pytest.mark.asyncio
async def test_meetings_have_separate_context_and_wrong_meeting_events_are_ignored(channel):
    first = _session(channel)
    second = _session(channel, "22222222222222222")
    channel._meetings.consume(first, [_event("第一场的业务数据")])
    channel._meetings.consume(first, [_event("小通，不能串会", mid=second.meeting_id, kind="chat")])
    channel._meetings.consume(
        second, [_event("小通，第二场问题", mid=second.meeting_id, kind="chat")]
    )
    message = channel._enqueue_callback.call_args.args[0]
    assert "第一场的业务数据" not in message.text
    assert message.channel_subject.subject_id == "meeting:" + second.meeting_id
    assert channel._enqueue_callback.call_count == 1


@pytest.mark.asyncio
async def test_context_is_bounded(channel):
    session = _session(channel)
    channel._meetings.consume(session, [_event("x" * 3000, key=str(i)) for i in range(80)])
    channel._meetings.consume(session, [_event("小通，概括一下", kind="chat", key="question")])
    message = channel._enqueue_callback.call_args.args[0]
    assert len(session.context) <= 40
    assert len(message.text) < 15000


@pytest.mark.asyncio
async def test_same_bot_cannot_attach_two_channels_to_the_same_meeting(channel):
    first = _session(channel)
    other = FeishuChannel(_noop, FeishuConfig(app_id="qa-test-app", app_secret="test"))
    other._running = True
    assert other._meetings.open_session(first.meeting_id, "ou_other", poll=False) is None
    assert not other._meetings.sessions
    other._meetings.end_for_app(first.meeting_id)
    assert first.closed


@pytest.mark.asyncio
async def test_poll_uses_next_cursor_even_at_end_of_current_page(channel):
    session = _session(channel)
    http = _http(
        channel,
        {"code": 0, "data": {"events": [], "has_more": False, "page_token": "next-cursor"}},
        {"code": 0, "data": {"events": [], "has_more": False, "page_token": "later-cursor"}},
    )
    await channel._meetings.poll_once(session)
    await channel._meetings.poll_once(session)
    assert http.get.call_args_list[1].kwargs["params"]["page_token"] == "next-cursor"
    assert http.get.call_args.kwargs["params"]["meeting_id"] == session.meeting_id
    assert http.get.call_args.kwargs["headers"]["Authorization"] == "Bearer test-app-token"


@pytest.mark.asyncio
async def test_bot_leaving_after_admission_stops_without_waiting_for_waiting_room_grace(channel):
    session = _session(channel)
    _http(channel, {"code": 0, "data": {"events": []}}, {"code": 10005})
    assert await channel._meetings.poll_once(session) is True
    assert session.admitted
    assert await channel._meetings.poll_once(session) is False
    assert session.closed


@pytest.mark.asyncio
async def test_reinvite_can_attach_only_after_application_identity_read_succeeds(channel):
    mid = "11111111111111111"
    http = _http(channel, {"code": 0, "data": {"events": []}})
    # Keep the listener parked after the authorization probe so this is offline.
    channel._meetings._poll = AsyncMock()
    assert await channel._meetings.attach_if_present(mid, "ou_inviter") is True
    assert mid in channel._meetings.sessions
    assert http.get.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("end_offset,expected", [(0, True), (20, False)])
async def test_reinvite_uses_the_same_meeting_end_rule_as_live_polling(
    channel, end_offset, expected
):
    stamp = int(time.time()) - 30
    _http(
        channel,
        {
            "code": 0,
            "data": {
                "events": [
                    {
                        "payload": {
                            "meeting": {
                                "id": "11111111111111111",
                                "start_time": str(stamp),
                                "end_time": str(stamp + end_offset),
                            }
                        }
                    }
                ]
            },
        },
    )
    channel._meetings._poll = AsyncMock()
    assert await channel._meetings.attach_if_present("11111111111111111", "ou_inviter") is expected


@pytest.mark.asyncio
async def test_failed_read_never_adopts_a_meeting(channel):
    _http(channel, {"code": 10005}, status=403)
    assert await channel._meetings.attach_if_present("11111111111111111", "ou_inviter") is False
    assert not channel._meetings.sessions


@pytest.mark.asyncio
async def test_normal_agent_reply_goes_to_original_meeting_and_not_im(channel):
    session = _session(channel)
    received = []

    async def processor(message):
        received.append(message)
        yield MessageEvent.thinking("private reasoning")
        yield MessageEvent.tool_start("sensitive_tool")
        yield MessageEvent.delta("分析结论")
        yield MessageEvent.completed()

    channel._processor = processor
    http = _http(channel, {"code": 0, "data": {}})
    channel._meetings.consume(session, [_event("小通，请分析", kind="chat")])
    message = channel._enqueue_callback.call_args.args[0]
    await channel.handle_inbound(message)
    assert len(received) == 1
    request = http.post.call_args
    assert request.args[0].endswith("/vc/v1/bots/message")
    assert request.kwargs["json"]["meeting_id"] == session.meeting_id
    assert request.kwargs["json"]["content"] == "分析结论"
    assert request.kwargs["json"]["msg_type"] == "text"
    assert request.kwargs["json"]["uuid"]
    channel._send_message.assert_not_called()


@pytest.mark.asyncio
async def test_meeting_end_discards_pending_question_and_late_agent_reply(channel):
    session = _session(channel)
    channel._meetings.consume(session, [_event("小通，请分析")])
    channel._meetings.end(session.meeting_id)
    channel._meetings.flush_questions(session, now=time.monotonic() + 3)
    await channel._send_text(
        ChannelSubject(
            subject_id="meeting:" + session.meeting_id, metadata={"meeting_id": session.meeting_id}
        ),
        "迟到的回答",
    )
    channel._enqueue_callback.assert_not_called()
    channel._send_message.assert_not_called()


@pytest.mark.asyncio
async def test_permission_error_stops_session_and_notifies_once(channel):
    session = _session(channel)
    _http(channel, {"code": 99991672, "msg": "access denied"}, status=403)
    assert await channel._meetings.poll_once(session) is False
    await channel._meetings.notify_failure(session, "读取", 99991672)
    assert channel._send_message.await_count == 1
    assert (
        "vc:meeting.bot.join:write"
        in json.loads(channel._send_message.call_args.kwargs["content"])["text"]
    )
    assert session.closed


@pytest.mark.asyncio
async def test_send_permission_error_never_falls_back_to_im_group(channel):
    session = _session(channel)
    http = _http(channel, {"code": 99991672}, status=403)
    subject = ChannelSubject(
        subject_id="meeting:" + session.meeting_id, metadata={"meeting_id": session.meeting_id}
    )
    with pytest.raises(RuntimeError):
        await channel._send_text(subject, "回答")
    assert http.post.call_args.args[0].endswith("/vc/v1/bots/message")
    notice = channel._send_message.call_args.kwargs
    assert notice["receive_id"] == "ou_inviter"
    assert "vc:meeting.message:write" in json.loads(notice["content"])["text"]


@pytest.mark.asyncio
async def test_media_and_internal_hints_do_not_escape_to_normal_im(channel):
    session = _session(channel)
    http = _http(channel, {"code": 0})
    subject = ChannelSubject(
        subject_id="meeting:" + session.meeting_id, metadata={"meeting_id": session.meeting_id}
    )
    await channel._send_media(
        subject, FileContent(filename="report.xlsx", local_path="report.xlsx")
    )
    assert http.post.call_args.args[0].endswith("/vc/v1/bots/message")
    channel._send_message.assert_not_called()


@pytest.mark.asyncio
async def test_stop_cancels_polling(channel):
    session = channel._meetings.open_session("11111111111111111", "ou_inviter")
    channel._meetings.poll_once = AsyncMock(side_effect=asyncio.CancelledError)
    await channel._meetings.stop()
    assert session.closed
    assert not channel._meetings.sessions
