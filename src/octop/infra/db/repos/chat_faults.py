"""Persist and query structured employee chat failures."""

from __future__ import annotations

from typing import Any

from octop.infra.db.pool import DatabasePool


class ChatFaultRepo:
    def __init__(self, db: DatabasePool) -> None:
        self.db = db

    def record(self, values: dict[str, Any]) -> None:
        columns = (
            "user_id",
            "author_name",
            "diagnosis_id",
            "stage",
            "code",
            "elapsed_ms",
            "occurred_at",
            "client_version",
            "client_platform",
        )
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO chat_faults(" + ",".join(columns) + ") VALUES(?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(user_id,diagnosis_id,stage,code) DO NOTHING",
                tuple(values[key] for key in columns),
            )

            conn.execute(
                "INSERT INTO chat_fault_details(fault_id,tool_name,detail_code,outcome,elapsed_ms,occurred_at) "
                "SELECT id,?,?,?,?,? FROM chat_faults "
                "WHERE user_id=? AND diagnosis_id=? AND stage=? AND code=? "
                "ON CONFLICT(fault_id,tool_name,detail_code) DO UPDATE SET outcome=excluded.outcome "
                "WHERE chat_fault_details.outcome='unknown' OR excluded.outcome='failed'",
                tuple(
                    values[key]
                    for key in (
                        "tool_name",
                        "detail_code",
                        "outcome",
                        "elapsed_ms",
                        "occurred_at",
                        "user_id",
                        "diagnosis_id",
                        "stage",
                        "code",
                    )
                ),
            )

    def list(
        self,
        *,
        diagnosis_id: str | None,
        user_id: int | None,
        query: str,
        code: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[dict[str, Any]], int]:
        conditions: list[str] = []
        args: list[Any] = []
        for column, value in (("diagnosis_id", diagnosis_id), ("user_id", user_id), ("code", code)):
            if value is not None:
                conditions.append(column + "=?")
                args.append(value)
        if query:
            conditions.append(
                "(LOWER(author_name) LIKE ? OR LOWER(diagnosis_id) LIKE ? OR LOWER(client_version) LIKE ? "
                "OR LOWER(tool_name) LIKE ? OR LOWER(detail_code) LIKE ?)"
            )
            args.extend(["%" + query.lower() + "%"] * 5)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        source = " FROM chat_faults f LEFT JOIN chat_fault_details d ON f.id=d.fault_id"
        with self.db.connect() as conn:
            count = conn.execute("SELECT COUNT(*) AS total" + source + where, args).fetchone()
            rows = conn.execute(
                "SELECT f.id,user_id,author_name,diagnosis_id,stage,code,client_version,client_platform,"
                "coalesce(d.elapsed_ms,f.elapsed_ms) AS elapsed_ms,"
                "coalesce(d.occurred_at,f.occurred_at) AS occurred_at,"
                "coalesce(d.tool_name,'') AS tool_name,coalesce(d.detail_code,'') AS detail_code,"
                "coalesce(d.outcome,'unknown') AS outcome"
                + source
                + where
                + " ORDER BY occurred_at DESC,id DESC,tool_name,detail_code LIMIT ? OFFSET ?",
                (*args, limit, offset),
            ).fetchall()
        return [dict(row) for row in rows], int(count["total"])
