"""Unit tests for Phase 2 personal Feishu read-only aggregator, hub brief, and chat tool."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from octop.config import OctopConfig
from octop.infra.briefs.personal_feishu import (
    AUTH_DEGRADED_MESSAGE,
    PERSONAL_FEISHU_SOURCES,
    PersonalFeishuCollector,
    _parse_vc_display_info,
    build_personal_feishu_tools,
    hub_personal_feishu_sources,
    personal_feishu_to_brief_metrics,
    sanitize_personal_text,
    user_has_personal_feishu_capability,
    verify_attended_meetings,
)
from octop.infra.briefs.runner import DailyBriefService
from octop.infra.connectors.accounts.actor import authenticated_vault_actor
from octop.infra.connectors.builder import validate_create_credentials
from octop.infra.connectors.crypto import encrypt_credentials
from octop.infra.connectors.service import ConnectorService
from octop.infra.crypto.fernet import encrypt_json
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.services import RepoBundle
from octop.infra.errors import ErrorCode, OctopError

# 2026-12-28 08:35 Asia/Shanghai (Monday)
_NOW_UTC = datetime(2026, 12, 28, 0, 35, tzinfo=UTC)
_INTERACTIVE_OK = {"code": 0, "data": {"msg_type": "interactive", "message_id": "om_hub_pf"}}
_STABLE_BIZ = (
    "[ALL_STABLE]\n## 平稳项\n### 质退率\n**0.8%**，环比持平。\n"
    "口径：12 月第 4 周。\n## 水位线与口径说明\n截至 12 月 27 日。"
)


@pytest.fixture
def repos(tmp_path: Path) -> RepoBundle:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    bundle = RepoBundle.from_pool(pool)
    yield bundle
    pool.close()


def _create_feishu_connector(
    repos: RepoBundle,
    *,
    user_id: int,
    instance_id: str = "conn_pf_alice",
    app_id: str = "cli_ab9bb766ef389bfa",
    app_secret: str = "sec_alice",
    cli_config_key: str = "cfg_alice",
    default_as: str = "user",
    shared: bool = False,
) -> str:
    repos.connector_repo.create(
        instance_id=instance_id,
        user_id=user_id,
        kind="feishu-cli",
        display_name=f"个人飞书-{instance_id}",
        mcp_server_name=f"feishu_{instance_id}",
        shared=shared,
    )
    blob = encrypt_credentials(
        repos.secret_repo,
        {
            "app_id": app_id,
            "app_secret": app_secret,
            "cli_config_key": cli_config_key,
            "default_as": default_as,
        },
    )
    repos.connector_repo.upsert_credentials(instance_id=instance_id, blob=blob)
    return instance_id


def _bind_feishu_union(repos: RepoBundle, user_id: int, union_id: str) -> None:
    repos.secret_repo.set(
        f"enterprise.board_sender.{user_id}",
        encrypt_json(
            repos.secret_repo,
            "enterprise_identity_fernet",
            {"union_id": union_id, "tenant_key": "t1"},
        ),
    )


def _fake_env_preparer(
    config_dir: Path, app_id: str, app_secret: str, default_as: str
) -> tuple[str, dict[str, str]]:
    del app_secret
    return (
        "/fake/lark-cli",
        {
            "LARKSUITE_CLI_CONFIG_DIR": str(config_dir),
            "FAKE_APP_ID": app_id,
            "FAKE_DEFAULT_AS": default_as,
        },
    )


def _gateway() -> MagicMock:
    gw = MagicMock()
    channel = MagicMock()
    channel.channel_type = "feishu"
    channel._running = True
    gw._channel_manager.get_channel.return_value = channel
    gw.channel_manager = gw._channel_manager
    gw._held_channels = {}
    gw._instance_id = "node-a"
    gw.push_text_from_session = AsyncMock()
    return gw


def _hold_channel(repos: RepoBundle, gw: MagicMock, channel_id: str) -> None:
    claimed = repos.channel_repo.claim_runtime_lease(channel_id, owner="node-a", lease_seconds=120)
    if claimed is None:
        claimed = repos.channel_repo.get(channel_id)
    assert claimed is not None
    held = dict(getattr(gw, "_held_channels", {}) or {})
    held[channel_id] = SimpleNamespace(
        token=str(claimed.runtime_lease_token or ""),
        generation=claimed.runtime_generation,
    )
    gw._held_channels = held


def _build_full_mock_cli(
    *,
    my_open_id: str = "ou_alice",
    recorded_calls: list[tuple[list[str], str]] | None = None,
) -> Any:
    def _runner(argv: list[str], env: Mapping[str, str], timeout_s: float) -> str:
        del timeout_s
        if recorded_calls is not None:
            recorded_calls.append((list(argv), str(env.get("LARKSUITE_CLI_CONFIG_DIR", ""))))
        cmd = argv[1:3]
        if cmd == ["auth", "status"]:
            return json.dumps(
                {
                    "identity": "user",
                    "identities": {
                        "user": {
                            "available": True,
                            "tokenStatus": "valid",
                            "openId": my_open_id,
                        }
                    },
                }
            )
        if cmd == ["calendar", "+agenda"]:
            return json.dumps(
                {
                    "data": {
                        "items": [
                            {
                                "summary": "生产运营周会",
                                "status": "confirmed",
                                "start_time": "2026-12-28T10:00:00+08:00",
                                "end_time": "2026-12-28T11:00:00+08:00",
                                "vchat": {"vc_type": "vc"},
                            },
                            {
                                "summary": "已取消评审",
                                "status": "cancelled",
                                "start_time": "2026-12-28T14:00:00+08:00",
                                "end_time": "2026-12-28T15:00:00+08:00",
                            },
                            {
                                "summary": "已拒绝同步",
                                "status": "confirmed",
                                "rsvp_status": "declined",
                                "start_time": "2026-12-28T15:00:00+08:00",
                                "end_time": "2026-12-28T16:00:00+08:00",
                            },
                            {
                                "summary": "明早配件盘点",
                                "status": "confirmed",
                                "start_time": "2026-12-29T09:30:00+08:00",
                                "end_time": "2026-12-29T10:30:00+08:00",
                                "location": {"name": "A栋302"},
                            },
                            {
                                "summary": "明下午无关会议",
                                "status": "confirmed",
                                "start_time": "2026-12-29T15:00:00+08:00",
                                "end_time": "2026-12-29T16:00:00+08:00",
                            },
                        ]
                    }
                }
            )
        if cmd == ["vc", "+search"]:
            assert "--participant-ids" in argv
            return json.dumps(
                {
                    "data": {
                        "meeting_list": [
                            {
                                "meeting_id": "m_attended_1",
                                "meeting_no": "111222333",
                                "topic": "售后质量复盘会",
                                "start_time": "2026-12-27T15:00:00+08:00",
                                "participants": [{"open_id": my_open_id}, {"open_id": "ou_bob"}],
                            },
                            {
                                "meeting_id": "m_note_only",
                                "topic": "供应链排期同步",
                                "start_time": "2026-12-27T11:00:00+08:00",
                                "participants": [my_open_id],
                                "note_id": "note_42",
                            },
                            {
                                "meeting_id": "m_unrecorded",
                                "topic": "临时快速对齐",
                                "start_time": "2026-12-27T09:00:00+08:00",
                                "participants": [my_open_id],
                            },
                            {
                                "meeting_id": "m_not_attended",
                                "topic": "他人机密复盘（未参会）",
                                "start_time": "2026-12-27T16:00:00+08:00",
                                "participants": [{"open_id": "ou_other"}],
                            },
                        ]
                    }
                }
            )
        if cmd == ["minutes", "+search"]:
            return json.dumps(
                {
                    "data": {
                        "minutes": [
                            {
                                "minute_token": "obc_verified_1",
                                "meeting_id": "m_attended_1",
                                "title": "售后质量复盘会",
                            },
                            {
                                "minute_token": "obc_unverified_99",
                                "meeting_id": "m_never_joined_99",
                                "title": "未参会部门例会",
                            },
                        ]
                    }
                }
            )
        if cmd == ["minutes", "+detail"]:
            # Unverified minute token must never be fetched.
            assert "obc_unverified_99" not in " ".join(argv)
            return json.dumps(
                {
                    "data": {
                        "minutes": [
                            {
                                "minute_token": "obc_verified_1",
                                "title": "售后质量复盘会",
                                "artifacts": {
                                    "summary": "对齐 12 月质退率改善方案，联系 13812345678。",
                                    "todos": [
                                        {
                                            "content": "输出售后质退根因分析报告",
                                            "assignee_id": my_open_id,
                                        },
                                        {
                                            "content": "确认华东仓退货口径",
                                            "assignee_id": "ou_bob",
                                        },
                                    ],
                                },
                            }
                        ]
                    }
                }
            )
        if cmd == ["note", "+detail"]:
            return json.dumps({"data": {"note_id": "note_42", "doc_token": "doxcn_note_42"}})
        if cmd == ["docs", "+fetch"]:
            return json.dumps(
                {
                    "data": {
                        "markdown": "# 供应链排期同步\n确认下周备料节奏。\n- [ ] 待办：复核华南仓安全库存\n"
                    }
                }
            )
        if cmd == ["im", "+flag-list"]:
            return json.dumps(
                {
                    "data": {
                        "flag_items": [
                            {
                                "item_id": "om_flag_1",
                                "update_time": "2026-12-28T08:00:00+08:00",
                                "message": {
                                    "message_id": "om_flag_1",
                                    "sender_name": "王总",
                                    "content": json.dumps(
                                        {
                                            "text": "请确认大客户报价，电话 13987654321，token=sk-secret1234567890abcd https://example.com/a/b?secret=999"
                                        }
                                    ),
                                },
                            }
                        ]
                    }
                }
            )
        if argv[1:4] == ["api", "POST", "/open-apis/search/v2/message"]:
            assert argv[argv.index("--as") + 1] == "user"
            params = json.loads(argv[argv.index("--params") + 1])
            filters = json.loads(argv[argv.index("--data") + 1])
            assert params["user_id_type"] == "open_id"
            if "at_chatter_ids" in filters:
                assert filters["at_chatter_ids"] == [my_open_id]
                assert params["page_size"] == 15
                ids = ["om_at_1", "om_at_2", "om_flag_1"]
            elif filters["query"] == "紧急":
                assert params["page_size"] == 10
                ids = ["om_urgent", "om_at_1"]
            else:
                assert filters["query"]
                assert params["page_size"] == 10
                ids = [f"om_kw_{i}" for i in range(1, 6)]
            return json.dumps({"ok": True, "data": {"code": 0, "data": {"items": ids}}})
        if argv[1:4] == ["api", "GET", "/open-apis/im/v1/messages/mget"]:
            assert argv[argv.index("--as") + 1] == "user"
            params = json.loads(argv[argv.index("--params") + 1])
            ids = params["message_ids"]
            assert len(set(ids)) == len(ids)
            assert "om_flag_1" not in ids
            text_by_id = {
                "om_at_1": '<at user_id="ou_alice">@饶朝洋</at> 紧急确认今天出货量，邮箱 test@corp.com',
                "om_at_2": "请审批配件采购单，身份证 310101199001011234",
                "om_urgent": "紧急确认备料",
            }
            time_by_id = {"om_at_1": "07:50", "om_at_2": "07:40", "om_urgent": "07:30"}
            items = []
            for message_id in [*ids, "om_unrequested"]:
                text = text_by_id.get(message_id, "待确认事项 " + ("很长很长的正文内容" * 10))
                when = time_by_id.get(message_id, "07:05")
                items.append(
                    {
                        "message_id": message_id,
                        "sender": {"name": "同事"},
                        "create_time": f"2026-12-28T{when}:00+08:00",
                        "body": {"content": json.dumps({"text": text})},
                    }
                )
            return json.dumps({"ok": True, "data": {"items": items}})
        if cmd == ["task", "+get-my-tasks"]:
            return json.dumps(
                {
                    "data": {
                        "items": [
                            {
                                "guid": "t_overdue",
                                "summary": "输出售后质退根因分析报告",  # duplicates meeting todo!
                                "due": {
                                    "timestamp": str(
                                        int(datetime(2026, 12, 27, 18, 0, tzinfo=UTC).timestamp())
                                    )
                                },
                            },
                            {
                                "guid": "t_today",
                                "summary": "提交本周产线人效复盘",
                                "due": {
                                    "timestamp": str(
                                        int(datetime(2026, 12, 28, 10, 0, tzinfo=UTC).timestamp())
                                    )
                                },
                            },
                            {
                                "guid": "t_nodue_dup",
                                "summary": "确认华东仓退货口径",  # no due date + duplicates meeting todo!
                            },
                            {
                                "guid": "t_done",
                                "summary": "已完成历史任务不应出现",
                                "completed_at": "1798300000000",
                            },
                        ]
                    }
                }
            )
        raise AssertionError(f"unexpected CLI call: {argv}")

    return _runner


def test_sanitize_personal_text_redacts_pii_tokens_and_truncates() -> None:
    raw = (
        "<at user_id='ou_1'>@张三</at> 联系 13812345678 / a.b@company.cn "
        "Bearer eyJhbGciOiJIUzI1NiJ9.abcdef api_key=topsecret "
        "https://feishu.cn/docx/abcdef123456?token=secret&x=1"
    )
    cleaned = sanitize_personal_text(raw, max_len=200)
    assert "138****5678" in cleaned
    assert "13812345678" not in cleaned
    assert "a***@company.cn" in cleaned
    assert "eyJhbGciOiJIUzI1NiJ9" not in cleaned
    assert "topsecret" not in cleaned
    assert "token=secret" not in cleaned
    assert "<at" not in cleaned

    clipped = sanitize_personal_text("一" * 100, max_len=20)
    assert len(clipped) == 20 and clipped.endswith("…")


def test_verify_attended_meetings_strictly_excludes_unverified() -> None:
    records = [
        {"meeting_id": "m1", "participants": [{"open_id": "ou_me"}]},
        {"meeting_id": "m2", "participants": [{"open_id": "ou_other"}]},
        {"meeting_id": "m3", "attended": False, "participants": ["ou_me"]},
        {"meeting_id": "", "participants": ["ou_me"]},
        # Fail-close: missing or empty participants without vc+search schema / server filter excluded.
        {"meeting_id": "m_missing_participants", "host_id": "ou_me"},
        {"meeting_id": "m_empty_participants", "participants": []},
        {"meeting_id": "m_union_match", "participants": [{"union_id": "on_me"}]},
        # Real lark-cli 1.0.97 vc +search shape (multiline string display_info, no participants).
        {
            "id": "m_vc_real",
            "display_info": (
                "生产运营<h>例会</h>\n"
                "12月27日 14:00 - 15:00\n"
                "组织者: 张三 2026年12月27日\n"
                "ID: 987 654 321"
            ),
            "meta_data": {"app_link": "https://applink.feishu.cn/client/vc/meeting/987654321"},
        },
        # Even with real display_info/meta_data, explicit non-matching participants must fail-close.
        {
            "id": "m_vc_other_participants",
            "display_info": "他人会议\n12月27日 16:00\n组织者: 李四 2026年12月27日",
            "meta_data": {},
            "participants": [{"open_id": "ou_other"}],
        },
    ]
    # Without server_filtered_participant_id: real vc+search item without participants is fail-close excluded.
    kept_unfiltered = verify_attended_meetings(
        records, my_open_id="ou_me", my_identity_ids={"on_me"}
    )
    assert [m.get("meeting_id") or m.get("id") for m in kept_unfiltered] == ["m1", "m_union_match"]

    # With server_filtered_participant_id == my_open_id: real vc+search item passes, but
    # missing-schema and non-matching/empty participants remain strictly excluded.
    kept_filtered = verify_attended_meetings(
        records,
        my_open_id="ou_me",
        my_identity_ids={"on_me"},
        server_filtered_participant_id="ou_me",
    )
    assert [m.get("meeting_id") or m.get("id") for m in kept_filtered] == [
        "m1",
        "m_union_match",
        "m_vc_real",
    ]
    assert (
        verify_attended_meetings(records, my_open_id="", server_filtered_participant_id="ou_me")
        == []
    )


@pytest.mark.asyncio
async def test_collector_full_four_sources_dedup_sanitization_and_strict_attendance(
    repos: RepoBundle,
) -> None:
    user_id = repos.user_repo.create(username="alice", password_hash="h", role="user")
    _create_feishu_connector(repos, user_id=user_id)
    calls: list[tuple[list[str], str]] = []
    collector = PersonalFeishuCollector(
        repos=repos,
        cli_runner=_build_full_mock_cli(recorded_calls=calls),
        env_preparer=_fake_env_preparer,
    )

    digest = await collector.collect(
        user_id=user_id,
        sources=PERSONAL_FEISHU_SOURCES,
        now_utc=_NOW_UTC,
        timezone_name="Asia/Shanghai",
    )
    assert digest.auth_ok is True
    assert all(st.ok for st in digest.source_statuses)

    # Calendar: cancelled/declined/tomorrow-afternoon excluded; today + tomorrow AM kept.
    cal_titles = [ev.title for ev in digest.calendar_events]
    assert cal_titles == ["生产运营周会", "明早配件盘点"]
    assert digest.calendar_events[0].is_tomorrow is False
    assert digest.calendar_events[1].is_tomorrow is True

    # Meetings: m_not_attended strictly excluded; unverified minute obc_unverified_99 excluded.
    meeting_ids = [mt.meeting_id for mt in digest.meetings]
    assert meeting_ids == ["m_attended_1", "m_note_only", "m_unrecorded"]
    by_id = {mt.meeting_id: mt for mt in digest.meetings}
    assert "138****5678" in by_id["m_attended_1"].summary
    assert by_id["m_note_only"].minutes_status == "note_fallback"
    assert "复核华南仓安全库存" in by_id["m_note_only"].action_items
    assert by_id["m_unrecorded"].minutes_status == "unavailable"

    # Dedup: "输出售后质退根因分析报告" kept in overdue task (has due date) and removed from meeting todos;
    # "确认华东仓退货口径" (no due date on task) kept in meeting todos and removed from tasks.
    assert "输出售后质退根因分析报告" not in by_id["m_attended_1"].action_items
    assert "确认华东仓退货口径" in by_id["m_attended_1"].action_items
    task_titles = [t.title for t in digest.tasks]
    assert task_titles == ["输出售后质退根因分析报告", "提交本周产线人效复盘"]
    assert digest.tasks[0].urgency == "overdue"
    assert digest.tasks[1].urgency == "due_today"
    assert digest.deduplicated_count == 2

    # Messages: strictly Top 5, deduplicated, sanitized, and truncated.
    assert len(digest.messages) == 5
    assert len({m.message_id for m in digest.messages}) == 5
    joined_msgs = "\n".join(m.compact_line() for m in digest.messages)
    assert "139****4321" in joined_msgs
    assert "13987654321" not in joined_msgs
    assert "sk-secret1234567890abcd" not in joined_msgs
    assert "secret=999" not in joined_msgs
    assert "t***@corp.com" in joined_msgs
    assert "310101199001011234" not in joined_msgs
    assert digest.messages[0].tag == "标旗"
    assert {m.tag for m in digest.messages} == {"标旗", "@我", "紧急", "待确认"}
    assert all(m.message_id != "om_unrequested" and len(m.snippet) <= 64 for m in digest.messages)
    assert not any("+messages-search" in argv for argv, _ in calls)
    searches = [
        json.loads(argv[argv.index("--data") + 1])
        for argv, _ in calls
        if argv[1:4] == ["api", "POST", "/open-apis/search/v2/message"]
    ]
    assert [payload["query"] for payload in searches] == ["", "待确认", "紧急"]
    assert all(payload["end_time"] == str(int(_NOW_UTC.timestamp())) for payload in searches)
    assert all(
        payload["start_time"] == str(int(_NOW_UTC.timestamp()) - 86400) for payload in searches
    )
    assert (
        sum(argv[1:4] == ["api", "GET", "/open-apis/im/v1/messages/mget"] for argv, _ in calls) == 1
    )

    metrics, md, notes = personal_feishu_to_brief_metrics(digest)
    assert len(metrics) == 4
    assert "## 个人飞书全场景" in md
    assert "未开启录制或妙记未生成" in md
    assert any(n.startswith("个人源：") and "截至" in n for n in notes)
    assert all("Asia/Shanghai" not in n for n in notes)
    assert all("calendar" not in n and "meetings" not in n for n in notes)
    assert all("Asia/Shanghai" not in n for n in notes)
    assert all("calendar" not in n and "meetings" not in n for n in notes)


@pytest.mark.asyncio
async def test_messages_without_open_id_only_search_keywords(repos: RepoBundle) -> None:
    user_id = repos.user_repo.create(username="alice", password_hash="h", role="user")
    _create_feishu_connector(repos, user_id=user_id)
    queries: list[str] = []

    def _runner(argv: list[str], env: Mapping[str, str], timeout_s: float) -> str:
        del env, timeout_s
        if argv[1:3] == ["auth", "status"]:
            return json.dumps({"identities": {"user": {"available": True}}})
        if argv[1:3] == ["im", "+flag-list"]:
            return json.dumps({"data": {"flag_items": []}})
        assert argv[1:4] == ["api", "POST", "/open-apis/search/v2/message"]
        filters = json.loads(argv[argv.index("--data") + 1])
        assert "at_chatter_ids" not in filters
        queries.append(filters["query"])
        return json.dumps({"ok": True, "data": {"items": []}})

    collector = PersonalFeishuCollector(
        repos=repos, cli_runner=_runner, env_preparer=_fake_env_preparer
    )
    digest = await collector.collect(user_id=user_id, sources=["messages"], now_utc=_NOW_UTC)
    assert queries == ["待确认", "紧急"]
    [status] = digest.source_statuses
    assert status.ok and "部分降级：@我" in (status.note or "")
    assert not digest.messages


@pytest.mark.asyncio
async def test_calendar_falls_back_to_primary_instance_view_on_scope_error(
    repos: RepoBundle,
) -> None:
    user_id = repos.user_repo.create(username="alice", password_hash="h", role="user")
    _create_feishu_connector(repos, user_id=user_id)

    def _runner(argv: list[str], env: Mapping[str, str], timeout_s: float) -> str:
        del env, timeout_s
        cmd = argv[1:3]
        if cmd == ["auth", "status"]:
            return json.dumps({"identities": {"user": {"available": True, "openId": "ou_a"}}})
        if cmd == ["calendar", "+agenda"]:
            raise ValueError("missing required scope calendar:calendar.calendar:readonly")
        if argv[1:4] == ["calendar", "calendars", "primary"]:
            return json.dumps(
                {"data": {"calendars": [{"calendar": {"calendar_id": "cal_primary_1"}}]}}
            )
        if argv[1:4] == ["calendar", "events", "instance_view"]:
            assert "cal_primary_1" in argv
            return json.dumps(
                {
                    "data": {
                        "items": [
                            {
                                "summary": "主日历回退日程",
                                "start_time": {
                                    "timestamp": str(
                                        int(datetime(2026, 12, 28, 2, 0, tzinfo=UTC).timestamp())
                                    )
                                },
                                "end_time": {
                                    "timestamp": str(
                                        int(datetime(2026, 12, 28, 3, 0, tzinfo=UTC).timestamp())
                                    )
                                },
                            }
                        ]
                    }
                }
            )
        raise AssertionError(argv)

    collector = PersonalFeishuCollector(
        repos=repos, cli_runner=_runner, env_preparer=_fake_env_preparer
    )
    digest = await collector.collect(user_id=user_id, sources=["calendar"], now_utc=_NOW_UTC)
    assert digest.auth_ok is True
    assert [e.title for e in digest.calendar_events] == ["主日历回退日程"]


@pytest.mark.asyncio
async def test_meetings_skip_safely_when_open_id_missing(repos: RepoBundle) -> None:
    user_id = repos.user_repo.create(username="alice", password_hash="h", role="user")
    _create_feishu_connector(repos, user_id=user_id)
    called_vc = False

    def _runner(argv: list[str], env: Mapping[str, str], timeout_s: float) -> str:
        nonlocal called_vc
        del env, timeout_s
        if argv[1:3] == ["auth", "status"]:
            return json.dumps({"identities": {"user": {"available": True, "tokenStatus": "valid"}}})
        if argv[1:2] == ["vc"]:
            called_vc = True
        raise AssertionError(argv)

    collector = PersonalFeishuCollector(
        repos=repos, cli_runner=_runner, env_preparer=_fake_env_preparer
    )
    digest = await collector.collect(user_id=user_id, sources=["meetings"], now_utc=_NOW_UTC)
    assert called_vc is False
    assert digest.meetings == ()
    assert digest.source_statuses[0].ok is True
    assert "open_id" in (digest.source_statuses[0].note or "")


@pytest.mark.asyncio
async def test_graceful_degradation_on_expired_auth_and_single_source_timeout(
    repos: RepoBundle,
) -> None:
    user_id = repos.user_repo.create(username="alice", password_hash="h", role="user")
    _create_feishu_connector(repos, user_id=user_id)

    # 1. Expired user token -> graceful degraded auth notice, no crash.
    def _expired_runner(argv: list[str], env: Mapping[str, str], timeout_s: float) -> str:
        del env, timeout_s
        if argv[1:3] == ["auth", "status"]:
            return json.dumps(
                {"identities": {"user": {"available": True, "tokenStatus": "expired"}}}
            )
        raise AssertionError("must not query sources when token is expired")

    expired_collector = PersonalFeishuCollector(
        repos=repos, cli_runner=_expired_runner, env_preparer=_fake_env_preparer
    )
    expired = await expired_collector.collect(user_id=user_id, now_utc=_NOW_UTC)
    assert expired.auth_ok is False
    assert expired.auth_message == AUTH_DEGRADED_MESSAGE

    # 2. Single-source timeout on messages -> other 3 sources still succeed.
    base_runner = _build_full_mock_cli()

    async def _slow_messages_runner(
        argv: list[str], env: Mapping[str, str], timeout_s: float
    ) -> str:
        if argv[1:2] == ["im"]:
            await asyncio.sleep(0.3)
        return base_runner(argv, env, timeout_s)

    timeout_collector = PersonalFeishuCollector(
        repos=repos,
        source_timeout_seconds=0.06,
        cli_runner=_slow_messages_runner,
        env_preparer=_fake_env_preparer,
    )
    partial = await timeout_collector.collect(user_id=user_id, now_utc=_NOW_UTC)
    assert partial.auth_ok is True
    status_map = {st.source: st for st in partial.source_statuses}
    assert status_map["calendar"].ok is True and len(partial.calendar_events) == 2
    assert status_map["meetings"].ok is True and len(partial.meetings) == 3
    assert status_map["tasks"].ok is True and len(partial.tasks) == 2
    assert status_map["messages"].ok is False and "超时" in (status_map["messages"].error or "")


@pytest.mark.asyncio
async def test_strict_user_id_isolation_for_connector_and_chat_tool(repos: RepoBundle) -> None:
    alice = repos.user_repo.create(username="alice", password_hash="h1", role="user")
    bob = repos.user_repo.create(username="bob", password_hash="h2", role="user")
    alice_conn = _create_feishu_connector(
        repos, user_id=alice, instance_id="conn_alice", cli_config_key="cfg_alice"
    )
    # Even a shared feishu-cli owned by Alice must NEVER be used for Bob (or as personal source).
    _create_feishu_connector(
        repos,
        user_id=alice,
        instance_id="conn_shared",
        cli_config_key="cfg_shared",
        shared=True,
    )

    called_configs: list[str] = []

    def _runner(argv: list[str], env: Mapping[str, str], timeout_s: float) -> str:
        called_configs.append(str(env.get("LARKSUITE_CLI_CONFIG_DIR", "")))
        return _build_full_mock_cli()(argv, env, timeout_s)

    collector = PersonalFeishuCollector(
        repos=repos, cli_runner=_runner, env_preparer=_fake_env_preparer
    )
    assert user_has_personal_feishu_capability(repos, alice) is True
    assert user_has_personal_feishu_capability(repos, bob) is False

    # Bob tries to collect directly or even passes Alice's connector instance id.
    bob_digest = await collector.collect(
        user_id=bob,
        sources=["calendar", "messages"],
        now_utc=_NOW_UTC,
        connector_instance_id=alice_conn,
    )
    assert bob_digest.auth_ok is False
    assert bob_digest.auth_message == AUTH_DEGRADED_MESSAGE
    assert called_configs == []

    # Chat tool bound to Alice rejects Bob's actor context and allows Alice's actor context.
    tool = build_personal_feishu_tools(repos=repos, user_id=alice, collector=collector)[0]
    with authenticated_vault_actor(bob):
        denied = await tool.ainvoke({"sources": ["calendar"]})
    assert "无权读取其他用户" in denied
    assert called_configs == []

    with patch("octop.infra.briefs.personal_feishu.datetime", wraps=datetime) as clock:
        clock.now.return_value = _NOW_UTC
        with authenticated_vault_actor(alice):
            allowed = await tool.ainvoke({"sources": ["calendar"]})
    assert "生产运营周会" in allowed
    assert all("cfg_alice" in cfg for cfg in called_configs)


@pytest.mark.asyncio
async def test_hub_dry_run_and_push_integrate_personal_feishu_and_degrade_gracefully(
    repos: RepoBundle,
) -> None:
    user_id = repos.user_repo.create(username="alice", password_hash="h", role="user")
    repos.agent_repo.create(agent_id="hub_xiaotong", name="小通", user_id=user_id)
    repos.agent_repo.create(agent_id="exp_quality", name="售后质量专家", user_id=user_id)
    repos.channel_repo.create(
        channel_id="ch_hub",
        agent_id="hub_xiaotong",
        user_id=user_id,
        kind="feishu",
        name="feishu",
        config_json="{}",
    )
    _bind_feishu_union(repos, user_id, "on_alice")
    _create_feishu_connector(repos, user_id=user_id)
    repos.user_brief_repo.upsert_preference(
        user_id=user_id,
        agent_id="hub_xiaotong",
        preferences={
            "brief_hub_mode": True,
            "personal_feishu_sources": ["calendar", "meetings", "messages", "tasks"],
        },
        daily_brief_enabled=True,
        push_time="08:30",
        delivery_channel="feishu",
    )
    # Inferred preference update must preserve personal_feishu_sources.
    repos.user_brief_repo.update_inferred_preferences(
        user_id=user_id,
        agent_id="hub_xiaotong",
        inferred={"style": "结论优先"},
    )
    pref_after = repos.user_brief_repo.get_preference(user_id, "hub_xiaotong")
    assert hub_personal_feishu_sources(pref_after) == ["calendar", "meetings", "messages", "tasks"]

    repos.user_brief_repo.create_manual_subscription(
        user_id=user_id,
        agent_id="exp_quality",
        template_key="tpl_quality",
        template_title="质退率追踪",
        canonical_prompt="查质退率",
    )

    async def _gen(_uid: int, _aid: str, _prompt: str, _subs: Any, _pref: Any) -> str:
        return _STABLE_BIZ

    collector = PersonalFeishuCollector(
        repos=repos,
        cli_runner=_build_full_mock_cli(),
        env_preparer=_fake_env_preparer,
    )
    gw = _gateway()
    _hold_channel(repos, gw, "ch_hub")
    svc = DailyBriefService(
        repos=repos,
        gateway=gw,
        timezone="Asia/Shanghai",
        brief_generator=_gen,
        personal_feishu_collector=collector,
    )

    # 1. dry_run preview contains both business metrics and all 4 personal Feishu sections.
    dry = await svc.run_for_user_agent(
        user_id=user_id, agent_id="hub_xiaotong", dry_run=True, now_utc=_NOW_UTC
    )
    assert dry.status == "dry_run" and dry.delivered is False
    assert dry.preview is not None
    metrics = [metric for section in dry.preview.sections for metric in section.metrics]
    assert any(metric.source == "售后质量" and metric.title == "质退率" for metric in metrics)
    metric_titles = [metric.title for metric in metrics]
    assert "个人飞书 · 今日日程" in metric_titles
    assert "个人飞书 · 会议待办" in metric_titles
    assert "个人飞书 · 重要消息" in metric_titles
    assert "个人飞书 · 即将到期任务" in metric_titles
    assert "生产运营周会" in dry.brief_text
    assert "输出售后质退根因分析报告" in dry.brief_text

    # 2. Live push with unauthorized personal Feishu still delivers business brief + auth notice.
    unauth_svc = DailyBriefService(
        repos=repos,
        gateway=gw,
        timezone="Asia/Shanghai",
        brief_generator=_gen,
        personal_feishu_collector=PersonalFeishuCollector(
            repos=repos,
            cli_runner=lambda *_a, **_k: json.dumps({"identities": {"user": {"available": False}}}),
            env_preparer=_fake_env_preparer,
        ),
    )
    send = AsyncMock(return_value=_INTERACTIVE_OK)
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        pushed = await unauth_svc.run_for_user_agent(
            user_id=user_id, agent_id="hub_xiaotong", now_utc=_NOW_UTC
        )
    assert pushed.status == "pushed" and pushed.delivered is True
    dumped = json.dumps(send.await_args.args[2].card, ensure_ascii=False)
    assert "▸ 售后质量" in dumped and "**质退率**" in dumped
    assert AUTH_DEGRADED_MESSAGE in dumped


@pytest.mark.asyncio
async def test_managed_feishu_authorization_requires_a_verified_binding(
    repos: RepoBundle, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    uid = repos.user_repo.create(username="owner", role="user")
    instance_id = _create_feishu_connector(repos, user_id=uid)
    app_id = "cli_ab9bb766ef389bfa"
    onboarding = repos.proactive_onboarding_repo
    onboarding.create("local", str(uid), uid, "08:30")
    assert onboarding.reserve_binding(
        uid,
        app_id=app_id,
        hub_id="hub",
        channel_id="channel",
        connector_id=instance_id,
        tenant_key="",
        union_id="",
    )
    svc = ConnectorService(
        repo=repos.connector_repo,
        secret_repo=repos.secret_repo,
        settings_repo=repos.settings_repo,
        config=OctopConfig(),
        proactive_onboarding_repo=onboarding,
    )
    with (
        patch("octop.infra.connectors.service.start_user_device_login") as start,
        patch("octop.infra.connectors.service.complete_user_device_login") as complete,
    ):
        with pytest.raises(OctopError) as denied:
            await svc.start_feishu_user_auth_for_instance(instance_id, uid)
        assert denied.value.code is ErrorCode.FORBIDDEN
        with pytest.raises(OctopError) as denied:
            await svc.complete_feishu_user_auth_for_instance(instance_id, uid, device_code="unused")
        assert denied.value.code is ErrorCode.FORBIDDEN
        start.assert_not_called()
        complete.assert_not_called()


@pytest.mark.asyncio
async def test_feishu_cli_config_key_pinned_against_cross_user_and_traversal(
    repos: RepoBundle,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    alice = repos.user_repo.create(username="alice", password_hash="h1", role="user")
    bob = repos.user_repo.create(username="bob", password_hash="h2", role="user")
    svc = ConnectorService(
        repo=repos.connector_repo,
        secret_repo=repos.secret_repo,
        settings_repo=repos.settings_repo,
        config=OctopConfig(),
    )

    # 1. Creation accepts an unclaimed valid pre-save cli_config_key (Dashboard scan-then-save flow)
    # and rejects path traversal keys.
    with pytest.raises(ValueError, match="invalid cli_config_key"):
        validate_create_credentials(
            "feishu-cli",
            {"app_id": "cli_a", "app_secret": "sec_a", "cli_config_key": "../escape"},
        )
    alice_presave_key = "01JPRESAVEALICE00000000001"
    alice_creds = validate_create_credentials(
        "feishu-cli",
        {"app_id": "cli_a", "app_secret": "sec_a", "cli_config_key": alice_presave_key},
    )
    assert alice_creds["cli_config_key"] == alice_presave_key
    repos.connector_repo.create(
        instance_id="inst_alice",
        user_id=alice,
        kind="feishu-cli",
        display_name="Alice Feishu",
        mcp_server_name="feishu_alice",
    )
    svc.encrypt_and_store(instance_id="inst_alice", payload=alice_creds)
    alice_key = svc.decrypt("inst_alice")["cli_config_key"]
    assert alice_key == alice_presave_key

    # 2. User B trying to claim Alice's already-occupied cli_config_key on create gets 403 FORBIDDEN.
    with pytest.raises(OctopError) as taken_err:
        svc.assert_feishu_cli_key_available(alice_key)
    assert taken_err.value.code == ErrorCode.FORBIDDEN

    bob_hijack_creds = validate_create_credentials(
        "feishu-cli",
        {"app_id": "cli_b", "app_secret": "sec_b", "cli_config_key": alice_key},
    )
    repos.connector_repo.create(
        instance_id="inst_bob",
        user_id=bob,
        kind="feishu-cli",
        display_name="Bob Feishu",
        mcp_server_name="feishu_bob",
    )
    with pytest.raises(OctopError) as store_taken_err:
        svc.encrypt_and_store(instance_id="inst_bob", payload=bob_hijack_creds)
    assert store_taken_err.value.code == ErrorCode.FORBIDDEN

    # Bob without a pre-save key gets a fresh isolated ULID distinct from Alice.
    bob_creds = validate_create_credentials(
        "feishu-cli",
        {"app_id": "cli_b", "app_secret": "sec_b"},
    )
    assert bob_creds["cli_config_key"] != alice_key
    svc.encrypt_and_store(instance_id="inst_bob", payload=bob_creds)
    bob_key = svc.decrypt("inst_bob")["cli_config_key"]
    assert bob_key != alice_key

    # 3. Updating Bob's credentials cannot switch cli_config_key to Alice's key.
    svc.encrypt_and_store(
        instance_id="inst_bob",
        payload={**bob_creds, "cli_config_key": alice_key},
    )
    assert svc.decrypt("inst_bob")["cli_config_key"] == bob_key

    # 4. Completing user auth for Bob's instance refuses rebinding to Alice's cli_config_key.
    with pytest.raises(OctopError) as ei:
        await svc.complete_feishu_user_auth_for_instance(
            "inst_bob",
            bob,
            device_code="DEV123",
            cli_config_key=alice_key,
        )
    assert ei.value.code == ErrorCode.FORBIDDEN

    # 5. Defense-in-depth in PersonalFeishuCollector: even tampered DB rows with Alice's key
    # or path traversal keys are strictly refused without invoking CLI.
    called: list[list[str]] = []

    def _never_call(argv: list[str], env: Mapping[str, str], timeout_s: float) -> str:
        del env, timeout_s
        called.append(list(argv))
        raise AssertionError("CLI must not be invoked for colliding or traversal cli_config_key")

    collector = PersonalFeishuCollector(
        repos=repos,
        cli_runner=_never_call,
        env_preparer=_fake_env_preparer,
    )
    for bad_key in (alice_key, "../" + alice_key, "bad/path"):
        tampered = encrypt_credentials(
            repos.secret_repo,
            {
                "app_id": "cli_b",
                "app_secret": "sec_b",
                "instance_id": "inst_bob",
                "cli_config_key": bad_key,
                "default_as": "user",
            },
        )
        repos.connector_repo.upsert_credentials(instance_id="inst_bob", blob=tampered)
        digest = await collector.collect(user_id=bob, sources=["calendar"], now_utc=_NOW_UTC)
        assert digest.auth_ok is False
        assert digest.auth_message == AUTH_DEGRADED_MESSAGE
    assert called == []


def test_parse_vc_display_info_chinese_dates_cross_year_and_iso() -> None:
    # 1. Real lark-cli 1.0.97 multiline Chinese format with M月D日 HH:MM + YYYY年M月D日 + ID: DDD DDD DDD.
    parsed = _parse_vc_display_info(
        "生产运营<h>周会</h>\n12月27日 15:00 - 16:00\n组织者: 饶朝洋 2026年12月27日\nID: 555 666 777",
        reference_now=datetime(2026, 12, 28, 8, 30, tzinfo=UTC),
    )
    assert parsed["topic"] == "生产运营周会"
    assert parsed["start_time"] == "2026-12-27T15:00:00"
    assert parsed["meeting_no"] == "555666777"

    # 2. Cross-year boundary: on 2027-01-01, "12月31日 16:30" must resolve to 2026 (not 2027).
    cross_year = _parse_vc_display_info(
        "年底复盘会\n12月31日 16:30\nID: 123 456 789",
        reference_now=datetime(2027, 1, 1, 0, 30, tzinfo=UTC),
    )
    assert cross_year["topic"] == "年底复盘会"
    assert cross_year["start_time"] == "2026-12-31T16:30:00"
    assert cross_year["meeting_no"] == "123456789"

    # 3. Date-only YYYY年M月D日 & ISO compatibility.
    date_only = _parse_vc_display_info("季度复盘\n组织者: 王总 2026年12月26日")
    assert date_only["topic"] == "季度复盘"
    assert date_only["start_time"] == "2026-12-26"

    iso_item = _parse_vc_display_info("ISO 会议\n2026-12-27 09:15 - 10:00")
    assert iso_item["start_time"] == "2026-12-27T09:15:00"

    # 4. Dot-separated date format used by real lark-cli minutes +search (YYYY.MM.DD [HH:MM]).
    dot_dt = _parse_vc_display_info("2026.12.26 14:30\n妙记复盘会")
    assert dot_dt["topic"] == "妙记复盘会"
    assert dot_dt["start_time"] == "2026-12-26T14:30:00"
    dot_date_only = _parse_vc_display_info("年度总结\n2026.12.26")
    assert dot_date_only["topic"] == "年度总结"
    assert dot_date_only["start_time"] == "2026-12-26"


@pytest.mark.asyncio
async def test_meetings_fail_close_when_participants_missing_and_30s_budget(
    repos: RepoBundle,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    user_id = repos.user_repo.create(username="alice", password_hash="h", role="user")
    _create_feishu_connector(repos, user_id=user_id, cli_config_key="cfg_alice_p1")

    default_collector = PersonalFeishuCollector(repos=repos)
    assert default_collector._source_timeout_seconds == 15.0  # noqa: SLF001
    assert default_collector._meetings_timeout_seconds == 30.0  # noqa: SLF001

    fetched_minute_tokens: list[str] = []

    async def _runner(argv: list[str], env: Mapping[str, str], timeout_s: float) -> str:
        del env, timeout_s
        cmd = argv[1:3]
        if cmd == ["auth", "status"]:
            return json.dumps(
                {
                    "identities": {
                        "user": {"available": True, "tokenStatus": "valid", "openId": "ou_a"}
                    }
                }
            )
        if cmd == ["vc", "+search"]:
            assert "--participant-ids" in argv
            assert argv[argv.index("--participant-ids") + 1] == "ou_a"
            await asyncio.sleep(0.05)
            return json.dumps(
                {
                    "data": {
                        "items": [
                            {
                                "meeting_id": "m_no_schema_no_participants",
                                "topic": "缺少结构且无参会人列表的异常条目",
                                "minute_token": "obc_should_never_fetch",
                            },
                            {
                                "id": "m_vc_other_only",
                                "display_info": "含他人不含本人参会人\n2026-12-27 11:00 - 12:00",
                                "meta_data": {},
                                "participants": [{"open_id": "ou_other"}],
                                "minute_token": "obc_should_never_fetch_2",
                            },
                            {
                                "id": "m_vc_real_ok",
                                "display_info": (
                                    "真实<h>生产运营</h>周会\n"
                                    "12月27日 15:00 - 16:00\n"
                                    "组织者: 饶朝洋 2026年12月27日\n"
                                    "ID: 555 666 777"
                                ),
                                "meta_data": {
                                    "app_link": "https://applink.feishu.cn/client/vc/meeting/555666777"
                                },
                            },
                            {
                                "id": "m_vc_dict_compat",
                                "display_info": {
                                    "topic": "字典兼容会议",
                                    "start_time": "2026-12-27T17:00:00+08:00",
                                },
                                "meta_data": {"minute_token": "obc_dict_ok"},
                            },
                        ]
                    }
                }
            )
        if cmd == ["minutes", "+search"]:
            # Real lark-cli 1.0.97 minutes +search returns token / display_info / meta_data only
            # (no meeting_id or meeting_no).
            return json.dumps(
                {
                    "data": {
                        "items": [
                            {
                                "token": "obc_verified_ok",
                                "display_info": (
                                    "真实<h>生产运营</h>周会的妙记\n"
                                    "2026.12.27 15:05\n"
                                    "所有者: 饶朝洋"
                                ),
                                "meta_data": {
                                    "app_link": "https://feishu.cn/minutes/obc_verified_ok"
                                },
                            },
                            {
                                "token": "obc_wrong_day_same_title",
                                "display_info": (
                                    "真实生产运营周会\n2026.12.20 15:00\n所有者: 饶朝洋"
                                ),
                                "meta_data": {},
                            },
                            {
                                "token": "obc_unmatched_999",
                                "display_info": ("未参会部门例会\n2026.12.27 15:00\n所有者: 他人"),
                                "meta_data": {},
                            },
                        ]
                    }
                }
            )
        if cmd == ["minutes", "+detail"]:
            await asyncio.sleep(0.05)
            fetched_minute_tokens.append(" ".join(argv))
            return json.dumps(
                {
                    "data": {
                        "minutes": [
                            {
                                "minute_token": "obc_verified_ok",
                                "artifacts": {
                                    "summary": "多步会议拉取在宽松超时内完成",
                                    "todos": [],
                                },
                            },
                            {
                                "minute_token": "obc_dict_ok",
                                "artifacts": {
                                    "summary": "兼容 dict display_info",
                                    "todos": [],
                                },
                            },
                        ]
                    }
                }
            )
        if cmd == ["im", "+flag-list"]:
            await asyncio.sleep(0.2)
            return json.dumps({"data": {"flag_items": []}})
        raise AssertionError(argv)

    # Meetings total budget (0.25s) > 2*0.05s succeeds while messages (0.08s) times out cleanly.
    collector = PersonalFeishuCollector(
        repos=repos,
        source_timeout_seconds=0.08,
        meetings_timeout_seconds=0.25,
        cli_runner=_runner,
        env_preparer=_fake_env_preparer,
    )
    digest = await collector.collect(
        user_id=user_id, sources=["meetings", "messages"], now_utc=_NOW_UTC
    )
    assert [m.meeting_id for m in digest.meetings] == ["m_vc_real_ok", "m_vc_dict_compat"]
    assert digest.meetings[0].title == "真实生产运营周会"
    assert digest.meetings[0].time_label == "12-27 15:00"
    assert digest.meetings[0].summary == "多步会议拉取在宽松超时内完成"
    assert digest.meetings[1].title == "字典兼容会议"
    assert digest.meetings[1].time_label == "12-27 17:00"
    assert all("obc_should_never_fetch" not in call for call in fetched_minute_tokens)
    assert all("obc_unmatched_999" not in call for call in fetched_minute_tokens)
    assert all("obc_wrong_day_same_title" not in call for call in fetched_minute_tokens)
    status_map = {st.source: st for st in digest.source_statuses}
    assert status_map["meetings"].ok is True
    assert status_map["messages"].ok is False and "超时" in (status_map["messages"].error or "")
