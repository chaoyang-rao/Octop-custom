from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from octop_memory import Memory
from test_proactive_engine import MONDAY, NOW
from test_proactive_repo import HUB, Stored
from test_proactive_repo import stored as stored

from octop.infra.agents.memory.scopes import MemoryScopePolicy
from octop.infra.agents.memory.thread_cleanup import close_memory
from octop.infra.proactive.memory_guard import (
    CaptureOrigin,
    FactType,
    MemoryFact,
    ProactiveMemory,
    select_open_loop_refs,
    trim_hot_context,
)


@pytest.fixture
def memories(tmp_path: Path) -> Iterator[tuple[ProactiveMemory, Memory]]:
    memory = Memory(
        namespace="test-proactive", backend_config={"db_path": str(tmp_path / "memory.sqlite")}
    )
    try:
        yield ProactiveMemory(memory), memory
    finally:
        close_memory(memory)


def capture(
    guard: ProactiveMemory,
    kind: FactType,
    text: str,
    *,
    now: int = NOW,
    origin: CaptureOrigin = "confirmed_summary",
    domain: str = "维修",
) -> MemoryFact | None:
    return guard.capture(
        fact_type=kind,
        text=text,
        origin=origin,
        domain=domain,
        source_session_id="private-session-id",
        now=now,
    )


def test_g7_normalizes_dates_and_expired_snapshot_never_recalled(
    memories: tuple[ProactiveMemory, Memory],
) -> None:
    guard, _ = memories
    late_night = int((MONDAY + timedelta(hours=10, minutes=55)).timestamp())
    snapshot = capture(
        guard,
        "business_snapshot",
        "今天结案量 112 单，昨天 96 单；本周统计口径已确认。",
        origin="verified_business_summary",
        now=late_night,
    )
    assert snapshot is not None
    assert snapshot.last_verified_at == snapshot.written_at == late_night
    assert snapshot.source_session_id == "private-session-id"
    assert (
        snapshot.text
        == "2026-12-28结案量 112 单，2026-12-27 96 单；2026-12-28 至 2027-01-03统计口径已确认。"
    )
    assert len(guard.recall(domain="维修", now=late_night + 60)) == 1
    future = late_night + 600
    assert guard.recall(domain="维修", now=future) == []
    (stale,) = guard.list_stale_or_unverified_memories(now=future)
    assert stale.requires_mcp_refresh and not guard.confirm(snapshot.memory_id, now=future)


def test_relative_dates_normalize_in_the_hub_timezone_across_year_boundary(
    memories: tuple[ProactiveMemory, Memory],
) -> None:
    guard, _ = memories
    # The hub reaches Jan 1 before UTC. The week starts on Monday.
    local_start = (MONDAY + timedelta(days=4)).replace(hour=0, minute=5)
    fact = capture(
        guard,
        "preference",
        "今天、昨天、前天、明天、后天；本周、上周、下周；Today, yesterday, TOMORROW, this week, todayish",
        now=int(local_start.timestamp()),
    )
    assert fact is not None
    assert fact.text == (
        "2027-01-01、2026-12-31、2026-12-30、2027-01-02、2027-01-03；"
        "2026-12-28 至 2027-01-03、2026-12-21 至 2026-12-27、2027-01-04 至 2027-01-10；"
        "2027-01-01, 2026-12-31, 2027-01-02, 2026-12-28 至 2027-01-03, todayish"
    )


def test_stale_in_progress_never_enters_today_and_closed_is_background(
    memories: tuple[ProactiveMemory, Memory],
) -> None:
    guard, _ = memories
    item = capture(guard, "in_progress", "维修流程待复核", now=NOW - 14 * 86400)
    closed = capture(guard, "closed", "采购交接完成")
    assert item is not None and closed is not None
    assert guard.recall(domain="维修", now=NOW) == []
    assert closed.state == "background"
    assert guard.recall(domain="维修", now=NOW, include_background=True) == [closed]
    (check,) = guard.list_stale_or_unverified_memories(now=NOW)
    assert check.memory_id == item.memory_id and check.state == "needs_verification"
    assert guard.confirm(item.memory_id, now=NOW)
    assert [m.memory_id for m in guard.recall(domain="维修", now=NOW)] == [item.memory_id]


@pytest.mark.parametrize(
    "origin,text",
    [
        ("feishu_private_raw", "小李刚才在私聊给我的句子"),
        ("approval_opinion", "同意，建议负责人再审一次"),
        ("meeting_transcript", "会议逐字稿完整内容"),
        ("mcp_raw", "原始数据 153 153 462"),
        ("confirmed_summary", "邮箱 alice@example.org"),
        ("confirmed_summary", "手机号 13812345678"),
        ("confirmed_summary", "身份证号：990123456789012345"),
        ("confirmed_summary", "<at user_id='ou_private'>联系人</at>"),
        ("confirmed_summary", "Authorization: Bearer abcde-really-sensitive"),
    ],
)
def test_g9_private_original_and_pii_do_not_persist(
    memories: tuple[ProactiveMemory, Memory], origin: CaptureOrigin, text: str
) -> None:
    guard, memory = memories
    assert capture(guard, "preference", text, origin=origin) is None
    assert memory.list_raw() == []
    assert memory.get_tree() == []


