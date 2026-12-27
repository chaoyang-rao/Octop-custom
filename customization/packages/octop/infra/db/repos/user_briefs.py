"""Data-access layer for per-(user, agent) preferences, query digests, and brief subscriptions."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import DbRow, bool_int, now_ts
from octop.infra.utils.ulid import new_ulid

VALID_DELIVERY_CHANNELS = frozenset({"auto", "web", "feishu"})
VALID_SUBSCRIPTION_STATUSES = frozenset({"candidate", "suggested", "subscribed", "dismissed"})
HUB_PREFERENCE_KEYS = (
    "brief_hub_mode",
    "aggregate_agent_ids",
    "personal_feishu_sources",
    "personal_feishu_connector_id",
)


def merge_hub_preference_keys(current: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Keep hub routing keys unless the incoming payload explicitly replaces them."""
    merged = dict(incoming)
    for key in HUB_PREFERENCE_KEYS:
        if key not in merged and key in current:
            merged[key] = current[key]
    return merged


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        val = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    return val if isinstance(val, dict) else {}


def _optional_int(row: DbRow, key: str) -> int | None:
    try:
        value = row[key]
    except (KeyError, IndexError):
        return None
    return int(value) if value is not None else None


def _parse_json_list(raw: Any) -> list[dict[str, Any]]:
    if not raw:
        return []
    try:
        val = json.loads(str(raw))
    except (TypeError, ValueError):
        return []
    return [item for item in val if isinstance(item, dict)] if isinstance(val, list) else []


@dataclass(frozen=True)
class UserExpertPreferenceRow:
    user_id: int
    agent_id: str
    preferences: dict[str, Any]
    daily_brief_enabled: bool = False
    push_time: str = "08:30"
    weekdays_only: bool = True
    only_on_anomaly: bool = False
    delivery_channel: str = "auto"
    user_edited: bool = False
    updated_at: int = 0

    @classmethod
    def from_row(cls, r: DbRow) -> UserExpertPreferenceRow:
        return cls(
            user_id=int(r["user_id"]),
            agent_id=str(r["agent_id"]),
            preferences=_parse_json_dict(r["preferences_json"]),
            daily_brief_enabled=bool(r["daily_brief_enabled"]),
            push_time=str(r["push_time"] or "08:30"),
            weekdays_only=bool(r["weekdays_only"]),
            only_on_anomaly=bool(r["only_on_anomaly"]),
            delivery_channel=str(r["delivery_channel"] or "auto"),
            user_edited=bool(r["user_edited"]),
            updated_at=int(r["updated_at"]),
        )


@dataclass(frozen=True)
class UserQueryDigestRow:
    id: int
    digest_id: str
    user_id: int
    agent_id: str
    thread_id: str
    message_seq: int
    template_key: str
    template_title: str
    question_summary: str
    answer_summary: str
    tool_blueprint: list[dict[str, Any]]
    asked_at: int
    created_at: int

    @classmethod
    def from_row(cls, r: DbRow) -> UserQueryDigestRow:
        return cls(
            id=int(r["id"]),
            digest_id=str(r["digest_id"]),
            user_id=int(r["user_id"]),
            agent_id=str(r["agent_id"]),
            thread_id=str(r["thread_id"]),
            message_seq=int(r["message_seq"]),
            template_key=str(r["template_key"]),
            template_title=str(r["template_title"]),
            question_summary=str(r["question_summary"]),
            answer_summary=str(r["answer_summary"] or ""),
            tool_blueprint=_parse_json_list(r["tool_blueprint_json"]),
            asked_at=int(r["asked_at"]),
            created_at=int(r["created_at"]),
        )


@dataclass(frozen=True)
class UserBriefSubscriptionRow:
    id: int
    subscription_id: str
    user_id: int
    agent_id: str
    template_key: str
    template_title: str
    canonical_prompt: str
    tool_blueprint: list[dict[str, Any]]
    hit_count: int
    last_asked_at: int
    status: str
    suggested_at: int | None
    confirmed_at: int | None
    last_pushed_at: int | None
    suggestion_card_sent_at: int | None
    created_at: int
    updated_at: int

    @classmethod
    def from_row(cls, r: DbRow) -> UserBriefSubscriptionRow:
        return cls(
            id=int(r["id"]),
            subscription_id=str(r["subscription_id"]),
            user_id=int(r["user_id"]),
            agent_id=str(r["agent_id"]),
            template_key=str(r["template_key"]),
            template_title=str(r["template_title"]),
            canonical_prompt=str(r["canonical_prompt"]),
            tool_blueprint=_parse_json_list(r["tool_blueprint_json"]),
            hit_count=int(r["hit_count"]),
            last_asked_at=int(r["last_asked_at"]),
            status=str(r["status"]),
            suggested_at=int(r["suggested_at"]) if r["suggested_at"] is not None else None,
            confirmed_at=int(r["confirmed_at"]) if r["confirmed_at"] is not None else None,
            last_pushed_at=int(r["last_pushed_at"]) if r["last_pushed_at"] is not None else None,
            suggestion_card_sent_at=_optional_int(r, "suggestion_card_sent_at"),
            created_at=int(r["created_at"]),
            updated_at=int(r["updated_at"]),
        )


