"""Persistence and atomic reservation for a personal Feishu onboarding."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from octop.infra.db.repos._base import DbRow

if TYPE_CHECKING:
    from octop.infra.db.pool import DatabasePool


class ProactiveOnboardingRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def get(self, authority: str, subject: str) -> DbRow | None:
        return self._find("authority = ? AND subject = ?", authority, subject)

    def by_user(self, user_id: int) -> DbRow | None:
        return self._find("user_id = ?", user_id)

    def by_channel(self, channel_id: str) -> DbRow | None:
        return self._find("channel_id = ?", channel_id)

    def by_connector(self, connector_id: str) -> DbRow | None:
        return self._find("connector_id = ?", connector_id)

    def by_app(self, app_id: str) -> DbRow | None:
        return self._find("app_id = ?", app_id)

    def _find(self, where: str, *args: str | int) -> DbRow | None:
        with self._db.connect() as conn:
            row = conn.execute(f"SELECT * FROM proactive_onboarding WHERE {where}", args).fetchone()
            return dict(row) if row is not None else None

    def create(self, authority: str, subject: str, user_id: int, push_time: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO proactive_onboarding (authority, subject, user_id, push_time) "
                "VALUES (?, ?, ?, ?) ON CONFLICT (authority, subject) DO NOTHING",
                (authority, subject, user_id, push_time),
            )

    def reserve_binding(
        self,
        user_id: int,
        *,
        app_id: str,
        hub_id: str,
        channel_id: str,
        connector_id: str,
        tenant_key: str,
        union_id: str,
    ) -> bool:
        with self._db.transaction() as conn:
            return bool(
                conn.execute(
                    """UPDATE proactive_onboarding SET app_id=?, hub_agent_id=?, channel_id=?,
                   connector_id=?, credential_ref=?, tenant_key=?, union_id=?
                   WHERE user_id=? AND app_id IS NULL""",
                    (
                        app_id,
                        hub_id,
                        channel_id,
                        connector_id,
                        connector_id,
                        tenant_key,
                        union_id,
                        user_id,
                    ),
                ).rowcount
                == 1
            )

    def channel_bound(self, user_id: int) -> None:
        self._execute(
            "UPDATE proactive_onboarding SET status='channel_bound' "
            "WHERE user_id=? AND status IN ('not_started', 'already_onboarded_local')",
            user_id,
        )

    def mark_connected(self, channel_id: str, when: int) -> None:
        self._execute(
            "UPDATE proactive_onboarding SET ws_verified_at=COALESCE(ws_verified_at, ?) "
            "WHERE channel_id=?",
            when,
            channel_id,
        )

    def mark_dm(
        self, channel_id: str, open_id: str, when: int, *, tenant_key: str, union_id: str
    ) -> None:
        self._execute(
            """UPDATE proactive_onboarding SET status='events_verified',
               ws_verified_at=COALESCE(ws_verified_at, ?), dm_verified_at=?, open_id=?,
               tenant_key=?, union_id=?
               WHERE channel_id=? AND status='channel_bound'
                 AND (tenant_key='' OR tenant_key=?) AND (union_id='' OR union_id=?)""",
            when,
            when,
            open_id,
            tenant_key,
            union_id,
            channel_id,
            tenant_key,
            union_id,
        )

    def mark_oauth_ready(self, user_id: int, delivery_key: str, action: str) -> None:
        self._execute(
            """UPDATE proactive_onboarding SET status='oauth_ready',
               welcome_delivery_key=?, welcome_action=? WHERE user_id=? AND status='events_verified'""",
            delivery_key,
            action,
            user_id,
        )

    def claim_welcome(self, user_id: int, when: int) -> bool:
        return self._execute(
            """UPDATE proactive_onboarding SET welcome_claimed_at=?
               WHERE user_id=? AND status='oauth_ready' AND welcome_claimed_at IS NULL""",
            when,
            user_id,
        )

    def reset_local_dm(self, channel_id: str) -> None:
        self._execute(
            """UPDATE proactive_onboarding SET status='channel_bound', dm_verified_at=NULL,
               open_id='', tenant_key='', union_id=''
               WHERE channel_id=? AND status='events_verified'""",
            channel_id,
        )

    def mark_welcome_sent(self, user_id: int, message_id: str) -> None:
        self._execute(
            """UPDATE proactive_onboarding SET welcome_message_id=?
               WHERE user_id=? AND status='oauth_ready' AND welcome_claimed_at IS NOT NULL""",
            message_id,
            user_id,
        )

    def confirm_welcome(self, channel_id: str, action: str, message_id: str, when: int) -> bool:
        return self._execute(
            """UPDATE proactive_onboarding SET status='ready', enabled=1, card_verified_at=?
               WHERE channel_id=? AND welcome_action=? AND welcome_message_id=?
               AND status='oauth_ready'""",
            when,
            channel_id,
            action,
            message_id,
        )

    def set_paused(self, user_id: int, *, pause: bool, legacy: bool = False) -> None:
        active, inactive = ("not_started" if legacy else "ready"), "paused"
        self._execute(
            "UPDATE proactive_onboarding SET status=?, enabled=? WHERE user_id=? AND status=?",
            inactive if pause else active,
            int(not pause and not legacy),
            user_id,
            active if pause else inactive,
        )

    def set_reminder(self, user_id: int, *, until: int | None, dismissed: bool) -> None:
        self._execute(
            "UPDATE proactive_onboarding SET snoozed_until=?, dismissed=? WHERE user_id=?",
            until,
            int(dismissed),
            user_id,
        )

    def _execute(self, sql: str, *args: Any) -> bool:
        with self._db.transaction() as conn:
            return bool(conn.execute(sql, args).rowcount == 1)
