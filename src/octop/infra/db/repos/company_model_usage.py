"""Model-service metering without inventing execution agents at the identity center."""

from __future__ import annotations

from typing import Any

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import insert_returning_id, now_ts


class CompanyModelUsageRepo:
    def __init__(self, db: DatabasePool) -> None:
        self.db = db

    def record(
        self,
        *,
        user_id: int,
        model: str,
        request_id: str,
        input_tokens: int,
        output_tokens: int,
        source: str,
    ) -> int:
        with self.db.transaction() as conn:
            return insert_returning_id(
                conn,
                "INSERT INTO company_model_usage(request_id,ts,user_id,model,input_tokens,output_tokens,total_tokens,source) VALUES(?,?,?,?,?,?,?,?)",
                (
                    request_id,
                    now_ts(),
                    user_id,
                    model,
                    input_tokens,
                    output_tokens,
                    input_tokens + output_tokens,
                    source,
                ),
            )

    def total_tokens_for_user(self, user_id: int) -> int:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(total_tokens),0) AS total FROM company_model_usage WHERE user_id=?",
                (user_id,),
            ).fetchone()
        return int(row["total"] if row else 0)

    def summary(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT user_id,COUNT(*) AS requests,SUM(input_tokens) AS input_tokens,SUM(output_tokens) AS output_tokens,SUM(total_tokens) AS total_tokens FROM company_model_usage GROUP BY user_id ORDER BY user_id"
            ).fetchall()
        return [dict(row) for row in rows]

    def window(self, since: int, until: int, user_id: int | None) -> list[dict[str, Any]]:
        condition = "ts>=? AND ts<?"
        args: list[Any] = [since, until]
        if user_id is not None:
            condition += " AND user_id=?"
            args.append(user_id)
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT user_id,model,COUNT(*) AS requests,SUM(input_tokens) AS input_tokens,"
                "SUM(output_tokens) AS output_tokens,SUM(total_tokens) AS total_tokens,"
                "SUM(CASE WHEN source='dora_model_estimate' THEN 1 ELSE 0 END) AS estimated_requests,"
                "MAX(ts) AS last_used FROM company_model_usage WHERE "
                + condition
                + " GROUP BY user_id,model ORDER BY SUM(total_tokens) DESC,user_id,model",
                args,
            ).fetchall()
        return [dict(row) for row in rows]

    def bins(self, intervals: list[tuple[int, int]], user_id: int | None) -> list[dict[str, Any]]:
        """One read snapshot for current/previous totals and local-calendar trends."""
        if not intervals:
            return []
        values = ",".join("(?,?)" for _ in intervals)
        args: list[Any] = [value for pair in intervals for value in pair]
        condition = ""
        if user_id is not None:
            condition = " AND u.user_id=?"
            args.append(user_id)
        with self.db.connect() as conn:
            rows = conn.execute(
                f"WITH bins(start_ts,end_ts) AS (VALUES {values}) "
                "SELECT bins.start_ts AS bucket_start,u.user_id,u.model,COUNT(*) AS requests,"
                "SUM(u.input_tokens) AS input_tokens,SUM(u.output_tokens) AS output_tokens,"
                "SUM(u.total_tokens) AS total_tokens,"
                "SUM(CASE WHEN u.source='dora_model_estimate' THEN 1 ELSE 0 END) AS estimated_requests,"
                "MAX(u.ts) AS last_used FROM bins JOIN company_model_usage u "
                "ON u.ts>=bins.start_ts AND u.ts<bins.end_ts"
                + condition
                + " GROUP BY bins.start_ts,u.user_id,u.model ORDER BY bins.start_ts,u.user_id,u.model",
                args,
            ).fetchall()
        return [dict(row) for row in rows]

    def estimates(
        self,
        since: int,
        until: int,
        user_id: int | None,
        model: str | None,
        offset: int,
        limit: int,
    ) -> tuple[int, list[dict[str, Any]]]:
        condition = "source='dora_model_estimate' AND ts>=? AND ts<?"
        args: list[Any] = [since, until]
        if user_id is not None:
            condition += " AND user_id=?"
            args.append(user_id)
        if model is not None:
            condition += " AND model=?"
            args.append(model)
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT request_id,ts,user_id,model,input_tokens,output_tokens,total_tokens,source,"
                "COUNT(*) OVER() AS matched_count FROM company_model_usage WHERE "
                + condition
                + " ORDER BY ts DESC,id DESC LIMIT ? OFFSET ?",
                [*args, limit, offset],
            ).fetchall()
            total = (
                int(rows[0]["matched_count"])
                if rows
                else int(
                    conn.execute(
                        "SELECT COUNT(*) AS count FROM company_model_usage WHERE " + condition, args
                    ).fetchone()["count"]
                )
            )
        return total, [
            {key: value for key, value in dict(row).items() if key != "matched_count"}
            for row in rows
        ]