def test_g8_recall_caps_and_immediate_correction_or_disable(
    memories: tuple[ProactiveMemory, Memory],
) -> None:
    guard, _ = memories
    for i in range(9):
        capture(guard, "preference", f"格式偏好 {i} " + "详" * 85, now=NOW - 5 * 86400)
    for i in range(4):
        capture(guard, "in_progress", f"维修项目 {i} " + "阅" * 100)
    recall = guard.recall(domain="维修", now=NOW)
    assert 0 < len(recall) <= 5
    assert sum(len(item.text.encode()) + 8 for item in recall) <= 1500
    assert recall[0].fact_type == "in_progress"
    first = recall[0]
    corrected = guard.correct(
        first.memory_id, text="更正后的当前要求", source_session_id="correction", now=NOW
    )
    assert corrected
    assert guard.filter_memory_refs(
        [first.memory_id, corrected.memory_id], domain="维修", now=NOW
    ) == [corrected.memory_id]
    assert first.memory_id not in {item.memory_id for item in guard.recall(domain="维修", now=NOW)}
    assert guard.disable(corrected.memory_id, now=NOW)
    assert guard.filter_memory_refs([corrected.memory_id], domain="维修", now=NOW) == []
    assert corrected.memory_id not in {
        item.memory_id for item in guard.recall(domain="维修", now=NOW)
    }
    assert guard.recall(domain="另一个领域", now=NOW) == []


def test_references_revalidate_all_active_domain_facts_beyond_recall_budget(
    memories: tuple[ProactiveMemory, Memory],
) -> None:
    guard, _ = memories
    eligible = []
    for index in range(6):
        fact = capture(guard, "preference", f"维修报告格式 {index}")
        assert fact is not None
        eligible.append(fact.memory_id)
    oversized = capture(guard, "in_progress", "请核验" + "详" * 510)
    foreign = capture(guard, "preference", "仓库巡检格式", domain="仓储")
    global_pref = capture(guard, "preference", "默认使用中文", domain="*")
    stale = capture(guard, "in_progress", "旧事项待核验", now=NOW - 8 * 86400)
    closed = capture(guard, "closed", "旧事项已结案")
    assert oversized and foreign and global_pref and stale and closed
    recalled = guard.recall(domain="维修", now=NOW)
    assert len(recalled) == 5 and oversized not in recalled

    requested = [
        oversized.memory_id,
        *eligible,
        foreign.memory_id,
        stale.memory_id,
        closed.memory_id,
        eligible[0],
        global_pref.memory_id,
    ]
    assert guard.filter_memory_refs(requested, domain=" 维修 ", now=NOW) == [
        oversized.memory_id,
        *eligible,
        global_pref.memory_id,
    ]
    assert guard.disable(oversized.memory_id, now=NOW)
    assert guard.filter_memory_refs(requested, domain="维修", now=NOW) == [
        *eligible,
        global_pref.memory_id,
    ]


def test_layer_budgets_keep_complete_turns_and_current_domain_refs() -> None:
    assert trim_hot_context(["ab", "cd"], 10) == ["cd"]
    assert trim_hot_context(["x" * 24001], 100_000) == []
    rows = [
        {"loop_id": str(i), "domain": "维修", "biz_date": "2026-12-28", "status": "open"}
        for i in range(5)
    ]
    rows.insert(0, {**rows[0], "loop_id": "closed", "status": "closed"})
    rows.insert(0, {**rows[0], "loop_id": "another", "domain": "仓储"})
    assert select_open_loop_refs(rows, "维修", biz_date="2026-12-28") == ["0", "1", "2"]
    assert select_open_loop_refs(rows, "维修", biz_date="2026-12-29") == []


def test_authorized_hub_store_durable_and_separate(
    stored: Stored, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from octop.config import OctopConfig

    _, repos, uid = stored
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    policy = MemoryScopePolicy(repos, None, OctopConfig())
    with pytest.raises(PermissionError), policy.open_proactive_memory(uid, HUB):
        pytest.fail("non-hub memory opened")
    repos.user_brief_repo.upsert_preference(
        user_id=uid, agent_id=HUB, preferences={"brief_hub_mode": True}
    )
    with policy.open_proactive_memory(uid, HUB) as guard:
        fact = capture(guard, "preference", "采用项目周报格式")
        assert fact
    with pytest.raises(PermissionError), policy.open_proactive_memory(uid + 1, HUB):
        pytest.fail("other user's hub memory opened")
    with policy.open_proactive_memory(uid, HUB) as guard:
        assert guard.recall(domain="维修", now=NOW) == [fact]
