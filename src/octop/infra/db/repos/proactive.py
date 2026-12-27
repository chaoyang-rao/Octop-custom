"""SQL persistence and atomic claims for proactive delivery and feedback."""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from octop.infra.db.repos._base import DbRow, now_ts
from octop.infra.utils.ulid import new_ulid

if TYPE_CHECKING:
    from octop.infra.db.pool import DatabasePool

_SEVEN_DAYS = 7 * 86400
_ACTION_RULES = {
    "proactive_mute_category": ("mute_category", "category"),
    "proactive_mute_source": ("mute_source", "source_id"),
    "proactive_accept_source": ("accept_source", "fingerprint"),
}
_ACTIONS = ("proactive_expand", "proactive_done", *_ACTION_RULES)
_MEMORY_ACTIONS = ("proactive_memory_keep", "proactive_memory_disable")
_WEEKLY_SCENARIOS = frozenset({"O1", "O2", "O4", "O5", "E4"})


def _row(row: Any) -> DbRow | None:
    return dict(row) if row is not None else None


def public_evidence(raw: str) -> dict[str, Any]:
    parsed = json.loads(raw)
    return {
        key: value
        for key, value in parsed.items()
        if key not in ("memory_ids", "confirmable_memory_ids", "send_until")
    }


def _is_allowed(finding: DbRow, rules: Mapping[tuple[str, str], object]) -> bool:
    return (
        finding["status"] in ("active", "expanded")
        and not rules.get(("mute_category", finding["category"]))
        and not rules.get(("mute_source", finding["source_id"]))
        and not (
            finding["scenario_code"] == "E3"
            and rules.get(("accept_source", finding["fingerprint"]))
        )
    )


def _was_delivered(finding: DbRow, delivered: Mapping[str, str]) -> bool:
    previous = delivered.get(finding["fingerprint"])
    return previous is not None and finding["priority"] >= previous


class ProactiveRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def owns_hub(self, user_id: int, hub_agent_id: str) -> bool:
        with self._db.connect() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM agents WHERE user_id=? AND agent_id=?",
                    (user_id, hub_agent_id),
                ).fetchone()
                is not None
            )

    @contextmanager
    def _locked(self, user_id: int) -> Iterator[Any]:
        with self._db.transaction() as conn:
            # SQLite takes the write lock at BEGIN IMMEDIATE. On PostgreSQL a user row
            # is the common mutex for budgets, run claims, and card actions across nodes.
            if self._db.dialect == "postgresql":
                conn.execute("SELECT id FROM users WHERE id = ? FOR UPDATE", (user_id,)).fetchone()
            yield conn

    @staticmethod
    def _rules(conn: Any, scope: tuple[int, str]) -> dict[tuple[str, str], object]:
        return {
            (row["kind"], row["target"]): json.loads(row["value_json"])
            for row in conn.execute(
                "SELECT kind, target, value_json FROM proactive_rules WHERE user_id=? AND hub_agent_id=?",
                scope,
            ).fetchall()
        }

    def get_rule_values(self, user_id: int, hub_agent_id: str) -> dict[tuple[str, str], object]:
        with self._db.connect() as conn:
            return self._rules(conn, (user_id, hub_agent_id))

    def list_rules(
        self, user_id: int, hub_agent_id: str, *, active_only: bool = True
    ) -> list[DbRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                """SELECT rule_id,user_id,hub_agent_id,kind,target,value_json,updated_at
                   FROM proactive_rules WHERE user_id=? AND hub_agent_id=?
                   AND kind IN ('mute_category','mute_source','accept_source')
                   ORDER BY updated_at DESC,rule_id""",
                (user_id, hub_agent_id),
            ).fetchall()
        result: list[DbRow] = []
        for row in rows:
            record = dict(row)
            record["active"] = bool(json.loads(record.pop("value_json")))
            if record["active"] or not active_only:
                result.append(record)
        return result

    def restore_rule(self, user_id: int, hub_agent_id: str, rule_id: str) -> bool:
        now = now_ts()
        with self._locked(user_id) as conn:
            rule = conn.execute(
                """SELECT * FROM proactive_rules WHERE user_id=? AND hub_agent_id=? AND rule_id=?
                   AND kind IN ('mute_category','mute_source','accept_source')""",
                (user_id, hub_agent_id, rule_id),
            ).fetchone()
            if rule is None:
                return False
            if not json.loads(rule["value_json"]):
                return True
            conn.execute(
                """UPDATE proactive_rules SET value_json='false',revision=revision+1,updated_at=?
                   WHERE user_id=? AND hub_agent_id=? AND rule_id=?""",
                (now, user_id, hub_agent_id, rule_id),
            )
            fields = {
                "mute_category": ("category", "muted_category"),
                "mute_source": ("source_id", "muted_source"),
            }
            field = fields.get(rule["kind"])
            if field is not None:
                column, status = field
                conn.execute(
                    f"""UPDATE proactive_findings SET status='active',revision=revision+1
                        WHERE user_id=? AND hub_agent_id=? AND {column}=? AND status=?""",
                    (user_id, hub_agent_id, rule["target"], status),
                )
            return True

    def list_findings(
        self, user_id: int, hub_agent_id: str, *, status: str | None = None, limit: int = 50
    ) -> list[DbRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                """SELECT finding_id,user_id,hub_agent_id,scenario_code,category,priority,
                          source_id,source_name,title,summary,draft_markdown,evidence_meta,
                          fingerprint,status,helpful_at,created_at,updated_at
                   FROM proactive_findings WHERE user_id=? AND hub_agent_id=?
                   AND (status=? OR ?=1)
                   ORDER BY updated_at DESC,finding_id LIMIT ?""",
                (user_id, hub_agent_id, status, int(status is None), max(0, min(limit, 200))),
            ).fetchall()
        findings: list[DbRow] = []
        for row in rows:
            finding = dict(row)
            finding["evidence_meta"] = public_evidence(finding["evidence_meta"])
            findings.append(finding)
        return findings

    @staticmethod
    def _set_rule(
        conn: Any, scope: tuple[int, str], kind: str, target: str, value: object, now: int
    ) -> None:
        conn.execute(
            """INSERT INTO proactive_rules
                 (rule_id,user_id,hub_agent_id,kind,target,value_json,updated_at)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT (user_id,hub_agent_id,kind,target) DO UPDATE SET
                 value_json=excluded.value_json, updated_at=excluded.updated_at,
                 revision=proactive_rules.revision+1""",
            (new_ulid(), *scope, kind, target, json.dumps(value, allow_nan=False), now),
        )

    def set_rule(
        self, user_id: int, hub_agent_id: str, kind: str, target: str, value: object, *, now: int
    ) -> None:
        with self._locked(user_id) as conn:
            self._set_rule(conn, (user_id, hub_agent_id), kind, target, value, now)

    def upsert_finding(self, finding: Mapping[str, object]) -> DbRow:
        # Only internal producers write this fixed column set.
        columns = (
            "finding_id",
            "user_id",
            "hub_agent_id",
            "loop_id",
            "scenario_code",
            "category",
            "priority",
            "source_id",
            "source_name",
            "title",
            "summary",
            "draft_markdown",
            "evidence_meta",
            "confidence",
            "impact",
            "valid_until",
            "fingerprint",
            "created_at",
            "updated_at",
        )
        refreshed = (
            "priority",
            "source_name",
            "title",
            "summary",
            "draft_markdown",
            "evidence_meta",
            "confidence",
            "impact",
            "valid_until",
            "updated_at",
        )
        assignments = ", ".join(f"{name}=excluded.{name}" for name in refreshed)
        with self._locked(int(str(finding["user_id"]))) as conn:
            row = conn.execute(
                f"""INSERT INTO proactive_findings ({", ".join(columns)})
                    VALUES ({", ".join("?" for _ in columns)})
                    ON CONFLICT (user_id,hub_agent_id,fingerprint) DO UPDATE SET
                      {assignments},
                      status=CASE WHEN proactive_findings.updated_at <= excluded.updated_at-?
                                  THEN 'active' ELSE proactive_findings.status END,
                      helpful_at=CASE WHEN proactive_findings.updated_at <= excluded.updated_at-?
                                      THEN NULL ELSE proactive_findings.helpful_at END,
                      revision=proactive_findings.revision + CASE
                        WHEN proactive_findings.updated_at <= excluded.updated_at-?
                             OR proactive_findings.priority <> excluded.priority THEN 1 ELSE 0 END
                    WHERE excluded.updated_at >= proactive_findings.updated_at
                    RETURNING *""",
                (*[finding[column] for column in columns], _SEVEN_DAYS, _SEVEN_DAYS, _SEVEN_DAYS),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT * FROM proactive_findings WHERE user_id=? AND hub_agent_id=? AND fingerprint=?",
                    (finding["user_id"], finding["hub_agent_id"], finding["fingerprint"]),
                ).fetchone()
            return dict(row)

    def invalidate_source_findings(
        self, user_id: int, hub_agent_id: str, source_id: str, scenario_code: str, *, now: int
    ) -> None:
        with self._locked(user_id) as conn:
            conn.execute(
                """UPDATE proactive_findings SET valid_until=?,revision=revision+1
                   WHERE user_id=? AND hub_agent_id=? AND source_id=? AND scenario_code=?
                   AND valid_until>? AND updated_at<=?""",
                (now, user_id, hub_agent_id, source_id, scenario_code, now, now),
            )

    @staticmethod
    def _active_findings(conn: Any, scope: tuple[int, str], now: int) -> list[DbRow]:
        return [
            dict(row)
            for row in conn.execute(
                """SELECT * FROM proactive_findings WHERE user_id=? AND hub_agent_id=?
                   AND status IN ('active','expanded') AND valid_until>?
                   ORDER BY priority, impact DESC, confidence DESC, updated_at DESC, finding_id""",
                (*scope, now),
            ).fetchall()
        ]

    @staticmethod
    def _delivery_state(
        conn: Any, user_id: int, biz_date: str, now: int
    ) -> tuple[dict[str, str], list[DbRow]]:
        delivered: dict[str, str] = {}
        today: list[DbRow] = []
        for row in conn.execute(
            """SELECT * FROM proactive_deliveries WHERE user_id=?
               AND status<>'failed' AND (created_at>? OR biz_date=?)""",
            (user_id, now - _SEVEN_DAYS, biz_date),
        ).fetchall():
            if row["biz_date"] == biz_date:
                today.append(dict(row))
            if row["created_at"] > now - _SEVEN_DAYS:
                for fingerprint, priority in json.loads(row["fingerprints_json"]).items():
                    delivered[fingerprint] = min(delivered.get(fingerprint, priority), priority)
        return delivered, today

    def list_pending_findings(
        self, user_id: int, hub_agent_id: str, *, biz_date: str, now: int
    ) -> list[DbRow]:
        scope = (user_id, hub_agent_id)
        with self._db.connect() as conn:
            rules = self._rules(conn, scope)
            delivered, _ = self._delivery_state(conn, user_id, biz_date, now)
            return [
                row
                for row in self._active_findings(conn, scope, now)
                if _is_allowed(row, rules) and not _was_delivered(row, delivered)
            ]

    def reserve_delivery(
        self,
        user_id: int,
        hub_agent_id: str,
        *,
        kind: str,
        delivery_key: str,
        biz_date: str,
        finding_ids: Sequence[str],
        now: int,
        standalone_fingerprint: str | None = None,
        loop_last_user_at: int | None = None,
    ) -> str | None:
        """Reserve one physical card before I/O, including its embedded findings.

        Only a definitively unsent card can release its reservation. Keep the
        reservation after an ambiguous transport failure to avoid double sends.
        """
        if not delivery_key.strip() or not (finding_ids or standalone_fingerprint):
            return None
        scope = (user_id, hub_agent_id)
        with self._locked(user_id) as conn:
            delivered, today = self._delivery_state(conn, user_id, biz_date, now)
            if len(today) >= 8:
                return None
            rules = self._rules(conn, scope)
            pending = {
                row["finding_id"]: row
                for row in self._active_findings(conn, scope, now)
                if _is_allowed(row, rules) and not _was_delivered(row, delivered)
            }
            selected = [pending.get(finding_id) for finding_id in dict.fromkeys(finding_ids)]
            if any(row is None for row in selected):
                return None
            findings = [row for row in selected if row is not None]
            priority = min((row["priority"] for row in findings), default="P3")
            p0_today = sum(
                list(json.loads(row["fingerprints_json"]).values()).count("P0") for row in today
            )
            selected_p0 = sum(row["priority"] == "P0" for row in findings)
            if selected_p0 and p0_today + selected_p0 > 3:
                return None
            loop_id = None
            if kind == "c7":
                p0_waiting = sum(row["priority"] == "P0" for row in pending.values())
                reserved_for_p0 = min(p0_waiting, max(0, 3 - p0_today))
                if (
                    len(findings) != 1
                    or findings[0]["scenario_code"] != "C7"
                    or sum(row["kind"] == "c7" for row in today) >= 2
                    or len(today) + reserved_for_p0 >= 8
                ):
                    return None
                loop_id = findings[0]["loop_id"]
                loop = conn.execute(
                    """SELECT 1 FROM proactive_open_loops WHERE user_id=? AND hub_agent_id=?
                       AND loop_id=? AND biz_date=? AND status='open' AND followup_count=0
                       AND last_user_at=? AND next_check_at<=?""",
                    (*scope, loop_id, biz_date, loop_last_user_at, now),
                ).fetchone()
                if loop is None:
                    return None
            elif any(row["scenario_code"] == "C7" for row in findings):
                return None
            weekly_category = None
            if any(row["scenario_code"] in _WEEKLY_SCENARIOS for row in findings):
                if kind != "weekly" or len(findings) != 1:
                    return None
                weekly_category = findings[0]["category"]
                if any(row["weekly_category"] == weekly_category for row in today):
                    return None
            fingerprints = {row["fingerprint"]: row["priority"] for row in findings}
            if standalone_fingerprint:
                if standalone_fingerprint in delivered:
                    return None
                fingerprints.setdefault(standalone_fingerprint, "P3")
            delivery_id = new_ulid()
            inserted = conn.execute(
                """INSERT INTO proactive_deliveries
                   (delivery_id,user_id,hub_agent_id,delivery_key,biz_date,kind,priority,
                    fingerprints_json,status,created_at,weekly_category)
                   VALUES (?,?,?,?,?,?,?,?,'reserved',?,?)
                   ON CONFLICT(user_id,hub_agent_id,delivery_key) DO UPDATE SET
                     delivery_id=excluded.delivery_id, priority=excluded.priority,
                     fingerprints_json=excluded.fingerprints_json,status='reserved',
                     created_at=excluded.created_at,weekly_category=excluded.weekly_category
                   WHERE proactive_deliveries.status='failed' RETURNING delivery_id""",
                (
                    delivery_id,
                    *scope,
                    delivery_key,
                    biz_date,
                    kind,
                    priority,
                    json.dumps(fingerprints),
                    now,
                    weekly_category,
                ),
            ).fetchone()
            if inserted is None:
                return None
            if loop_id is not None:
                conn.execute(
                    """UPDATE proactive_open_loops SET status='followed_up',followup_count=1,updated_at=?
                       WHERE user_id=? AND hub_agent_id=? AND loop_id=?""",
                    (now, *scope, loop_id),
                )
            return delivery_id

    def settle_delivery(
        self,
        user_id: int,
        hub_agent_id: str,
        delivery_id: str,
        *,
        sent: bool,
        base_fingerprint: str | None = None,
        loop_id: str | None = None,
    ) -> bool:
        scope = (user_id, hub_agent_id)
        with self._locked(user_id) as conn:
            result = conn.execute(
                """UPDATE proactive_deliveries SET status=?,
                     fingerprints_json=COALESCE(?,fingerprints_json),
                     priority=CASE WHEN ?='' THEN priority ELSE 'P3' END
                   WHERE user_id=? AND hub_agent_id=? AND delivery_id=? AND status='reserved'
                   RETURNING delivery_id""",
                (
                    "sent" if sent else "failed",
                    json.dumps({base_fingerprint: "P3"}) if base_fingerprint else None,
                    base_fingerprint or "",
                    *scope,
                    delivery_id,
                ),
            ).fetchone()
            if result is not None and not sent and loop_id is not None:
                conn.execute(
                    """UPDATE proactive_open_loops SET status='open',followup_count=0
                       WHERE user_id=? AND hub_agent_id=? AND loop_id=? AND status='followed_up'""",
                    (*scope, loop_id),
                )
            return result is not None

    def claim_run(
        self, user_id: int, hub_agent_id: str, slot_key: str, *, now: int, lease_seconds: int
    ) -> str | None:
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        run_id = new_ulid()
        with self._locked(user_id) as conn:
            row = conn.execute(
                """INSERT INTO proactive_runs
                   (run_id,user_id,hub_agent_id,slot_key,status,lease_until,created_at,updated_at)
                   VALUES (?,?,?,?,'running',?,?,?)
                   ON CONFLICT(user_id,hub_agent_id,slot_key) DO UPDATE SET
                     run_id=excluded.run_id,status='running',lease_until=excluded.lease_until,
                     updated_at=excluded.updated_at
                   WHERE proactive_runs.status='failed' OR
                         (proactive_runs.status='running' AND proactive_runs.lease_until<=excluded.updated_at)
                   RETURNING run_id""",
                (run_id, user_id, hub_agent_id, slot_key, now + lease_seconds, now, now),
            ).fetchone()
            return run_id if row is not None else None

    def finish_run(
        self, user_id: int, hub_agent_id: str, run_id: str, *, now: int, succeeded: bool
    ) -> bool:
        with self._locked(user_id) as conn:
            row = conn.execute(
                """UPDATE proactive_runs SET status=?,updated_at=? WHERE user_id=? AND hub_agent_id=?
                   AND run_id=? AND status='running' AND lease_until>? RETURNING run_id""",
                ("done" if succeeded else "failed", now, user_id, hub_agent_id, run_id, now),
            ).fetchone()
            return row is not None

    def upsert_open_loop(self, loop: Mapping[str, object]) -> DbRow | None:
        columns = (
            "loop_id",
            "user_id",
            "hub_agent_id",
            "session_id",
            "message_id",
            "biz_date",
            "topic_fingerprint",
            "domain",
            "intent_summary",
            "draft_markdown",
            "evidence_ref",
            "draft_valid_until",
            "last_user_at",
            "due_at",
            "next_check_at",
            "created_at",
            "updated_at",
        )
        refreshed = columns[3:5] + columns[7:15] + ("updated_at",)
        assignments = ", ".join(f"{name}=excluded.{name}" for name in refreshed)
        with self._locked(int(str(loop["user_id"]))) as conn:
            return _row(
                conn.execute(
                    f"""INSERT INTO proactive_open_loops ({", ".join(columns)})
                    VALUES ({", ".join("?" for _ in columns)})
                    ON CONFLICT (user_id,hub_agent_id,biz_date,topic_fingerprint) DO UPDATE SET
                      {assignments}
                    WHERE proactive_open_loops.status='open'
                      AND excluded.last_user_at>=proactive_open_loops.last_user_at
                      AND excluded.updated_at>=proactive_open_loops.updated_at
                    RETURNING *""",
                    tuple(loop[column] for column in columns),
                ).fetchone()
            )

    def list_open_loops(self, user_id: int, hub_agent_id: str, *, biz_date: str) -> list[DbRow]:
        with self._db.connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    """SELECT * FROM proactive_open_loops WHERE user_id=? AND hub_agent_id=?
                       AND biz_date<=? AND status IN ('open','followed_up')
                       ORDER BY next_check_at, created_at, loop_id""",
                    (user_id, hub_agent_id, biz_date),
                ).fetchall()
            ]

    def close_open_loop(
        self,
        user_id: int,
        hub_agent_id: str,
        loop_id: str,
        *,
        now: int,
        dismissed: bool = False,
        expected_last_user_at: int | None = None,
    ) -> bool:
        with self._locked(user_id) as conn:
            row = conn.execute(
                """UPDATE proactive_open_loops SET status=?,updated_at=? WHERE user_id=? AND hub_agent_id=?
                   AND loop_id=? AND status IN ('open','followed_up')
                   AND (last_user_at=? OR ?=1) RETURNING loop_id""",
                (
                    "dismissed" if dismissed else "closed",
                    now,
                    user_id,
                    hub_agent_id,
                    loop_id,
                    expected_last_user_at,
                    int(expected_last_user_at is None),
                ),
            ).fetchone()
            if row is not None:
                conn.execute(
                    """UPDATE proactive_findings SET status=?,updated_at=?,revision=revision+1
                       WHERE user_id=? AND hub_agent_id=? AND loop_id=? AND status IN ('active','expanded')""",
                    ("dismissed" if dismissed else "done", now, user_id, hub_agent_id, loop_id),
                )
            return row is not None

    @staticmethod
    def _rule_revision(conn: Any, scope: tuple[int, str], kind: str, target: str) -> int:
        row = conn.execute(
            "SELECT revision FROM proactive_rules WHERE user_id=? AND hub_agent_id=? AND kind=? AND target=?",
            (*scope, kind, target),
        ).fetchone()
        return int(row["revision"]) if row is not None else 0

    def issue_card_actions(
        self,
        user_id: int,
        hub_agent_id: str,
        finding_id: str,
        channel_id: str,
        *,
        expires_at: int,
        message_id: str = "",
        expected_revision: int | None = None,
    ) -> dict[str, str]:
        if not channel_id.strip():
            raise ValueError("card actions require a channel id")
        scope = (user_id, hub_agent_id)
        with self._locked(user_id) as conn:
            finding = conn.execute(
                "SELECT * FROM proactive_findings WHERE user_id=? AND hub_agent_id=? AND finding_id=?",
                (*scope, finding_id),
            ).fetchone()
            if (
                finding is None
                or (expected_revision is not None and finding["revision"] != expected_revision)
                or not _is_allowed(finding, self._rules(conn, scope))
            ):
                return {}
            evidence = json.loads(finding["evidence_meta"])
            memory_check = finding["scenario_code"] == "E5"
            actions = ("proactive_expand", *_MEMORY_ACTIONS) if memory_check else _ACTIONS
            tokens = {}
            for action in actions:
                memory_ids = []
                if memory_check:
                    key = (
                        "confirmable_memory_ids"
                        if action == "proactive_memory_keep"
                        else "memory_ids"
                    )
                    memory_ids = evidence.get(key, [])
                    if not memory_ids:
                        continue
                if action == "proactive_accept_source" and finding["scenario_code"] != "E3":
                    continue
                action_id = secrets.token_urlsafe(32)
                kind, column = _ACTION_RULES.get(action, ("", ""))
                rule_revision = (
                    self._rule_revision(conn, scope, kind, finding[column]) if kind else 0
                )
                conn.execute(
                    """INSERT INTO proactive_action_tokens
                       (action_id,user_id,hub_agent_id,finding_id,loop_id,action,channel_id,message_id,
                        expires_at,finding_revision,rule_revision,memory_ids_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        action_id,
                        *scope,
                        finding_id,
                        finding["loop_id"],
                        action,
                        channel_id,
                        message_id,
                        min(expires_at, finding["valid_until"]),
                        finding["revision"],
                        rule_revision,
                        json.dumps(memory_ids),
                    ),
                )
                tokens[action] = action_id
            return tokens

    def bind_card_actions(
        self,
        user_id: int,
        hub_agent_id: str,
        action_ids: Sequence[str],
        channel_id: str,
        message_id: str,
    ) -> bool:
        if not message_id.strip() or not channel_id.strip() or not action_ids:
            return False
        with self._locked(user_id) as conn:
            placeholders = ", ".join("?" for _ in action_ids)
            filters = (
                f"user_id=? AND hub_agent_id=? AND channel_id=? AND action_id IN ({placeholders})"
            )
            arguments = (user_id, hub_agent_id, channel_id, *action_ids)
            rows = conn.execute(
                f"SELECT message_id FROM proactive_action_tokens WHERE {filters}", arguments
            ).fetchall()
            if len(rows) != len(set(action_ids)) or any(
                row[0] not in ("", message_id) for row in rows
            ):
                return False
            conn.execute(
                f"UPDATE proactive_action_tokens SET message_id=? WHERE {filters} AND message_id=''",
                (message_id, *arguments),
            )
            return True

    def pending_memory_card_actions(
        self,
        user_id: int,
        hub_agent_id: str,
        finding_id: str,
        channel_id: str,
        message_id: str,
        *,
        now: int,
    ) -> dict[str, str]:
        with self._db.connect() as conn:
            return {
                row["action"]: row["action_id"]
                for row in conn.execute(
                    """SELECT action,action_id FROM proactive_action_tokens
                       WHERE user_id=? AND hub_agent_id=? AND finding_id=? AND channel_id=?
                       AND message_id=? AND status='pending' AND expires_at>?
                       AND action IN ('proactive_memory_keep','proactive_memory_disable')""",
                    (user_id, hub_agent_id, finding_id, channel_id, message_id, now),
                ).fetchall()
            }

    def list_delivered_findings(
        self, user_id: int, hub_agent_id: str, *, since: int, now: int
    ) -> list[DbRow]:
        scope = (user_id, hub_agent_id)
        deliveries: dict[str, tuple[int, str]] = {}
        with self._db.connect() as conn:
            for row in conn.execute(
                """SELECT created_at,fingerprints_json FROM proactive_deliveries
                   WHERE user_id=? AND hub_agent_id=? AND status='sent'
                   AND created_at>=? AND created_at<=? ORDER BY created_at""",
                (*scope, since, now),
            ).fetchall():
                for fingerprint, priority in json.loads(row["fingerprints_json"]).items():
                    if priority in ("P0", "P1"):
                        deliveries[fingerprint] = (row["created_at"], priority)
            if not deliveries:
                return []
            placeholders = ", ".join("?" for _ in deliveries)
            return [
                {
                    **dict(row),
                    "delivered_at": deliveries[row["fingerprint"]][0],
                    "delivered_priority": deliveries[row["fingerprint"]][1],
                }
                for row in conn.execute(
                    f"""SELECT * FROM proactive_findings WHERE user_id=? AND hub_agent_id=?
                        AND fingerprint IN ({placeholders})""",
                    (*scope, *deliveries),
                ).fetchall()
            ]

    def apply_card_action(
        self,
        action_id: str,
        actor_user_id: int,
        message_id: str,
        channel_id: str,
        *,
        now: int,
        hub_agent_id: str | None = None,
        expected_action: str | None = None,
        expected_finding: str | None = None,
        apply_memory: Callable[[str, str, list[str]], bool] | None = None,
    ) -> tuple[str, str | None, DbRow | None, bool]:
        invalid = ("invalid", None, None, False)
        if not (action_id and message_id and channel_id):
            return invalid
        with self._locked(actor_user_id) as conn:
            token = conn.execute(
                """SELECT * FROM proactive_action_tokens WHERE action_id=? AND user_id=?
                   AND message_id=? AND channel_id=? AND expires_at>?""",
                (action_id, actor_user_id, message_id, channel_id, now),
            ).fetchone()
            if (
                token is None
                or (hub_agent_id is not None and token["hub_agent_id"] != hub_agent_id)
                or (expected_finding is not None and token["finding_id"] != expected_finding)
            ):
                return invalid
            scope = (actor_user_id, token["hub_agent_id"])
            finding = conn.execute(
                "SELECT * FROM proactive_findings WHERE user_id=? AND hub_agent_id=? AND finding_id=?",
                (*scope, token["finding_id"]),
            ).fetchone()
            if finding is None or finding["valid_until"] <= now:
                return invalid
            action = str(token["action"])
            memory_check = finding["scenario_code"] == "E5"
            if (memory_check or expected_action in _MEMORY_ACTIONS) and (
                hub_agent_id is None or (expected_action is not None and action != expected_action)
            ):
                return invalid
            if token["status"] == "applied":
                if memory_check:
                    return "stale", action, None, True
                return "applied", action, dict(finding), True
            if token["status"] == "stale":
                return "stale", action, None, True
            kind, column = _ACTION_RULES.get(action, ("", ""))
            target = str(finding[column]) if kind else ""
            # Expand and done on the same card remain usable in sequence. Terminal
            # feedback, a re-generation or newer rule rejects the older token.
            if (
                token["finding_revision"] != finding["revision"]
                or not _is_allowed(finding, self._rules(conn, scope))
                or (
                    kind
                    and token["rule_revision"] != self._rule_revision(conn, scope, kind, target)
                )
            ):
                conn.execute(
                    """UPDATE proactive_action_tokens SET status='stale'
                       WHERE user_id=? AND hub_agent_id=? AND action_id=?""",
                    (*scope, action_id),
                )
                return "stale", action, None, False
            if action in _MEMORY_ACTIONS and (
                not memory_check
                or apply_memory is None
                or not apply_memory(action, scope[1], json.loads(token["memory_ids_json"]))
            ):
                return "stale", action, None, False
            if kind:
                self._set_rule(conn, scope, kind, target, True, now)
            status = {
                "proactive_expand": "expanded",
                "proactive_done": "done",
                "proactive_memory_keep": "done",
                "proactive_memory_disable": "done",
                "proactive_mute_category": "muted_category",
                "proactive_mute_source": "muted_source",
            }.get(action, finding["status"])
            helpful = (
                now
                if action in ("proactive_expand", "proactive_done", "proactive_accept_source")
                else finding["helpful_at"]
            )
            updated = conn.execute(
                """UPDATE proactive_findings SET status=?,helpful_at=?,updated_at=?,
                     revision=revision+? WHERE user_id=? AND hub_agent_id=? AND finding_id=?
                     RETURNING *""",
                (
                    status,
                    helpful,
                    now,
                    int(action != "proactive_expand"),
                    *scope,
                    finding["finding_id"],
                ),
            ).fetchone()
            if token["loop_id"] is not None and action == "proactive_done":
                conn.execute(
                    """UPDATE proactive_open_loops SET status='closed', updated_at=?
                       WHERE user_id=? AND hub_agent_id=? AND loop_id=? AND status IN ('open','followed_up')""",
                    (now, *scope, token["loop_id"]),
                )
            conn.execute(
                """UPDATE proactive_action_tokens SET status='applied'
                   WHERE user_id=? AND hub_agent_id=? AND action_id=?""",
                (*scope, action_id),
            )
            return "applied", action, dict(updated), False
