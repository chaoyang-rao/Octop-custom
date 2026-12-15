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
                "(LOWER(author_name) LIKE ? OR LOWER(diagnosis_id) LIKE ? OR LOWER(client_version) LIKE ?)"
            )
            args.extend(["%" + query.lower() + "%"] * 3)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        with self.db.connect() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS total FROM chat_faults" + where, args
            ).fetchone()
            rows = conn.execute(
                "SELECT * FROM chat_faults"
                + where
                + " ORDER BY occurred_at DESC,id DESC LIMIT ? OFFSET ?",
                (*args, limit, offset),
            ).fetchall()
        return [dict(row) for row in rows], int(count["total"])
