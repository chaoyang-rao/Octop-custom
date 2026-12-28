"""P3-B integration through the real scoped stores and Feishu callback adapter."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from octop.infra.briefs.personal_feishu import (
    CalendarEventItem,
    MeetingDigestItem,
    PersonalFeishuDigest,
    SourceFetchStatus,
)
from octop.infra.db import migrate
from octop.infra.db.pool import SqlitePool
from octop.infra.db.services import RepoBundle
from octop.infra.proactive.contracts import SCENARIO_CATEGORIES
from octop.infra.proactive.engine import ScanInput
from octop.infra.proactive.loops_weekly import LoopsWeeklyInputs
from tests.integration.test_memory_api import _seed_memory
from tests.integration.test_proactive_p3a_e2e import (
    World,
    buttons,
    click,
    drained,
)
from tests.integration.test_proactive_p3a_e2e import (
    enable_api_docs as enable_api_docs,
)
from tests.integration.test_proactive_p3a_e2e import (
    world as world,
)
from tests.unit.proactive.test_radar_opportunities import (
    FRIDAY,
)
from tests.unit.proactive.test_radar_opportunities import (
    snapshot as snapshot,
)

_SUNDAY = int(datetime(2026, 12, 27, 6, tzinfo=UTC).timestamp())


def test_sqlite_037_preserves_rows_and_constraints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = SqlitePool(tmp_path / "p3b.sqlite")
    discover = migrate._discover
    with monkeypatch.context() as ctx:
        ctx.setattr(
            migrate, "_discover", lambda dialect: [row for row in discover(dialect) if row[0] < 38]
        )
        migrate.run_migrations(pool)
    assert migrate._current_version(pool) == 37
    repos = RepoBundle.from_pool(pool)
    uid = repos.user_repo.create(username="owner", password_hash="hash", role="admin")
    repos.agent_repo.create(agent_id="hub", user_id=uid, name="Hub")
    with pool.transaction() as conn:
        conn.execute(
            """INSERT INTO proactive_open_loops
               (loop_id,user_id,hub_agent_id,session_id,message_id,biz_date,topic_fingerprint,
                domain,intent_summary,draft_markdown,evidence_ref,last_user_at,due_at,next_check_at,
                created_at,updated_at)
               VALUES ('loop',?,'hub','session','message','2026-12-28','topic','domain','intent',
                'draft','ref',1,2,3,1,1)""",
            (uid,),
        )
        conn.execute(
            """INSERT INTO proactive_findings
               (finding_id,user_id,hub_agent_id,loop_id,scenario_code,category,priority,source_id,
                source_name,title,summary,evidence_meta,confidence,impact,valid_until,fingerprint,
                created_at,updated_at,revision)
               VALUES ('old',?,'hub','loop','C7','loop','P1','source','Source','title','summary',
                '{}',1,1,100,'old-fingerprint',1,1,5)""",
            (uid,),
        )
        conn.execute(
            """INSERT INTO proactive_action_tokens
               VALUES ('old-token',?,'hub','old','loop','proactive_expand','channel','message',
                'applied',100,5,0)""",
            (uid,),
        )
        conn.execute(
            """INSERT INTO proactive_deliveries VALUES
               ('old-delivery',?,'hub','morning','2026-12-28','morning','P1','{}','sent',10)""",
            (uid,),
        )
    for _ in range(2):
        migrate.run_migrations(pool)
    with pool.transaction() as conn:
        assert conn.execute("SELECT version FROM _schema_version").fetchone()[0] == 39
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        before = conn.execute(
            "SELECT revision,loop_id FROM proactive_findings WHERE finding_id='old'"
        ).fetchone()
        assert tuple(before) == (5, "loop")
        token = conn.execute(
            "SELECT status,message_id,memory_ids_json FROM proactive_action_tokens"
        ).fetchone()
        assert tuple(token) == ("applied", "message", "[]")
        assert conn.execute("SELECT status FROM proactive_deliveries").fetchone()[0] == "sent"
        for code, category in SCENARIO_CATEGORIES.items():
            conn.execute(
                "UPDATE proactive_findings SET scenario_code=?,category=?", (code, category)
            )
        for action in ("proactive_memory_keep", "proactive_memory_disable"):
            conn.execute("UPDATE proactive_action_tokens SET action=?", (action,))
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute("UPDATE proactive_findings SET scenario_code='R0'")
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute("UPDATE proactive_action_tokens SET action='unknown'")
    pool.close()


def test_pglite_postgresql_empty_and_v37_upgrade() -> None:
    executable = shutil.which("node")
    module = os.environ.get("PGLITE_MODULE")
    if not executable or not module:
        pytest.skip("set PGLITE_MODULE to an installed @electric-sql/pglite module")
    sql_dir = migrate._MIGRATIONS_DIR
    script = """
      import assert from 'node:assert/strict';
      import {readFileSync} from 'node:fs';
      const {PGlite} = await import(process.argv[1]);
      const before = readFileSync(process.argv[2], 'utf8');
      const after = readFileSync(process.argv[3], 'utf8');
      for (const populated of [false, true]) {
        const db = new PGlite();
        await db.exec(`CREATE TABLE users (id BIGINT PRIMARY KEY);
          CREATE TABLE agents (agent_id TEXT PRIMARY KEY, user_id BIGINT REFERENCES users(id));
          CREATE TABLE _schema_version (version INTEGER);
          INSERT INTO _schema_version VALUES (36);`);
        await db.exec(before);
        if (populated) await db.exec(`
          INSERT INTO users VALUES (1);
          INSERT INTO agents VALUES ('hub',1);
          INSERT INTO proactive_findings
            (finding_id,user_id,hub_agent_id,scenario_code,category,priority,source_id,source_name,
              title,summary,evidence_meta,confidence,impact,valid_until,fingerprint,created_at,updated_at)
            VALUES ('finding',1,'hub','E3','efficiency','P1','source','Source','title','summary',
             '{}',1,1,100,'fingerprint',1,1);
          INSERT INTO proactive_action_tokens
            (action_id,user_id,hub_agent_id,finding_id,action,channel_id,message_id,status,expires_at,
             finding_revision,rule_revision)
            VALUES ('token',1,'hub','finding','proactive_expand','channel','message','applied',100,0,0);
        `);
        for (let n = 0; n < 2; n++) await db.transaction(tx => tx.exec(after));
        assert.equal((await db.query('SELECT version FROM _schema_version')).rows[0].version, 38);
        if (populated) {
          assert.deepEqual((await db.query(
            'SELECT action, status, message_id, memory_ids_json FROM proactive_action_tokens'
          )).rows, [{action:'proactive_expand',status:'applied',message_id:'message',memory_ids_json:'[]'}]);
          for (const code of JSON.parse(process.argv[4])) {
            await db.query('UPDATE proactive_findings SET scenario_code=$1',[code]);
          }
          for (const a of ['proactive_memory_keep','proactive_memory_disable']) {
            await db.query('UPDATE proactive_action_tokens SET action=$1',[a]);
          }
          await assert.rejects(db.exec("UPDATE proactive_action_tokens SET action='unknown'"),/check constraint/);
          await assert.rejects(db.exec("UPDATE proactive_findings SET scenario_code='unknown'"),/check constraint/);
        } else {
          assert.deepEqual((await db.query('SELECT * FROM proactive_action_tokens')).rows, []);
        }
        await db.close();
      }
    """
    subprocess.run(
        [
            executable,
            "--input-type=module",
            "-e",
            script,
            module,
            str(sql_dir / "037_proactive.pg.sql"),
            str(sql_dir / "038_proactive_p3b.pg.sql"),
            json.dumps(list(SCENARIO_CATEGORIES)),
        ],
        capture_output=True,
        check=True,
        text=True,
        timeout=60,
    )


@pytest.mark.asyncio
async def test_all_p3b_scenarios_use_the_engine_and_delivery_ledger(world: World, snapshot) -> None:
    engine = world.advisor.engine
    uid, hub = world.alice.uid, world.alice.hub
    now = int(FRIDAY.timestamp())
    radar = replace(
        snapshot,
        weekly_records=tuple(
            replace(row, user_id=uid, hub_agent_id=hub) for row in snapshot.weekly_records
        ),
    )
    event = {"event_id": "review", "title": "经营例会", "start_at": now + 1800, "topic_key": "ops"}
    meeting = {
        "title": "经营例会",
        "topic_key": "ops",
        "verified_attendance": True,
        "conclusions": ["已安排设备验收"],
        "published_at": now - 2 * 86400,
    }
    inputs = ScanInput(
        radar=radar,
        loops_weekly=LoopsWeeklyInputs(
            upcoming_events=[event],
            historical_meetings=[meeting],
            meeting_action_items=[{**meeting, "action_id": "action", "title": "补交供应对账"}],
            projects_and_demands=[
                {"id": "proj", "title": "审批优化", "updated_at": now - 10 * 86400}
            ],
            overdue_tickets=[
                {"id": "ticket", "title": "设备校验", "status": "open", "due_at": now - 3600}
            ],
        ),
    )
    friday = engine.discover(uid, hub, inputs, now=now)
    assert {item["scenario_code"] for item in friday} == {
        "R2",
        "R3",
        "R5",
        "O1",
        "O2",
        "O3",
        "O4",
        "O5",
        "C1",
        "C4",
        "C5",
        "C6",
        "E4",
    }
    accepted = []
    rejected_weekly = []
    for item in friday:
        code = item["scenario_code"]
        kind = "weekly" if code in ("E4", "O1", "O2", "O4", "O5") else "afternoon"
        reservation = engine.reserve_delivery(
            uid, hub, kind=kind, delivery_key=code, finding_ids=[item["finding_id"]], now=now
        )
        if reservation:
            accepted.append(item)
            assert engine.repo.settle_delivery(uid, hub, reservation, sent=True)
        elif kind == "weekly":
            rejected_weekly.append(code)
    assert len(accepted) == 8
    assert rejected_weekly
    assert (
        engine.reserve_delivery(
            uid,
            hub,
            kind="afternoon",
            delivery_key="overflow",
            standalone_fingerprint="new",
            now=now,
        )
        is None
    )
    first = accepted[0]
    tomorrow = now + 86400
    tomorrow_inputs = replace(inputs, loops_weekly=LoopsWeeklyInputs())
    repeated = engine.discover(uid, hub, tomorrow_inputs, now=tomorrow)
    assert first["fingerprint"] in {item["fingerprint"] for item in repeated}
    assert (
        engine.reserve_delivery(
            uid,
            hub,
            kind="intraday",
            delivery_key="duplicate",
            finding_ids=[first["finding_id"]],
            now=tomorrow,
        )
        is None
    )

    with world.advisor._memory.open_proactive_memory(uid, hub) as memory:
        assert memory.capture(
            fact_type="preference",
            domain="e5",
            text="偏好用摘要跟进",
            source_session_id="test",
            origin="confirmed_summary",
            now=_SUNDAY - 8 * 86400,
        )
        sunday = engine.discover(
            uid, hub, ScanInput(loops_weekly=LoopsWeeklyInputs(memory_guard=memory)), now=_SUNDAY
        )
    assert [item["scenario_code"] for item in sunday] == ["E5"]


@pytest.mark.asyncio
async def test_sunday_e5_callback_applies_in_authorized_store(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    advisor, alice, bob = world.advisor, world.alice, world.bob
    sunday = _SUNDAY + (alice.uid % 15) * 60
    monkeypatch.setattr(advisor.engine, "clock", lambda: sunday)
    with advisor._memory.open_proactive_memory(alice.uid, alice.hub) as memory:
        disabled = memory.capture(
            fact_type="preference",
            domain="disable",
            text="暂用纸质表格",
            source_session_id="test",
            origin="confirmed_summary",
            now=sunday - 8 * 86400,
        )
        assert disabled
        assert memory.recall(domain="disable", now=sunday - 3 * 86400)
    await advisor.tick(now=sunday)
    assert len(alice.messages) == 1
    assert not bob.messages
    message, card = next(iter(alice.messages.items()))
    actions = {button["action"]: button for button in buttons(card)}
    assert set(actions) == {"proactive_expand", "proactive_memory_keep", "proactive_memory_disable"}
    disable_value = actions["proactive_memory_disable"]
    before = advisor.engine.handle_card_action(
        disable_value["action_id"],
        bob.uid,
        message,
        alice.channel_id,
        hub_agent_id=alice.hub,
    )
    assert before["status"] == "invalid"
    assert (
        advisor.engine.handle_card_action(
            disable_value["action_id"],
            alice.uid,
            message,
            alice.channel_id,
            hub_agent_id=alice.hub,
            expected_action="proactive_memory_keep",
        )["status"]
        == "invalid"
    )
    assert (
        advisor.engine.handle_card_action(
            "forged",
            alice.uid,
            message,
            alice.channel_id,
            hub_agent_id=alice.hub,
        )["status"]
        == "invalid"
    )
    listed = await world.client.get(
        "/api/briefs/proactive/findings", params={"hub_agent_id": alice.hub}, headers=alice.auth
    )
    assert listed.status_code == 200
    [e5] = listed.json()["items"]
    assert "memory_ids" not in e5["evidence_meta"]
    assert "confirmable_memory_ids" not in e5["evidence_meta"]
    click(alice, bob, message, disable_value, "foreign")
    click(alice, alice, message + "_other", disable_value, "wrong-message")
    await drained(alice, bob)
    assert alice.patches.empty()
    with advisor._memory.open_proactive_memory(alice.uid, alice.hub) as memory:
        assert (
            memory.list_stale_or_unverified_memories(now=sunday)[0].memory_id == disabled.memory_id
        )
    click(alice, alice, message, disable_value, "disable")
    await drained(alice)
    patched, confirmation = alice.patches.get_nowait()
    assert patched == message and "已停用" in json.dumps(confirmation, ensure_ascii=False)
    click(alice, alice, message, disable_value, "disable-replay")
    await drained(alice)
    assert alice.patches.empty()
    with advisor._memory.open_proactive_memory(alice.uid, alice.hub) as memory:
        assert not memory.recall(domain="disable", now=sunday)
        assert not memory.filter_memory_refs([disabled.memory_id], domain="disable", now=sunday)
        assert any(fact.state == "disabled" for fact in memory._facts(sunday))
        kept = memory.capture(
            fact_type="preference",
            domain="keep",
            text="验证后继续使用周报",
            source_session_id="second",
            origin="confirmed_summary",
            now=sunday - 8 * 86400,
        )
        assert kept
    sunday += 15 * 60
    await advisor.tick(now=sunday)
    assert len(alice.messages) == 2
    message, card = list(alice.messages.items())[-1]
    actions = {button["action"]: button for button in buttons(card)}
    click(alice, alice, message, actions["proactive_expand"], "expand")
    await drained(alice)
    _, expanded = alice.patches.get_nowait()
    assert {button["action"]: button for button in buttons(expanded)}["proactive_memory_keep"][
        "action_id"
    ] == actions["proactive_memory_keep"]["action_id"]
    click(alice, alice, message, actions["proactive_memory_keep"], "keep")
    await drained(alice)
    assert alice.patches.get_nowait()[1]["header"]["template"] == "green"
    with advisor._memory.open_proactive_memory(alice.uid, alice.hub) as memory:
        assert [
            (fact.memory_id, fact.last_verified_at)
            for fact in memory.recall(domain="keep", now=sunday)
        ] == [
            (kept.memory_id, sunday),
        ]


@pytest.mark.asyncio
async def test_c5_scheduler_and_live_memory_api(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    advisor, alice = world.advisor, world.alice
    zone = ZoneInfo("Asia/Shanghai")
    now = int(datetime(2026, 12, 28, 14, alice.uid % 15, tzinfo=zone).timestamp())
    monkeypatch.setattr(advisor.engine, "clock", lambda: now)
    event = CalendarEventItem(
        "供应周会", "14:30", "15:30", start_ts=now + 1800, end_ts=now + 5400, event_id="event"
    )
    base = PersonalFeishuDigest(
        alice.uid,
        "2026-12-28",
        str(zone),
        "2026-12-28 14:00",
        ("calendar", "meetings"),
        True,
        calendar_events=(event,),
        source_statuses=(SourceFetchStatus("calendar", True), SourceFetchStatus("meetings", True)),
    )
    collect = AsyncMock(return_value=base)
    monkeypatch.setattr(advisor._calendar, "collect", collect)
    await advisor.tick(now=now)
    assert not alice.messages
    now += 15 * 60
    collect.return_value = replace(
        base,
        calendar_events=(replace(event, start_ts=now + 1800, end_ts=now + 5400),),
        meetings=(
            MeetingDigestItem(
                "prev",
                "供应周会",
                "12-26 14:00",
                summary="供应商已提交验收资料，待约定复核时间",
                ended_ts=now - 2 * 86400,
                start_ts=now - 2 * 86400 - 3600,
            ),
        ),
    )
    await advisor.tick(now=now)
    assert len(alice.messages) == 1
    assert "会前备忘" in json.dumps(next(iter(alice.messages.values())), ensure_ascii=False)

    _seed_memory(world.server, alice.hub)
    result = await world.client.post(
        f"/api/agents/{alice.hub}/memory/atoms/list", headers=alice.auth, json={}
    )
    assert result.status_code == 200, result.text
    [row] = result.json()["items"]
    assert row["fact_type"] == "preference"
    assert row["last_verified_at"]
    assert row["staleness_status"] == "valid"


@pytest.mark.asyncio
async def test_authorized_long_mcp_source_ids_reach_feishu_delivery(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    advisor, alice = world.advisor, world.alice
    local = datetime.now(advisor.engine.zone)
    moment = local.replace(hour=16, minute=0, second=0, microsecond=0)
    while moment < local or moment.weekday() >= 5:
        moment += timedelta(days=1)
    now = int(moment.timestamp())
    monkeypatch.setattr(advisor.engine, "clock", lambda: now)
    persistent_id = "p3b-business-source-" + "x" * 72
    advisor._connectors.put_custom_servers(
        alice.uid,
        {
            "business": {
                "transport": "streamable_http",
                "url": "https://business.test/mcp",
                "display_name": "授权业务看板",
                "persistent_id": persistent_id,
            }
        },
    )
    world.mcp_snapshot.update(
        projects_and_demands=[
            {
                "id": "project-1",
                "title": "质检看板上线",
                "status": "in_progress",
                "updated_at": now - 10 * 86400,
            }
        ],
        overdue_tickets=[
            {
                "id": "ticket-1",
                "title": "点检整改工单",
                "status": "open",
                "due_at": now - 7 * 86400,
            }
        ],
        inspection_plans=[
            {
                "device_id": "device-1",
                "device_name": "清洗设备",
                "device_status": "normal",
                "due_date": (moment.date() - timedelta(days=4)).isoformat(),
                "executed": False,
                "source": {"source_id": "dianjian", "source_name": "点检台账"},
            }
        ],
    )
    hub = advisor._repos.user_brief_repo.get_preference(alice.uid, alice.hub)
    for slot in range(5):
        await advisor.scan_hub(hub, now=now + slot * 900)

    rows = advisor.engine.repo.list_findings(alice.uid, alice.hub)
    found = {row["scenario_code"]: row for row in rows}
    assert {"C4", "C6", "R5"} <= found.keys()
    source_id = found["C4"]["source_id"]
    assert source_id.startswith("custom:") and source_id.endswith(persistent_id)
    assert len(source_id) > 64 and found["C6"]["source_id"] == source_id
    assert found["R5"]["evidence_meta"]["watermark_status"] == "verified"
    delivered = {
        button["finding_id"] for card in alice.messages.values() for button in buttons(card)
    }
    assert {found["C4"]["finding_id"], found["C6"]["finding_id"]} <= delivered
    assert not advisor.engine.repo.list_findings(world.bob.uid, world.bob.hub)
    assert not world.bob.messages