@dataclass(frozen=True)
class UserBriefPushLogRow:
    id: int
    push_id: str
    user_id: int
    agent_id: str
    biz_date: str
    status: str
    delivery_channel: str
    session_key: str
    summary_preview: str
    created_at: int

    @classmethod
    def from_row(cls, r: DbRow) -> UserBriefPushLogRow:
        return cls(
            id=int(r["id"]),
            push_id=str(r["push_id"]),
            user_id=int(r["user_id"]),
            agent_id=str(r["agent_id"]),
            biz_date=str(r["biz_date"]),
            status=str(r["status"]),
            delivery_channel=str(r["delivery_channel"] or ""),
            session_key=str(r["session_key"] or ""),
            summary_preview=str(r["summary_preview"] or ""),
            created_at=int(r["created_at"]),
        )


class UserBriefRepo:
    """Strictly (user_id, agent_id)-scoped persistence for preferences, digests, and briefs."""

    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    # ------------------------------------------------------------------
    # Preferences
    # ------------------------------------------------------------------

    def get_preference(self, user_id: int, agent_id: str) -> UserExpertPreferenceRow:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM user_expert_preferences WHERE user_id = ? AND agent_id = ?",
                (user_id, agent_id),
            ).fetchone()
        if row is None:
            return UserExpertPreferenceRow(user_id=user_id, agent_id=agent_id, preferences={})
        return UserExpertPreferenceRow.from_row(row)

    def upsert_preference(
        self,
        *,
        user_id: int,
        agent_id: str,
        preferences: dict[str, Any] | None = None,
        daily_brief_enabled: bool | None = None,
        push_time: str | None = None,
        weekdays_only: bool | None = None,
        only_on_anomaly: bool | None = None,
        delivery_channel: str | None = None,
        user_edited: bool | None = None,
    ) -> UserExpertPreferenceRow:
        current = self.get_preference(user_id, agent_id)
        merged_prefs = dict(current.preferences) if preferences is None else dict(preferences)
        channel = delivery_channel if delivery_channel is not None else current.delivery_channel
        if channel not in VALID_DELIVERY_CHANNELS:
            raise ValueError(f"invalid delivery_channel: {channel!r}")
        enabled = (
            current.daily_brief_enabled
            if daily_brief_enabled is None
            else bool(daily_brief_enabled)
        )
        resolved_time = push_time if push_time is not None else current.push_time
        resolved_weekdays = current.weekdays_only if weekdays_only is None else bool(weekdays_only)
        resolved_anomaly = (
            current.only_on_anomaly if only_on_anomaly is None else bool(only_on_anomaly)
        )
        resolved_edited = current.user_edited if user_edited is None else bool(user_edited)
        ts = now_ts()
        with self._db.transaction() as conn:
            if merged_prefs.get("brief_hub_mode"):
                if self._db.dialect == "postgresql":
                    conn.execute(
                        "SELECT id FROM users WHERE id = ? FOR UPDATE",
                        (user_id,),
                    ).fetchone()
                rows = conn.execute(
                    "SELECT agent_id, preferences_json FROM user_expert_preferences WHERE user_id = ?",
                    (user_id,),
                ).fetchall()
                for row in rows:
                    other_id = str(row["agent_id"])
                    if other_id == agent_id:
                        continue
                    other_prefs = _parse_json_dict(row["preferences_json"])
                    if not other_prefs.get("brief_hub_mode"):
                        continue
                    other_prefs["brief_hub_mode"] = False
                    conn.execute(
                        "UPDATE user_expert_preferences SET preferences_json = ?, updated_at = ? "
                        "WHERE user_id = ? AND agent_id = ?",
                        (json.dumps(other_prefs, ensure_ascii=False), ts, user_id, other_id),
                    )
            conn.execute(
                "INSERT INTO user_expert_preferences("
                "user_id, agent_id, preferences_json, daily_brief_enabled, push_time, "
                "weekdays_only, only_on_anomaly, delivery_channel, user_edited, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id, agent_id) DO UPDATE SET "
                "preferences_json = excluded.preferences_json, "
                "daily_brief_enabled = excluded.daily_brief_enabled, "
                "push_time = excluded.push_time, "
                "weekdays_only = excluded.weekdays_only, "
                "only_on_anomaly = excluded.only_on_anomaly, "
                "delivery_channel = excluded.delivery_channel, "
                "user_edited = excluded.user_edited, "
                "updated_at = excluded.updated_at",
                (
                    user_id,
                    agent_id,
                    json.dumps(merged_prefs, ensure_ascii=False),
                    bool_int(enabled),
                    resolved_time,
                    bool_int(resolved_weekdays),
                    bool_int(resolved_anomaly),
                    channel,
                    bool_int(resolved_edited),
                    ts,
                ),
            )
        return self.get_preference(user_id, agent_id)

    def update_inferred_preferences(
        self,
        *,
        user_id: int,
        agent_id: str,
        inferred: dict[str, Any],
    ) -> bool:
        """Persist auto-inferred preferences unless the user explicitly edited them."""
        current = self.get_preference(user_id, agent_id)
        if current.user_edited:
            return False
        merged = merge_hub_preference_keys(current.preferences, inferred)
        if not inferred or current.preferences == merged:
            return False
        self.upsert_preference(
            user_id=user_id,
            agent_id=agent_id,
            preferences=merged,
            user_edited=False,
        )
        return True

    def clear_other_brief_hubs(self, user_id: int, keep_agent_id: str) -> None:
        """Keep at most one ``brief_hub_mode`` preference for ``user_id``."""
        for pref in self.list_preferences_for_user(user_id):
            if pref.agent_id == keep_agent_id or not pref.preferences.get("brief_hub_mode"):
                continue
            cleared = dict(pref.preferences)
            cleared["brief_hub_mode"] = False
            self.upsert_preference(
                user_id=user_id,
                agent_id=pref.agent_id,
                preferences=cleared,
            )

    def list_preferences_for_user(self, user_id: int) -> list[UserExpertPreferenceRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM user_expert_preferences WHERE user_id = ? ORDER BY agent_id ASC",
                (user_id,),
            ).fetchall()
        return [UserExpertPreferenceRow.from_row(r) for r in rows]

    def list_enabled_brief_preferences(self) -> list[UserExpertPreferenceRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT p.* FROM user_expert_preferences p "
                "JOIN agents a ON a.agent_id = p.agent_id "
                "JOIN users u ON u.id = p.user_id "
                "WHERE p.daily_brief_enabled = 1 AND a.enabled = 1 AND u.disabled = 0 "
                "ORDER BY p.user_id ASC, p.agent_id ASC"
            ).fetchall()
        return [UserExpertPreferenceRow.from_row(r) for r in rows]

    # ------------------------------------------------------------------
    # Cursors & Digests
    # ------------------------------------------------------------------

    def get_cursor(self, thread_id: str) -> int:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT last_message_seq FROM user_brief_cursors WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
        return int(row["last_message_seq"]) if row else 0

    def set_cursor(self, thread_id: str, last_message_seq: int) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO user_brief_cursors(thread_id, last_message_seq, updated_at) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(thread_id) DO UPDATE SET "
                "last_message_seq = CASE "
                "  WHEN excluded.last_message_seq > user_brief_cursors.last_message_seq "
                "  THEN excluded.last_message_seq "
                "  ELSE user_brief_cursors.last_message_seq END, "
                "updated_at = excluded.updated_at",
                (thread_id, last_message_seq, now_ts()),
            )

    def insert_digest(
        self,
        *,
        user_id: int,
        agent_id: str,
        thread_id: str,
        message_seq: int,
        template_key: str,
        template_title: str,
        question_summary: str,
        answer_summary: str,
        tool_blueprint: list[dict[str, Any]],
        asked_at: int,
    ) -> bool:
        """Insert a query digest idempotently; returns True when newly inserted."""
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO user_query_digests("
                "digest_id, user_id, agent_id, thread_id, message_seq, "
                "template_key, template_title, question_summary, answer_summary, "
                "tool_blueprint_json, asked_at, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id, agent_id, thread_id, message_seq) DO NOTHING",
                (
                    new_ulid(),
                    user_id,
                    agent_id,
                    thread_id,
                    message_seq,
                    template_key,
                    template_title,
                    question_summary,
                    answer_summary,
                    json.dumps(tool_blueprint, ensure_ascii=False),
                    asked_at,
                    now_ts(),
                ),
            )
        return int(cursor.rowcount or 0) > 0

    def list_digests(
        self,
        user_id: int,
        agent_id: str,
        *,
        since_ts: int | None = None,
        template_key: str | None = None,
        limit: int = 100,
    ) -> list[UserQueryDigestRow]:
        sql = "SELECT * FROM user_query_digests WHERE user_id = ? AND agent_id = ?"
        params: list[object] = [user_id, agent_id]
        if since_ts is not None:
            sql += " AND asked_at >= ?"
            params.append(since_ts)
        if template_key is not None:
            sql += " AND template_key = ?"
            params.append(template_key)
        sql += " ORDER BY asked_at DESC, id DESC LIMIT ?"
        params.append(max(1, limit))
        with self._db.connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [UserQueryDigestRow.from_row(r) for r in rows]

    def count_digests(self, user_id: int, agent_id: str) -> int:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM user_query_digests WHERE user_id = ? AND agent_id = ?",
                (user_id, agent_id),
            ).fetchone()
        return int(row[0]) if row else 0

    def latest_digest_for_template(
        self,
        user_id: int,
        agent_id: str,
        template_key: str,
    ) -> UserQueryDigestRow | None:
        rows = self.list_digests(user_id, agent_id, template_key=template_key, limit=1)
        return rows[0] if rows else None

    def aggregate_templates(
        self,
        user_id: int,
        agent_id: str,
        *,
        since_ts: int,
    ) -> list[dict[str, Any]]:
        """Aggregate hit counts within [since_ts, +inf) for one (user_id, agent_id)."""
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT template_key, COUNT(*) AS hit_count, MAX(asked_at) AS last_asked_at "
                "FROM user_query_digests "
                "WHERE user_id = ? AND agent_id = ? AND asked_at >= ? "
                "GROUP BY template_key "
                "ORDER BY hit_count DESC, last_asked_at DESC",
                (user_id, agent_id, since_ts),
            ).fetchall()
        return [
            {
                "template_key": str(r["template_key"]),
                "hit_count": int(r["hit_count"]),
                "last_asked_at": int(r["last_asked_at"]),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Subscriptions
    # ------------------------------------------------------------------

    def get_subscription(
        self,
        user_id: int,
        agent_id: str,
        subscription_id: str,
    ) -> UserBriefSubscriptionRow | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM user_brief_subscriptions "
                "WHERE subscription_id = ? AND user_id = ? AND agent_id = ?",
                (subscription_id, user_id, agent_id),
            ).fetchone()
        return UserBriefSubscriptionRow.from_row(row) if row else None

    def get_subscription_by_id(self, subscription_id: str) -> UserBriefSubscriptionRow | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM user_brief_subscriptions WHERE subscription_id = ?",
                (subscription_id,),
            ).fetchone()
        return UserBriefSubscriptionRow.from_row(row) if row else None

    def get_subscription_by_template(
        self,
        user_id: int,
        agent_id: str,
        template_key: str,
    ) -> UserBriefSubscriptionRow | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM user_brief_subscriptions "
                "WHERE user_id = ? AND agent_id = ? AND template_key = ?",
                (user_id, agent_id, template_key),
            ).fetchone()
        return UserBriefSubscriptionRow.from_row(row) if row else None

    def list_subscriptions(
        self,
        user_id: int,
        agent_id: str,
        *,
        status: str | None = None,
        limit: int = 100,
    ) -> list[UserBriefSubscriptionRow]:
        sql = "SELECT * FROM user_brief_subscriptions WHERE user_id = ? AND agent_id = ?"
        params: list[object] = [user_id, agent_id]
        if status is not None:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY hit_count DESC, last_asked_at DESC, id DESC LIMIT ?"
        params.append(max(1, limit))
        with self._db.connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [UserBriefSubscriptionRow.from_row(r) for r in rows]

    def list_user_subscriptions(
        self,
        user_id: int,
        *,
        status: str | None = None,
        limit: int = 100,
    ) -> list[UserBriefSubscriptionRow]:
        sql = "SELECT * FROM user_brief_subscriptions WHERE user_id = ?"
        params: list[object] = [user_id]
        if status is not None:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY hit_count DESC, last_asked_at DESC, id DESC LIMIT ?"
        params.append(max(1, limit))
        with self._db.connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [UserBriefSubscriptionRow.from_row(r) for r in rows]

    def count_subscriptions(self, user_id: int, agent_id: str, *, status: str) -> int:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM user_brief_subscriptions "
                "WHERE user_id = ? AND agent_id = ? AND status = ?",
                (user_id, agent_id, status),
            ).fetchone()
        return int(row[0]) if row else 0

    def list_pending_suggestion_cards(self, *, limit: int = 200) -> list[UserBriefSubscriptionRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM user_brief_subscriptions "
                "WHERE status = 'suggested' AND suggestion_card_sent_at IS NULL "
                "ORDER BY hit_count DESC, suggested_at ASC, id ASC LIMIT ?",
                (max(1, limit),),
            ).fetchall()
        return [UserBriefSubscriptionRow.from_row(r) for r in rows]

    def user_sent_suggestion_card_since(self, user_id: int, since_ts: int) -> bool:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM user_brief_subscriptions "
                "WHERE user_id = ? AND suggestion_card_sent_at IS NOT NULL "
                "AND suggestion_card_sent_at >= ? LIMIT 1",
                (user_id, since_ts),
            ).fetchone()
        return row is not None

    def mark_suggestion_card_sent(
        self,
        *,
        subscription_id: str,
        sent_at: int | None = None,
    ) -> bool:
        ts = sent_at if sent_at is not None else now_ts()
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE user_brief_subscriptions SET suggestion_card_sent_at = ?, updated_at = ? "
                "WHERE subscription_id = ? AND suggestion_card_sent_at IS NULL",
                (ts, ts, subscription_id),
            )
        return int(cursor.rowcount or 0) > 0

    def claim_suggestion_card_send(
        self,
        *,
        subscription_id: str,
        user_id: int,
        day_start_ts: int,
        claimed_at: int | None = None,
    ) -> int | None:
        """Atomically reserve today's suggestion-card slot before Feishu send.

        Returns the claim timestamp when this process won the slot, else ``None``.
        """
        ts = claimed_at if claimed_at is not None else now_ts()
        with self._db.transaction() as conn:
            if self._db.dialect == "postgresql":
                conn.execute(
                    "SELECT subscription_id FROM user_brief_subscriptions "
                    "WHERE user_id = ? FOR UPDATE",
                    (user_id,),
                ).fetchall()
            already = conn.execute(
                "SELECT 1 FROM user_brief_subscriptions "
                "WHERE user_id = ? AND suggestion_card_sent_at IS NOT NULL "
                "AND suggestion_card_sent_at >= ? LIMIT 1",
                (user_id, day_start_ts),
            ).fetchone()
            if already is not None:
                return None
            cursor = conn.execute(
                "UPDATE user_brief_subscriptions SET suggestion_card_sent_at = ?, updated_at = ? "
                "WHERE subscription_id = ? AND user_id = ? AND status = 'suggested' "
                "AND suggestion_card_sent_at IS NULL",
                (ts, ts, subscription_id, user_id),
            )
        return ts if int(cursor.rowcount or 0) > 0 else None

    def release_suggestion_card_claim(
        self,
        *,
        subscription_id: str,
        claimed_at: int,
    ) -> bool:
        """Clear a failed send claim so a later tick may retry."""
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE user_brief_subscriptions SET suggestion_card_sent_at = NULL, updated_at = ? "
                "WHERE subscription_id = ? AND suggestion_card_sent_at = ?",
                (now_ts(), subscription_id, claimed_at),
            )
        return int(cursor.rowcount or 0) > 0

    def confirm_subscription_and_enable_brief(
        self,
        *,
        user_id: int,
        agent_id: str,
        subscription_id: str,
        enable_brief: bool = True,
    ) -> tuple[UserBriefSubscriptionRow, UserExpertPreferenceRow] | None:
        """Subscribe and enable daily brief in one transaction, keeping custom prefs."""
        ts = now_ts()
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM user_brief_subscriptions "
                "WHERE subscription_id = ? AND user_id = ? AND agent_id = ?",
                (subscription_id, user_id, agent_id),
            ).fetchone()
            if row is None:
                return None
            cursor = conn.execute(
                "UPDATE user_brief_subscriptions SET status = ?, confirmed_at = ?, "
                "updated_at = ? WHERE subscription_id = ? AND user_id = ? AND agent_id = ? "
                "AND status IN ('candidate', 'suggested')",
                ("subscribed", ts, ts, subscription_id, user_id, agent_id),
            )
            first_subscribe = int(cursor.rowcount or 0) > 0
            row = conn.execute(
                "SELECT * FROM user_brief_subscriptions "
                "WHERE subscription_id = ? AND user_id = ? AND agent_id = ?",
                (subscription_id, user_id, agent_id),
            ).fetchone()
            if row is None:
                return None
            status = str(row["status"])
            if status != "subscribed" or not first_subscribe or not enable_brief:
                pref_row = conn.execute(
                    "SELECT * FROM user_expert_preferences WHERE user_id = ? AND agent_id = ?",
                    (user_id, agent_id),
                ).fetchone()
                preference = (
                    UserExpertPreferenceRow.from_row(pref_row)
                    if pref_row is not None
                    else UserExpertPreferenceRow(user_id=user_id, agent_id=agent_id, preferences={})
                )
                latest = row
                return UserBriefSubscriptionRow.from_row(latest), preference
            pref_row = conn.execute(
                "SELECT * FROM user_expert_preferences WHERE user_id = ? AND agent_id = ?",
                (user_id, agent_id),
            ).fetchone()
            if pref_row is None:
                conn.execute(
                    "INSERT INTO user_expert_preferences("
                    "user_id, agent_id, preferences_json, daily_brief_enabled, push_time, "
                    "weekdays_only, only_on_anomaly, delivery_channel, user_edited, updated_at"
                    ") VALUES (?, ?, '{}', 1, '08:30', 1, 0, 'feishu', 0, ?)",
                    (user_id, agent_id, ts),
                )
            elif not bool(pref_row["daily_brief_enabled"]):
                conn.execute(
                    "UPDATE user_expert_preferences SET daily_brief_enabled = 1, updated_at = ? "
                    "WHERE user_id = ? AND agent_id = ?",
                    (ts, user_id, agent_id),
                )
            pref_row = conn.execute(
                "SELECT * FROM user_expert_preferences WHERE user_id = ? AND agent_id = ?",
                (user_id, agent_id),
            ).fetchone()
            latest = conn.execute(
                "SELECT * FROM user_brief_subscriptions "
                "WHERE subscription_id = ? AND user_id = ? AND agent_id = ?",
                (subscription_id, user_id, agent_id),
            ).fetchone()
        if latest is None or pref_row is None:
            return None
        return UserBriefSubscriptionRow.from_row(latest), UserExpertPreferenceRow.from_row(pref_row)

    def transition_subscription_status(
        self,
        *,
        user_id: int,
        agent_id: str,
        subscription_id: str,
        from_status: str,
        to_status: str,
    ) -> UserBriefSubscriptionRow | None:
        """Atomically move ``from_status`` → ``to_status``; return the latest row."""
        if to_status not in VALID_SUBSCRIPTION_STATUSES:
            raise ValueError(f"invalid subscription status: {to_status!r}")
        ts = now_ts()
        confirmed_at = ts if to_status == "subscribed" else None
        with self._db.transaction() as conn:
            if confirmed_at is None:
                conn.execute(
                    "UPDATE user_brief_subscriptions SET status = ?, updated_at = ? "
                    "WHERE subscription_id = ? AND user_id = ? AND agent_id = ? AND status = ?",
                    (to_status, ts, subscription_id, user_id, agent_id, from_status),
                )
            else:
                conn.execute(
                    "UPDATE user_brief_subscriptions SET status = ?, confirmed_at = ?, updated_at = ? "
                    "WHERE subscription_id = ? AND user_id = ? AND agent_id = ? AND status = ?",
                    (to_status, confirmed_at, ts, subscription_id, user_id, agent_id, from_status),
                )
        return self.get_subscription(user_id, agent_id, subscription_id)

    def upsert_observed_subscription(
        self,
        *,
        user_id: int,
        agent_id: str,
        template_key: str,
        template_title: str,
        canonical_prompt: str,
        tool_blueprint: list[dict[str, Any]],
        hit_count: int,
        last_asked_at: int,
        promote_to_suggested: bool,
    ) -> UserBriefSubscriptionRow:
        """Atomically insert or update an observed template, preserving subscribed/dismissed choices."""
        ts = now_ts()
        incoming_status = "suggested" if promote_to_suggested else "candidate"
        suggested_at = ts if incoming_status == "suggested" else None
        blueprint_json = json.dumps(tool_blueprint, ensure_ascii=False)
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO user_brief_subscriptions("
                "subscription_id, user_id, agent_id, template_key, template_title, "
                "canonical_prompt, tool_blueprint_json, hit_count, last_asked_at, "
                "status, suggested_at, confirmed_at, last_pushed_at, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?) "
                "ON CONFLICT(user_id, agent_id, template_key) DO UPDATE SET "
                "template_title = CASE "
                "  WHEN user_brief_subscriptions.status = 'subscribed' "
                "  THEN user_brief_subscriptions.template_title "
                "  ELSE excluded.template_title END, "
                "canonical_prompt = CASE "
                "  WHEN user_brief_subscriptions.status = 'subscribed' "
                "  THEN user_brief_subscriptions.canonical_prompt "
                "  ELSE excluded.canonical_prompt END, "
                "tool_blueprint_json = CASE "
                "  WHEN excluded.tool_blueprint_json <> '[]' "
                "  THEN excluded.tool_blueprint_json "
                "  ELSE user_brief_subscriptions.tool_blueprint_json END, "
                "hit_count = excluded.hit_count, "
                "last_asked_at = CASE "
                "  WHEN excluded.last_asked_at > user_brief_subscriptions.last_asked_at "
                "  THEN excluded.last_asked_at "
                "  ELSE user_brief_subscriptions.last_asked_at END, "
                "status = CASE "
                "  WHEN user_brief_subscriptions.status = 'candidate' "
                "       AND excluded.status = 'suggested' "
                "  THEN 'suggested' "
                "  ELSE user_brief_subscriptions.status END, "
                "suggested_at = CASE "
                "  WHEN user_brief_subscriptions.status = 'candidate' "
                "       AND excluded.status = 'suggested' "
                "  THEN excluded.suggested_at "
                "  ELSE user_brief_subscriptions.suggested_at END, "
                "updated_at = excluded.updated_at",
                (
                    new_ulid(),
                    user_id,
                    agent_id,
                    template_key,
                    template_title,
                    canonical_prompt,
                    blueprint_json,
                    hit_count,
                    last_asked_at,
                    incoming_status,
                    suggested_at,
                    ts,
                    ts,
                ),
            )
        row = self.get_subscription_by_template(user_id, agent_id, template_key)
        assert row is not None
        return row

    def create_manual_subscription(
        self,
        *,
        user_id: int,
        agent_id: str,
        template_key: str,
        template_title: str,
        canonical_prompt: str,
        tool_blueprint: list[dict[str, Any]] | None = None,
    ) -> UserBriefSubscriptionRow:
        ts = now_ts()
        existing = self.get_subscription_by_template(user_id, agent_id, template_key)
        blueprint_json = json.dumps(tool_blueprint or [], ensure_ascii=False)
        if existing is not None:
            with self._db.transaction() as conn:
                conn.execute(
                    "UPDATE user_brief_subscriptions SET "
                    "template_title = ?, canonical_prompt = ?, tool_blueprint_json = ?, "
                    "status = 'subscribed', confirmed_at = ?, updated_at = ? "
                    "WHERE subscription_id = ? AND user_id = ? AND agent_id = ?",
                    (
                        template_title,
                        canonical_prompt,
                        blueprint_json
                        if tool_blueprint is not None
                        else json.dumps(existing.tool_blueprint, ensure_ascii=False),
                        ts,
                        ts,
                        existing.subscription_id,
                        user_id,
                        agent_id,
                    ),
                )
            row = self.get_subscription(user_id, agent_id, existing.subscription_id)
            assert row is not None
            return row

        sub_id = new_ulid()
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO user_brief_subscriptions("
                "subscription_id, user_id, agent_id, template_key, template_title, "
                "canonical_prompt, tool_blueprint_json, hit_count, last_asked_at, "
                "status, suggested_at, confirmed_at, last_pushed_at, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, 'subscribed', NULL, ?, NULL, ?, ?)",
                (
                    sub_id,
                    user_id,
                    agent_id,
                    template_key,
                    template_title,
                    canonical_prompt,
                    blueprint_json,
                    ts,
                    ts,
                    ts,
                    ts,
                ),
            )
        row = self.get_subscription(user_id, agent_id, sub_id)
        assert row is not None
        return row

    def set_subscription_status(
        self,
        *,
        user_id: int,
        agent_id: str,
        subscription_id: str,
        status: str,
    ) -> UserBriefSubscriptionRow | None:
        if status not in VALID_SUBSCRIPTION_STATUSES:
            raise ValueError(f"invalid subscription status: {status!r}")
        existing = self.get_subscription(user_id, agent_id, subscription_id)
        if existing is None:
            return None
        ts = now_ts()
        confirmed_at = ts if status == "subscribed" else existing.confirmed_at
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE user_brief_subscriptions SET status = ?, confirmed_at = ?, updated_at = ? "
                "WHERE subscription_id = ? AND user_id = ? AND agent_id = ?",
                (status, confirmed_at, ts, subscription_id, user_id, agent_id),
            )
        return self.get_subscription(user_id, agent_id, subscription_id)

    def delete_subscription(
        self,
        *,
        user_id: int,
        agent_id: str,
        subscription_id: str,
    ) -> bool:
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM user_brief_subscriptions "
                "WHERE subscription_id = ? AND user_id = ? AND agent_id = ?",
                (subscription_id, user_id, agent_id),
            )
        return int(cursor.rowcount or 0) > 0

    def mark_subscriptions_pushed(
        self,
        *,
        user_id: int,
        agent_id: str,
        subscription_ids: list[str],
        pushed_at: int | None = None,
    ) -> None:
        if not subscription_ids:
            return
        ts = pushed_at if pushed_at is not None else now_ts()
        placeholders = ",".join("?" for _ in subscription_ids)
        with self._db.transaction() as conn:
            conn.execute(
                f"UPDATE user_brief_subscriptions SET last_pushed_at = ?, updated_at = ? "
                f"WHERE user_id = ? AND agent_id = ? AND subscription_id IN ({placeholders})",
                (ts, ts, user_id, agent_id, *subscription_ids),
            )

    # ------------------------------------------------------------------
    # Daily push idempotency logs
    # ------------------------------------------------------------------

    def get_push_log(
        self,
        user_id: int,
        agent_id: str,
        biz_date: str,
    ) -> UserBriefPushLogRow | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM user_brief_push_logs "
                "WHERE user_id = ? AND agent_id = ? AND biz_date = ?",
                (user_id, agent_id, biz_date),
            ).fetchone()
        return UserBriefPushLogRow.from_row(row) if row else None

    def latest_push_log(self, user_id: int, agent_id: str) -> UserBriefPushLogRow | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM user_brief_push_logs "
                "WHERE user_id = ? AND agent_id = ? "
                "ORDER BY biz_date DESC, id DESC LIMIT 1",
                (user_id, agent_id),
            ).fetchone()
        return UserBriefPushLogRow.from_row(row) if row else None

    def claim_push_slot(
        self,
        *,
        user_id: int,
        agent_id: str,
        biz_date: str,
        delivery_channel: str = "",
        session_key: str = "",
        lease_seconds: int = 600,
    ) -> str | None:
        """Atomically claim an exclusive ``running`` slot for `(user_id, agent_id, biz_date)`.

        Reclaims stale ``running`` rows older than ``lease_seconds``. Returns ``push_id``
        when claimed, or ``None`` if already pushed/skipped/actively running.
        """
        ts = now_ts()
        stale_before = ts - max(30, lease_seconds)
        push_id = new_ulid()
        with self._db.transaction() as conn:
            conn.execute(
                "DELETE FROM user_brief_push_logs "
                "WHERE user_id = ? AND agent_id = ? AND biz_date = ? "
                "AND status = 'running' AND created_at < ?",
                (user_id, agent_id, biz_date, stale_before),
            )
            cursor = conn.execute(
                "INSERT INTO user_brief_push_logs("
                "push_id, user_id, agent_id, biz_date, status, "
                "delivery_channel, session_key, summary_preview, created_at"
                ") VALUES (?, ?, ?, ?, 'running', ?, ?, '', ?) "
                "ON CONFLICT(user_id, agent_id, biz_date) DO NOTHING",
                (
                    push_id,
                    user_id,
                    agent_id,
                    biz_date,
                    delivery_channel,
                    session_key,
                    ts,
                ),
            )
        return push_id if int(cursor.rowcount or 0) > 0 else None

    def finalize_push_slot(
        self,
        *,
        push_id: str,
        status: str,
        delivery_channel: str = "",
        session_key: str = "",
        summary_preview: str = "",
    ) -> bool:
        """Transition a claimed ``running`` slot to ``pushed`` or ``skipped_no_anomaly``."""
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE user_brief_push_logs SET "
                "status = ?, delivery_channel = ?, session_key = ?, summary_preview = ? "
                "WHERE push_id = ? AND status = 'running'",
                (status, delivery_channel, session_key, summary_preview[:500], push_id),
            )
        return int(cursor.rowcount or 0) > 0

    def release_push_slot(self, push_id: str) -> bool:
        """Release a ``running`` slot after a transient error so a later tick may retry."""
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM user_brief_push_logs WHERE push_id = ? AND status = 'running'",
                (push_id,),
            )
        return int(cursor.rowcount or 0) > 0

    def record_push_log(
        self,
        *,
        user_id: int,
        agent_id: str,
        biz_date: str,
        status: str,
        delivery_channel: str = "",
        session_key: str = "",
        summary_preview: str = "",
    ) -> bool:
        """Record one daily brief push outcome idempotently by (user_id, agent_id, biz_date)."""
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO user_brief_push_logs("
                "push_id, user_id, agent_id, biz_date, status, "
                "delivery_channel, session_key, summary_preview, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id, agent_id, biz_date) DO NOTHING",
                (
                    new_ulid(),
                    user_id,
                    agent_id,
                    biz_date,
                    status,
                    delivery_channel,
                    session_key,
                    summary_preview[:500],
                    now_ts(),
                ),
            )
        return int(cursor.rowcount or 0) > 0
