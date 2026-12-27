"""Incremental cursor-based extractor for per-(user, agent) query digests and preferences."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from octop.infra.briefs.normalize import (
    extract_ai_answer,
    extract_human_question,
    extract_tool_blueprint,
    infer_preferences_from_digests,
    normalize_question_template,
    summarize_conclusion,
)
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos.user_briefs import UserBriefRepo

logger = logging.getLogger(__name__)

DEFAULT_WINDOW_DAYS = 14
DEFAULT_SUGGEST_THRESHOLD = 3


@dataclass(frozen=True)
class ExtractionStats:
    threads_scanned: int = 0
    messages_scanned: int = 0
    digests_inserted: int = 0
    subscriptions_updated: int = 0
    newly_suggested: int = 0
    preferences_updated: int = 0


class UserBriefExtractor:
    """Incrementally distill threads + thread_messages + trajectory_events per (user_id, agent_id)."""

    def __init__(self, db: DatabasePool, brief_repo: UserBriefRepo) -> None:
        self._db = db
        self._repo = brief_repo

    def extract_incremental(
        self,
        *,
        user_id: int | None = None,
        agent_id: str | None = None,
        thread_id: str | None = None,
        window_days: int = DEFAULT_WINDOW_DAYS,
        threshold: int = DEFAULT_SUGGEST_THRESHOLD,
        now_ts: int | None = None,
        max_threads: int = 500,
    ) -> ExtractionStats:
        """Scan unprocessed thread messages, insert digests, and refresh suggestions/preferences."""
        now = int(time.time()) if now_ts is None else int(now_ts)
        threads = self._list_candidate_threads(
            user_id=user_id,
            agent_id=agent_id,
            thread_id=thread_id,
            limit=max_threads,
        )
        threads_scanned = 0
        messages_scanned = 0
        digests_inserted = 0
        touched_scopes: set[tuple[int, str]] = set()

        for row in threads:
            tid = str(row["thread_id"])
            uid = int(row["user_id"])
            aid = str(row["agent_id"])
            cursor_seq = self._repo.get_cursor(tid)
            msgs = self._read_thread_messages_after(tid, cursor_seq)
            if not msgs:
                continue
            threads_scanned += 1
            messages_scanned += len(msgs)
            min_ts = min(int(m["created_at"]) for m in msgs)
            traj_events = self._read_trajectory_tool_events(tid, min_ts=float(min_ts - 5))

            # Group messages into turns: each valid human question -> subsequent AI messages until next human.
            turns = _split_turns(msgs)
            max_seq = cursor_seq
            for msg in msgs:
                max_seq = max(max_seq, int(msg["seq"]))

            for turn in turns:
                question = extract_human_question(str(turn["human"]["message_json"]))
                if not question:
                    continue
                norm = normalize_question_template(question)
                if norm is None:
                    continue
                ai_rows = turn["ai_rows"]
                if not ai_rows:
                    # Turn has not finished yet; wait before advancing cursor past it.
                    max_seq = min(max_seq, int(turn["human"]["seq"]) - 1)
                    break

                final_answer = ""
                ai_tool_calls: list[dict[str, Any]] = []
                for ai_row in ai_rows:
                    parsed = extract_ai_answer(str(ai_row["message_json"]))
                    if parsed is None:
                        continue
                    text, tcs = parsed
                    if tcs:
                        ai_tool_calls.extend(tcs)
                    if text:
                        final_answer = text

                if not final_answer and not ai_tool_calls:
                    continue

                turn_start_ts = int(turn["human"]["created_at"])
                next_turn_ts = turn["next_human_ts"]
                turn_traj = [
                    e
                    for e in traj_events
                    if e["ts"] >= turn_start_ts - 2
                    and (next_turn_ts is None or e["ts"] <= next_turn_ts + 2)
                ]
                blueprint = extract_tool_blueprint(ai_tool_calls, turn_traj)
                answer_summary = summarize_conclusion(final_answer)

                inserted = self._repo.insert_digest(
                    user_id=uid,
                    agent_id=aid,
                    thread_id=tid,
                    message_seq=int(turn["human"]["seq"]),
                    template_key=norm.template_key,
                    template_title=norm.template_title,
                    question_summary=norm.question_summary,
                    answer_summary=answer_summary,
                    tool_blueprint=blueprint,
                    asked_at=turn_start_ts,
                )
                if inserted:
                    digests_inserted += 1
                    touched_scopes.add((uid, aid))

            if max_seq > cursor_seq:
                self._repo.set_cursor(tid, max_seq)

        # If caller scoped explicitly to one (user_id, agent_id), refresh its aggregation too.
        if user_id is not None and agent_id is not None:
            touched_scopes.add((user_id, agent_id))

        subscriptions_updated = 0
        newly_suggested = 0
        preferences_updated = 0
        since_ts = now - max(1, window_days) * 86400

        for uid, aid in sorted(touched_scopes):
            sub_count, sug_count, pref_changed = self._refresh_scope(
                user_id=uid,
                agent_id=aid,
                since_ts=since_ts,
                threshold=max(1, threshold),
            )
            subscriptions_updated += sub_count
            newly_suggested += sug_count
            if pref_changed:
                preferences_updated += 1

        return ExtractionStats(
            threads_scanned=threads_scanned,
            messages_scanned=messages_scanned,
            digests_inserted=digests_inserted,
            subscriptions_updated=subscriptions_updated,
            newly_suggested=newly_suggested,
            preferences_updated=preferences_updated,
        )

    def _refresh_scope(
        self,
        *,
        user_id: int,
        agent_id: str,
        since_ts: int,
        threshold: int,
    ) -> tuple[int, int, bool]:
        aggregates = self._repo.aggregate_templates(user_id, agent_id, since_ts=since_ts)
        updated = 0
        newly_suggested = 0
        for agg in aggregates:
            tpl_key = str(agg["template_key"])
            hit_count = int(agg["hit_count"])
            last_asked_at = int(agg["last_asked_at"])
            latest = self._repo.latest_digest_for_template(user_id, agent_id, tpl_key)
            if latest is None:
                continue
            before = self._repo.get_subscription_by_template(user_id, agent_id, tpl_key)
            was_suggested = before is not None and before.status == "suggested"
            norm = normalize_question_template(latest.question_summary)
            canonical_prompt = norm.canonical_prompt if norm else latest.template_title
            # Prefer a non-empty tool blueprint from recent digests of this template.
            blueprint = latest.tool_blueprint
            if not blueprint:
                recent_tpl = self._repo.list_digests(
                    user_id, agent_id, template_key=tpl_key, limit=10
                )
                for item in recent_tpl:
                    if item.tool_blueprint:
                        blueprint = item.tool_blueprint
                        break
            after = self._repo.upsert_observed_subscription(
                user_id=user_id,
                agent_id=agent_id,
                template_key=tpl_key,
                template_title=latest.template_title,
                canonical_prompt=canonical_prompt,
                tool_blueprint=blueprint,
                hit_count=hit_count,
                last_asked_at=last_asked_at,
                promote_to_suggested=hit_count >= threshold,
            )
            updated += 1
            if not was_suggested and after.status == "suggested":
                newly_suggested += 1

        recent_digests = self._repo.list_digests(user_id, agent_id, limit=50)
        inferred = infer_preferences_from_digests(recent_digests)
        pref_changed = self._repo.update_inferred_preferences(
            user_id=user_id,
            agent_id=agent_id,
            inferred=inferred,
        )
        return updated, newly_suggested, pref_changed

    def _list_candidate_threads(
        self,
        *,
        user_id: int | None,
        agent_id: str | None,
        thread_id: str | None,
        limit: int,
    ) -> list[Any]:
        sql = (
            "SELECT t.thread_id, t.user_id, t.agent_id "
            "FROM threads t "
            "JOIN agents a ON a.agent_id = t.agent_id "
            "LEFT JOIN user_brief_cursors c ON c.thread_id = t.thread_id "
            "WHERE EXISTS ("
            "  SELECT 1 FROM thread_messages m "
            "  WHERE m.thread_id = t.thread_id AND m.seq > COALESCE(c.last_message_seq, 0)"
            ")"
        )
        params: list[object] = []
        if user_id is not None:
            sql += " AND t.user_id = ?"
            params.append(user_id)
        if agent_id is not None:
            sql += " AND t.agent_id = ?"
            params.append(agent_id)
        if thread_id is not None:
            sql += " AND t.thread_id = ?"
            params.append(thread_id)
        sql += " ORDER BY t.last_active DESC, t.created_at DESC LIMIT ?"
        params.append(max(1, limit))
        with self._db.connect() as conn:
            return list(conn.execute(sql, tuple(params)).fetchall())

    def _read_thread_messages_after(self, thread_id: str, after_seq: int) -> list[Any]:
        with self._db.connect() as conn:
            return list(
                conn.execute(
                    "SELECT seq, role, message_json, created_at FROM thread_messages "
                    "WHERE thread_id = ? AND seq > ? "
                    "AND role IN ('human', 'user', 'ai', 'assistant') "
                    "AND LENGTH(message_json) <= 524288 "
                    "ORDER BY seq ASC",
                    (thread_id, after_seq),
                ).fetchall()
            )

    def _read_trajectory_tool_events(
        self,
        thread_id: str,
        *,
        min_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        import json  # noqa: PLC0415

        sql = (
            "SELECT seq, ts, is_error, payload_json FROM trajectory_events "
            "WHERE thread_id = ? AND kind = 'tool'"
        )
        params: list[object] = [thread_id]
        if min_ts is not None:
            sql += " AND ts >= ?"
            params.append(min_ts)
        sql += " ORDER BY seq ASC"
        with self._db.connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        events: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(str(row["payload_json"] or "{}"))
            except ValueError:
                payload = {}
            events.append(
                {
                    "seq": int(row["seq"]),
                    "ts": float(row["ts"]),
                    "is_error": bool(row["is_error"]),
                    "payload": payload if isinstance(payload, dict) else {},
                }
            )
        return events


def _split_turns(messages: list[Any]) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for msg in messages:
        role = str(msg["role"]).lower()
        if role in ("human", "user"):
            if current is not None:
                current["next_human_ts"] = int(msg["created_at"])
                turns.append(current)
            current = {"human": msg, "ai_rows": [], "next_human_ts": None}
        elif role in ("ai", "assistant") and current is not None:
            current["ai_rows"].append(msg)
    if current is not None:
        turns.append(current)
    return turns
