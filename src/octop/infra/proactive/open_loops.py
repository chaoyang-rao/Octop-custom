"""Track evidenced work in the hub's private conversation and reserve C7 drafts."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import time as local_time
from hashlib import sha256
from typing import Literal

from octop.infra.briefs.personal_feishu import sanitize_personal_text
from octop.infra.db.repos._base import DbRow
from octop.infra.proactive.contracts import EvidenceMeta, ProactiveFinding
from octop.infra.proactive.engine import ProactiveEngine, _Candidate
from octop.infra.utils.ulid import new_ulid

_CLOSED = re.compile(
    r"^(?:这件事[，, ]*)?(?:好了|不用了|已经?处理了?|已完成|先这样|搞定了|已搞定)(?=$|[。！!，,；;\s])"
)
_DISMISSED = re.compile(r"^(?:不再提醒|别再提醒)(?=$|[。！!，,；;\s])")


@dataclass(frozen=True)
class LoopState:
    """Current scoped state assembled by the caller from conversation and linked records."""

    checked: bool = False
    running_turn: bool = False
    waiting_hitl: bool = False
    in_meeting: bool = False
    typing: bool = False
    latest_user_at: int | None = None
    same_topic_user_reply: str = ""
    same_topic_conclusion: bool = False
    task_completed: bool = False
    mention_replied: bool = False
    approval_processed: bool = False
    ignored: bool = False

    @property
    def dismissed(self) -> bool:
        return self.ignored or _DISMISSED.match(self.same_topic_user_reply.strip()) is not None

    @property
    def closed(self) -> bool:
        return (
            self.same_topic_conclusion
            or self.task_completed
            or self.mention_replied
            or self.approval_processed
            or _CLOSED.match(self.same_topic_user_reply.strip()) is not None
        )


@dataclass(frozen=True)
class LoopObservation:
    session_id: str
    message_id: str
    topic_key: str
    domain: str
    intent_summary: str
    last_user_at: int
    intent_kind: Literal["research", "write", "follow_up", "confirmation", "qa", "chat"]
    hub_private_chat: bool
    pending_work: bool
    assistant_completed: bool = False
    draft_markdown: str = ""
    evidence_ref: str = ""
    artifact_kind: Literal["tool_receipt", "draft", "options"] | None = None
    draft_valid_until: int | None = None
    state: LoopState = LoopState()


@dataclass(frozen=True)
class LoopDelivery:
    delivery_id: str
    loop_id: str
    finding: ProactiveFinding
    session_id: str
    message_id: str
    domain: str


class OpenLoopTracker:
    def __init__(self, engine: ProactiveEngine) -> None:
        self.engine = engine
        self.repo = engine.repo

    def observe(
        self,
        user_id: int,
        hub_agent_id: str,
        observation: LoopObservation,
        *,
        now: int | None = None,
    ) -> str | None:
        current = int(self.engine.clock()) if now is None else now
        date = self.engine.local_datetime(current).date()
        topic = " ".join(observation.topic_key.casefold().split())
        domain = observation.domain.strip().casefold()
        if not (
            observation.hub_private_chat
            and topic
            and domain
            and observation.session_id
            and observation.message_id
        ):
            return None
        if observation.last_user_at > current:
            return None
        biz_date = self.engine.local_datetime(observation.last_user_at).date().isoformat()
        topic_fingerprint = sha256(
            json.dumps((domain, topic), ensure_ascii=False).encode()
        ).hexdigest()
        if (
            observation.state.closed
            or observation.assistant_completed
            or observation.state.dismissed
        ):
            for row in self.repo.list_open_loops(user_id, hub_agent_id, biz_date=date.isoformat()):
                if (
                    row["topic_fingerprint"] == topic_fingerprint
                    and row["session_id"] == observation.session_id
                    and row["last_user_at"] <= observation.last_user_at
                ):
                    self.repo.close_open_loop(
                        user_id,
                        hub_agent_id,
                        row["loop_id"],
                        now=current,
                        dismissed=observation.state.dismissed and not observation.state.closed,
                        expected_last_user_at=row["last_user_at"],
                    )
            return None
        if (
            biz_date != date.isoformat()
            or not observation.pending_work
            or observation.intent_kind not in ("research", "write", "follow_up", "confirmation")
            or not observation.artifact_kind
            or not observation.evidence_ref.strip()
        ):
            return None
        summary = sanitize_personal_text(observation.intent_summary, max_len=150)
        draft = "\n".join(
            sanitize_personal_text(line, max_len=600)
            for line in observation.draft_markdown.splitlines()[:32]
        ).strip()
        if not summary or not draft:
            return None
        policy = self.repo.get_rule_values(user_id, hub_agent_id).get(("schedule", "c7"))
        delay = policy.get("delay_minutes", 90) if isinstance(policy, dict) else 90
        minutes = delay if isinstance(delay, int) and not isinstance(delay, bool) else 90
        due_at = observation.last_user_at + 60 * max(90, min(120, minutes))
        stored = self.repo.upsert_open_loop(
            {
                "loop_id": new_ulid(),
                "user_id": user_id,
                "hub_agent_id": hub_agent_id,
                "session_id": observation.session_id,
                "message_id": observation.message_id,
                "biz_date": biz_date,
                "topic_fingerprint": topic_fingerprint,
                "domain": domain,
                "intent_summary": summary,
                "draft_markdown": draft,
                "evidence_ref": observation.evidence_ref,
                "draft_valid_until": observation.draft_valid_until,
                "last_user_at": observation.last_user_at,
                "due_at": due_at,
                "next_check_at": due_at,
                "created_at": current,
                "updated_at": current,
            }
        )
        return str(stored["loop_id"]) if stored is not None else None

    def _can_send(self, user_id: int, hub_agent_id: str, current: int) -> bool:
        local = self.engine.local_datetime(current)
        rules = self.repo.get_rule_values(user_id, hub_agent_id)
        if rules.get(("mute_category", "loop")) or rules.get(("mute_source", "hub_private_chat")):
            return False
        schedule = rules.get(("schedule", "c7"))
        start, end, weekdays = local_time(12), local_time(18, 30), True
        if isinstance(schedule, dict):
            try:
                configured_start = local_time.fromisoformat(str(schedule.get("start", start)))
                end = local_time.fromisoformat(str(schedule.get("end", end)))
                if configured_start.tzinfo is not None or end.tzinfo is not None:
                    return False
                start = max(start, configured_start)
                weekdays = schedule.get("weekdays_only", True) is not False
            except (TypeError, ValueError):
                return False
        return (not weekdays or local.weekday() < 5) and start <= local.time() < end

    def collect_due(
        self,
        user_id: int,
        hub_agent_id: str,
        read_state: Callable[[DbRow], LoopState | None],
        *,
        now: int | None = None,
        memory_refs: Callable[[DbRow], list[str]] | None = None,
    ) -> list[LoopDelivery]:
        """Read closure/presence before reserving. Only returned cards may be sent."""
        current = int(self.engine.clock()) if now is None else now
        biz_date = self.engine.local_datetime(current).date().isoformat()
        can_send = self._can_send(user_id, hub_agent_id, current)
        results = []
        for row in self.repo.list_open_loops(user_id, hub_agent_id, biz_date=biz_date):
            state = read_state(row)
            if state is not None and state.closed:
                self.repo.close_open_loop(
                    user_id,
                    hub_agent_id,
                    row["loop_id"],
                    now=current,
                    expected_last_user_at=row["last_user_at"],
                )
                continue
            if (state is not None and state.dismissed) or row["biz_date"] != biz_date:
                self.repo.close_open_loop(
                    user_id,
                    hub_agent_id,
                    row["loop_id"],
                    now=current,
                    dismissed=True,
                    expected_last_user_at=row["last_user_at"],
                )
                continue
            if (
                not can_send
                or row["status"] != "open"
                or current < row["next_check_at"]
                or not row["draft_markdown"]
                or not row["evidence_ref"]
                or state is None
                or not state.checked
                or state.running_turn
                or state.waiting_hitl
                or state.in_meeting
                or state.typing
                or state.latest_user_at != row["last_user_at"]
            ):
                continue
            stale = row["draft_valid_until"] is not None and row["draft_valid_until"] <= current
            evidence: EvidenceMeta = {
                "watermark": None,
                "collected_at": self.engine.local_datetime(row["updated_at"]).isoformat(
                    timespec="seconds"
                ),
                "completeness": "partial",
                "watermark_status": "needs_recheck" if stale else "reference",
                "source_refs": [row["session_id"], row["message_id"], row["evidence_ref"]],
                "memory_refs": memory_refs(row) if memory_refs is not None else [],
            }
            morning = self.engine.local_datetime(row["last_user_at"]).hour < 12
            summary = "上午这件事停在这里。" if morning else "这件事今天停在这里。"
            if stale:
                summary += "原数据已过有效期，需重新读取来源后补齐。"
                draft = "待核验步骤：按原会话引用重新读取来源，再补齐草稿。"
            else:
                summary += row["intent_summary"]
                draft = row["draft_markdown"]
            # Reject the same intent on a second node even if both saw it before
            # the first delivery. The ledger transitions the loop in that transaction.
            candidate = _Candidate(
                "C7",
                "P2",
                "hub_private_chat",
                "总助手私聊",
                row["loop_id"],
                "日内事项补稿",
                summary,
                evidence,
                draft,
                loop_id=row["loop_id"],
            )
            finding = self.engine._save(user_id, hub_agent_id, candidate, current)
            delivery_id = self.repo.reserve_delivery(
                user_id,
                hub_agent_id,
                kind="c7",
                delivery_key=f"c7:{row['loop_id']}",
                biz_date=biz_date,
                finding_ids=[finding["finding_id"]],
                now=current,
                loop_last_user_at=row["last_user_at"],
                standalone_fingerprint=f"c7-intent:{row['topic_fingerprint']}",
            )
            if delivery_id is not None:
                results.append(
                    LoopDelivery(
                        delivery_id,
                        row["loop_id"],
                        finding,
                        row["session_id"],
                        row["message_id"],
                        row["domain"],
                    )
                )
        return results
