"""Independent coverage for personal meeting-todo extraction and follow-up."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from octop.api.deps import current_user, get_server
from octop.api.routers import meeting_knowledge as api
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.knowledge.meeting_todos import (
    MeetingTodos,
    extract_candidates,
    is_summary_document,
)
from octop.infra.users.identity import Role, User

SUMMARY = """# 会议纪要

## 行动项
| 事项 | 负责人 | 截止时间 |
| --- | --- | --- |
| 提交验收清单 | Alice | 2026-12-26 |
| 更新发布说明 | 待确认 | 12月28日 |

- [ ] 复核回滚步骤（负责人：Alice，截止：2026-12-25）
"""

TRANSCRIPT = """# 原始转录

[S1] Alice
明天提交验收清单。
"""


class MemorySettings:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    def get(self, key: str) -> str | None:
        return self.data.get(key)

    def set(self, key: str, value: str) -> None:
        self.data[key] = value

    def delete(self, key: str) -> None:
        self.data.pop(key, None)

    def keys_with_prefix(self, prefix: str) -> list[str]:
        return [key for key in self.data if key.startswith(prefix)]

    def compare_and_set(self, key: str, expected_value: str | None, value: str) -> bool:
        current = self.data.get(key)
        if expected_value is None:
            if current is not None:
                return False
            self.data[key] = value
            return True
        if current != expected_value:
            return False
        self.data[key] = value
        return True


def _user(uid: int, name: str, role: str = Role.USER) -> User:
    return User(uid, name, role, name, locale="zh")


def _todos(
    *,
    allowed: set[int] | None = None,
    documents: dict[str, dict[str, str]] | None = None,
    timezone: str = "Asia/Shanghai",
    now: datetime | None = None,
) -> MeetingTodos:
    allowed_ids = allowed if allowed is not None else {1, 2}
    docs = documents or {
        "sum-1": {"path": "1234567-会议纪要-abcd.md", "text": SUMMARY},
        "raw-1": {"path": "1234567-原始转录-abcd.md", "text": TRANSCRIPT},
    }

    async def access(user: User) -> dict[str, object]:
        return {"enabled": user.id in allowed_ids, "kb_id": "kb", "name": "部门会议"}

    async def library(_user: User) -> dict[str, object]:
        return {
            "name": "部门会议",
            "files": [{"id": doc_id, "path": row["path"]} for doc_id, row in docs.items()],
        }

    async def document(user: User, document_id: str) -> str:
        if user.id not in allowed_ids:
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        row = docs.get(document_id)
        if row is None:
            raise OctopError.localized(ErrorCode.KNOWLEDGE_NOT_FOUND)
        return row["text"]

    clock = now or datetime(2026, 12, 25, 9, 0, tzinfo=ZoneInfo(timezone))
    return MeetingTodos(
        settings=MemorySettings(),
        timezone=timezone,
        access=access,
        library=library,
        document=document,
        now=lambda: clock,
    )


def test_extracts_action_table_and_checkbox_from_minutes() -> None:
    items = extract_candidates(SUMMARY, default_owner="Alice", today="2026-12-25")
    titles = [item["title"] for item in items]
    assert "提交验收清单" in titles
    assert "更新发布说明" in titles
    assert "复核回滚步骤" in titles
    by_title = {item["title"]: item for item in items}
    assert by_title["提交验收清单"]["owner"] == "Alice"
    assert by_title["提交验收清单"]["due_date"] == "2026-12-26"
    assert by_title["更新发布说明"]["owner"] == "Alice"
    assert by_title["更新发布说明"]["due_date"] == "2026-12-28"


def test_summary_paths_exclude_transcripts() -> None:
    assert is_summary_document("1234567-会议纪要-abcd.md")
    assert is_summary_document("notes/Meeting minutes.md")
    assert not is_summary_document("1234567-原始转录-abcd.md")
    assert not is_summary_document("Transcript.md")


@pytest.mark.asyncio
async def test_member_extracts_only_readable_summaries_and_paste_backup() -> None:
    service = _todos()
    alice = _user(1, "Alice")
    summaries = await service.list_summaries(alice)
    assert [row["id"] for row in summaries["files"]] == ["sum-1"]
    extracted = await service.extract(alice, document_id="sum-1")
    assert extracted["meeting_id"] == "1234567"
    assert extracted["candidates"]
    pasted = await service.extract(alice, text="- [ ] 粘贴后的跟进事项")
    assert pasted["candidates"][0]["title"] == "粘贴后的跟进事项"
    with pytest.raises(OctopError) as denied:
        await service.extract(alice, document_id="raw-1")
    assert denied.value.code == ErrorCode.KNOWLEDGE_FORBIDDEN


@pytest.mark.asyncio
async def test_confirm_persists_per_user_and_skips_same_day_duplicates() -> None:
    service = _todos()
    alice = _user(1, "Alice")
    bob = _user(2, "Bob")
    first = await service.confirm(
        alice,
        [
            {
                "title": "提交验收清单",
                "owner": "Alice",
                "due_date": "2026-12-26",
                "meeting_id": "1234567",
            }
        ],
    )
    assert len(first["items"]) == 1
    again = await service.confirm(
        alice,
        [
            {
                "title": "提交验收清单",
                "owner": "Alice",
                "due_date": "2026-12-26",
                "meeting_id": "1234567",
            }
        ],
    )
    assert again["skipped"] == 1
    assert len((await service.list_items(alice))["items"]) == 1
    assert (await service.list_items(bob))["items"] == []


@pytest.mark.asyncio
async def test_regular_member_can_postpone_and_complete_without_assigning_others() -> None:
    service = _todos()
    alice = _user(1, "Alice")
    created = await service.confirm(
        alice,
        [{"title": "提交验收清单", "owner": "Bob", "due_date": "2026-12-26", "meeting_id": "m1"}],
    )
    todo_id = created["items"][0]["id"]
    postponed = await service.update(alice, todo_id, postpone_days=2)
    assert postponed["due_date"] == "2026-12-28"
    done = await service.update(alice, todo_id, status="done")
    assert done["status"] == "done"
    reminders = await service.reminders(alice)
    assert reminders["items"] == []
    bob_items = (await service.list_items(_user(2, "Bob")))["items"]
    assert bob_items == []


@pytest.mark.asyncio
async def test_reminders_use_server_timezone_and_dedupe_the_same_day() -> None:
    shanghai = datetime(2026, 12, 25, 0, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    service = _todos(timezone="Asia/Shanghai", now=shanghai)
    alice = _user(1, "Alice")
    await service.confirm(
        alice,
        [
            {"title": "今日到期", "owner": "Alice", "due_date": "2026-12-25", "meeting_id": "m1"},
            {"title": "三日临期", "owner": "Alice", "due_date": "2026-12-27", "meeting_id": "m1"},
            {"title": "已经逾期", "owner": "Alice", "due_date": "2026-12-24", "meeting_id": "m1"},
            {"title": "尚早", "owner": "Alice", "due_date": "2026-12-30", "meeting_id": "m1"},
        ],
    )
    first = await service.reminders(alice)
    kinds = {item["title"]: item["kind"] for item in first["items"]}
    assert kinds == {"今日到期": "due", "三日临期": "upcoming", "已经逾期": "overdue"}
    assert first["today"] == "2026-12-25"
    assert first["timezone"] == "Asia/Shanghai"
    await service.ack_reminders(alice, [item["id"] for item in first["items"]])
    second = await service.reminders(alice)
    assert second["items"] == []


@pytest.mark.asyncio
async def test_revoked_access_hides_todo_details() -> None:
    allowed = {1}
    service = _todos(allowed=allowed)
    alice = _user(1, "Alice")
    await service.confirm(
        alice,
        [
            {
                "title": "秘密行动项",
                "owner": "Alice",
                "due_date": "2026-12-25",
                "meeting_id": "m1",
                "excerpt": "内部决议原文",
            }
        ],
    )
    allowed.clear()
    listed = await service.list_items(alice)
    assert listed["access"] is False
    assert listed["items"] == []
    blob = str(listed)
    assert "秘密行动项" not in blob
    assert "内部决议原文" not in blob
    reminders = await service.reminders(alice)
    assert reminders["items"] == []
    assert "秘密行动项" not in str(reminders)
    with pytest.raises(OctopError) as denied:
        await service.extract(alice, text=SUMMARY)
    assert denied.value.code == ErrorCode.FORBIDDEN


@pytest.mark.asyncio
async def test_utc_clock_does_not_shift_shanghai_due_day() -> None:
    utc_evening = datetime(2026, 12, 24, 16, 30, tzinfo=ZoneInfo("UTC"))
    service = _todos(timezone="Asia/Shanghai", now=utc_evening)
    alice = _user(1, "Alice")
    await service.confirm(
        alice,
        [{"title": "跨日到期", "owner": "Alice", "due_date": "2026-12-25", "meeting_id": "m1"}],
    )
    reminders = await service.reminders(alice)
    assert reminders["today"] == "2026-12-25"
    assert reminders["items"][0]["kind"] == "due"


@pytest.mark.asyncio
async def test_http_member_routes_are_personal_and_hide_details_after_revocation() -> None:
    allowed = {1, 2}
    service = _todos(allowed=allowed)
    alice = _user(1, "Alice")
    bob = _user(2, "Bob")
    current = {"user": alice}
    server = SimpleNamespace(
        _meeting_todos=service,
        services=SimpleNamespace(config=SimpleNamespace(default_timezone="Asia/Shanghai")),
    )
    app = FastAPI()
    app.include_router(api.router, prefix="/api")
    app.dependency_overrides[get_server] = lambda: server
    app.dependency_overrides[current_user] = lambda: current["user"]

    @app.exception_handler(OctopError)
    async def error_handler(_, exc):
        return JSONResponse(status_code=exc.status, content={"code": exc.code.value})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        extracted = await client.post(
            "/api/enterprise/meeting-knowledge/todos/extract",
            json={"text": "- [ ] 接口待办（截止：2026-12-25）"},
        )
        assert extracted.status_code == 200
        candidate = extracted.json()["candidates"][0]
        created = await client.post(
            "/api/enterprise/meeting-knowledge/todos",
            json={
                "items": [
                    {
                        "title": candidate["title"],
                        "owner": "Alice",
                        "due_date": "2026-12-25",
                        "meeting_id": "paste",
                    }
                ]
            },
        )
        assert created.status_code == 200
        todo_id = created.json()["items"][0]["id"]
        postponed = await client.patch(
            f"/api/enterprise/meeting-knowledge/todos/{todo_id}",
            json={"postpone_days": 1},
        )
        assert postponed.json()["due_date"] == "2026-12-26"
        current["user"] = bob
        bob_list = await client.get("/api/enterprise/meeting-knowledge/todos")
        assert bob_list.status_code == 200
        assert bob_list.json()["access"] is True
        assert bob_list.json()["items"] == []
        current["user"] = alice
        allowed.clear()
        revoked = await client.get("/api/enterprise/meeting-knowledge/todos")
        assert revoked.json()["access"] is False
        assert revoked.json()["items"] == []
        assert "接口待办" not in revoked.text
        reminders = await client.get("/api/enterprise/meeting-knowledge/todos/reminders")
        assert reminders.json()["items"] == []
        assert "接口待办" not in reminders.text


def test_three_section_summary_ignores_finished_tasks():
    rows = extract_candidates(
        "## 三、会议待办\n1. 核对损耗（负责人：小张，截止：2026-12-27）\n- [x] 已完成",
        default_owner="本人",
        today="2026-12-25",
    )
    assert [r["title"] for r in rows] == ["核对损耗"]


async def test_reassigned_knowledge_base_isolated():
    service = _todos()
    u = _user(1, "Alice")
    await service.confirm(u, [{"title": "私人", "due_date": "2026-12-25"}])

    async def changed(user):
        return {"enabled": True, "kb_id": "different"}

    service._access = changed
    assert not (await service.list_items(u))["items"]
    assert not (await service.reminders(u))["items"]
