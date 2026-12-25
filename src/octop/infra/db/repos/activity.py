"""Durable turn outcomes, bounded member handoffs and workspace version records."""

from __future__ import annotations

import os
import uuid
from typing import Any

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.utils.ulid import new_ulid

_PROCESS = f"{os.getpid()}-{uuid.uuid4().hex}"
_ACTIVE = ("running", "summarizing", "retrying", "recovering", "members")


class ActivityRepo:
    def __init__(self, db: DatabasePool):
        self.db = db

    def begin(self, uid: int, agent: str, thread: str, question: str) -> str:
        run = new_ulid()
        now = now_ts()
        with self.db.transaction() as conn:
            result = conn.execute(
                """INSERT INTO turn_activity(run_id,thread_id,user_id,agent_id,project_path,started_at,
                   updated_at,owner_process,outcome,question)
                   SELECT ?,thread_id,user_id,agent_id,COALESCE(project_path,''),?,?,?,'running',?
                   FROM threads WHERE thread_id=? AND user_id=? AND agent_id=?""",
                (run, now, now, _PROCESS, question[:16000], thread, uid, agent),
            )
            if not result.rowcount:
                return ""
        return run

    def finish(
        self,
        run: str,
        outcome: str,
        calls: int,
        duplicates: int,
        failed: int,
        usage: dict[str, Any],
    ) -> None:
        with self.db.connect() as conn:
            conn.execute(
                """UPDATE turn_activity SET
                outcome=CASE WHEN ?='stopped' THEN 'stopped' WHEN outcome IN ('running','retrying') THEN ? ELSE outcome END,
                updated_at=?,retry_at=0,tool_calls=?,duplicate_calls=?,failed_calls=?,tokens=?,input_tokens=?
                WHERE run_id=?""",
                (
                    outcome,
                    outcome,
                    now_ts(),
                    calls,
                    duplicates,
                    failed,
                    int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0),
                    int(usage.get("input_tokens") or 0),
                    run,
                ),
            )

    def retry(self, run: str, wait: int) -> None:
        with self.db.connect() as conn:
            conn.execute(
                """UPDATE turn_activity SET retry_count=retry_count+1,retry_at=?,updated_at=?,
              outcome=CASE WHEN outcome='running' THEN 'retrying' ELSE outcome END WHERE run_id=?""",
                (now_ts() + wait, now_ts(), run),
            )

    def report(
        self,
        run: str,
        uid: int,
        thread: str,
        job: str,
        member: str,
        assignment: str,
        result: str,
        state: str,
        execution_thread: str = "",
    ) -> None:
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT run_id FROM turn_activity WHERE run_id=? AND user_id=? AND thread_id=?",
                (run, uid, thread),
            ).fetchone()
            if not row:
                return
            conn.execute(
                """INSERT INTO turn_reports(run_id,job_id,agent_id,assignment,result,state,execution_thread)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(run_id,job_id) DO UPDATE SET
                result=excluded.result,state=excluded.state WHERE turn_reports.state<>'done'""",
                (run, job, member, assignment[:4000], result[:8000], state, execution_thread),
            )
            conn.execute(
                "UPDATE turn_activity SET outcome='members',updated_at=?,revision=revision+1 WHERE run_id=? AND outcome NOT IN ('stopped','recovering')",
                (now_ts(), run),
            )

    def phase(self, run: str, outcome: str) -> None:
        with self.db.connect() as conn:
            conn.execute(
                """UPDATE turn_activity SET outcome=?,updated_at=?,revision=revision+1
               WHERE run_id=? AND outcome NOT IN ('recovering','stopped')""",
                (outcome, now_ts(), run),
            )

    def latest(self, uid: int, thread: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                """SELECT a.* FROM turn_activity a JOIN threads t ON t.thread_id=a.thread_id
                WHERE a.user_id=? AND a.thread_id=? AND t.user_id=a.user_id AND t.agent_id=a.agent_id
                AND COALESCE(t.project_path,'')=a.project_path ORDER BY started_at DESC,run_id DESC LIMIT 1""",
                (uid, thread),
            ).fetchone()
            if row is None:
                return None
            data = dict(row)
            data["reports"] = [
                dict(r)
                for r in conn.execute(
                    """SELECT r.*,a.name FROM turn_reports r
                LEFT JOIN agents a ON r.agent_id=a.agent_id WHERE r.run_id=? ORDER BY job_id""",
                    (row["run_id"],),
                ).fetchall()
            ]
            if data["outcome"] in _ACTIVE and data["owner_process"] != _PROCESS:
                data["outcome"] = "interrupted"
            return data

    def claim(self, run: str, uid: int, revision: int) -> bool:
        with self.db.transaction() as conn:
            return bool(
                conn.execute(
                    """UPDATE turn_activity SET revision=revision+1,outcome='recovering',
                owner_process=?,updated_at=? WHERE run_id=? AND user_id=? AND revision=?
                AND NOT EXISTS (SELECT 1 FROM turn_activity newer WHERE newer.thread_id=turn_activity.thread_id
                    AND (newer.started_at>turn_activity.started_at OR (newer.started_at=turn_activity.started_at AND newer.run_id>turn_activity.run_id))) AND
                (outcome IN ('failed','partial','limited','limit','interrupted','stopped','summary_failed')
                 OR (owner_process<>? AND outcome IN ('running','retrying','summarizing','members','recovering')))""",
                    (_PROCESS, now_ts(), run, uid, revision, _PROCESS),
                ).rowcount
            )

    def recovered(self, run: str, revision: int, outcome: str, answer: str, job: str = "") -> bool:
        with self.db.transaction() as conn:
            changed = conn.execute(
                """UPDATE turn_activity SET outcome=?,answer=?,updated_at=?,revision=revision+1
                WHERE run_id=? AND revision=? AND outcome='recovering'
                AND EXISTS (SELECT 1 FROM threads t WHERE t.thread_id=turn_activity.thread_id AND t.archived=0
                AND t.user_id=turn_activity.user_id AND COALESCE(t.project_path,'')=turn_activity.project_path)
                AND NOT EXISTS (SELECT 1 FROM turn_activity newer WHERE newer.thread_id=turn_activity.thread_id
                AND newer.run_id>turn_activity.run_id)""",
                (outcome, answer[:32000], now_ts(), run, revision),
            ).rowcount
            if changed and job and answer:
                conn.execute(
                    "UPDATE turn_reports SET state='done',result=? WHERE run_id=? AND job_id=? AND state<>'done'",
                    (answer[:8000], run, job),
                )
            return bool(changed)

    def save_version(
        self,
        uid: int,
        agent: str,
        thread: str,
        run: str,
        path: str,
        before: bytes | None,
        after_hash: str | None,
        action: str,
        limit: int,
    ) -> str:
        key = new_ulid()
        with self.db.transaction() as conn:
            result = conn.execute(
                """INSERT INTO workspace_versions(version_id,agent_id,user_id,thread_id,run_id,path,
                created_at,action,before_data,after_hash,byte_size)
                SELECT ?,?,?,thread_id,?,?,?,?,?,?,? FROM threads WHERE thread_id=? AND user_id=?""",
                (
                    key,
                    agent,
                    uid,
                    run,
                    path,
                    now_ts(),
                    action,
                    before,
                    after_hash,
                    len(before or b""),
                    thread,
                    uid,
                ),
            )
            conn.execute(
                """DELETE FROM workspace_versions WHERE version_id IN
                (SELECT version_id FROM (SELECT version_id,
                SUM(byte_size) OVER (ORDER BY created_at DESC,version_id DESC) AS used_bytes,
                ROW_NUMBER() OVER (ORDER BY created_at DESC,version_id DESC) AS position_no
                FROM workspace_versions WHERE user_id=? AND agent_id=?) ranked
                WHERE used_bytes>? OR position_no>200)""",
                (uid, agent, limit),
            )

        return key if result.rowcount else ""

    def versions(self, uid: int, agent: str, thread: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    """SELECT version_id,path,run_id,created_at,action,
            byte_size,CASE WHEN before_data IS NULL THEN 0 ELSE 1 END AS has_before
            FROM workspace_versions WHERE user_id=? AND agent_id=? AND thread_id=?
            ORDER BY created_at DESC,version_id DESC LIMIT 200""",
                    (uid, agent, thread),
                ).fetchall()
            ]

    def version(self, uid: int, agent: str, thread: str, version: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                """SELECT * FROM workspace_versions WHERE user_id=? AND agent_id=? AND thread_id=? AND version_id=?""",
                (uid, agent, thread, version),
            ).fetchone()
            return dict(row) if row else None

    def analysis(self, uid: int, start: int, end: int) -> dict[str, Any]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                WITH scoped AS (SELECT u.agent_id,a.name AS expert,u.thread_id,t.title,u.source,u.model,
                COALESCE((SELECT q.task_id FROM agent_tasks q WHERE q.user_id=u.user_id
                 AND q.thread_id=u.thread_id AND q.agent_id=u.agent_id AND q.started_at<=u.ts
                 AND (q.finished_at IS NULL OR q.finished_at>=u.ts) ORDER BY q.started_at DESC,q.id DESC LIMIT 1),'') AS task_id,
                u.input_tokens,u.output_tokens,u.cache_read_tokens,u.model_calls,u.total_tokens
                FROM usage_log u LEFT JOIN agents a ON a.agent_id=u.agent_id
                LEFT JOIN threads t ON t.thread_id=u.thread_id AND t.user_id=u.user_id
                WHERE u.user_id=? AND u.ts>=? AND u.ts<?)
                SELECT agent_id,expert,thread_id,title,source,model,task_id,SUM(input_tokens) AS input_tokens,
                SUM(output_tokens) AS output_tokens,SUM(cache_read_tokens) AS cache_read_tokens,
                SUM(model_calls) AS model_calls,SUM(total_tokens) AS total_tokens FROM scoped
                GROUP BY agent_id,expert,thread_id,title,source,model,task_id ORDER BY total_tokens DESC""",
                (uid, start, end),
            ).fetchall()
            flags = conn.execute(
                """SELECT run_id,thread_id,agent_id,outcome,started_at,tokens,input_tokens,retry_count,
                duplicate_calls,failed_calls FROM turn_activity WHERE user_id=? AND started_at>=? AND started_at<?
                AND (retry_count>0 OR duplicate_calls>0 OR failed_calls>0 OR input_tokens>=60000 OR outcome
                IN ('failed','partial','limited','limit','summary_failed')) ORDER BY tokens DESC,started_at DESC LIMIT 100""",
                (uid, start, end),
            ).fetchall()
        return {"usage": [dict(row) for row in rows], "signals": [dict(row) for row in flags]}

    def seal_version(self, version: str, action: str, after_hash: str | None) -> None:
        with self.db.connect() as conn:
            if action == "unchanged":
                conn.execute(
                    "DELETE FROM workspace_versions WHERE version_id=? AND action='pending'",
                    (version,),
                )
            else:
                conn.execute(
                    "UPDATE workspace_versions SET action=?, after_hash=? WHERE version_id=? AND action='pending'",
                    (action, after_hash, version),
                )

    def recent(self, uid: int) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """SELECT a.run_id,a.thread_id,a.agent_id,a.outcome,a.owner_process,a.started_at,
                t.title,g.name FROM turn_activity a JOIN threads t ON t.thread_id=a.thread_id
                JOIN agents g ON g.agent_id=a.agent_id WHERE a.user_id=? AND t.user_id=a.user_id AND t.archived=0
                AND t.agent_id=a.agent_id AND COALESCE(t.project_path,'')=a.project_path
                AND NOT EXISTS(SELECT 1 FROM turn_activity b WHERE b.thread_id=a.thread_id AND b.run_id>a.run_id)
                AND a.outcome NOT IN ('done','stopped') ORDER BY a.started_at DESC LIMIT 50""",
                (uid,),
            ).fetchall()
        result = []
        for r in rows:
            item = dict(r)
            if item["outcome"] in _ACTIVE:
                if item["owner_process"] == _PROCESS:
                    continue
                item["outcome"] = "interrupted"
            item.pop("owner_process")
            result.append(item)
        return result
