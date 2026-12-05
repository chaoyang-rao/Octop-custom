"""User-owned compatibility relay using the existing authenticated workspace API.

This process reads no workspace files directly and never restarts the desktop.
No credentials or transcript text are persisted in its checkpoint or logs.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import re
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import httpx

from octop.config import OctopConfig
from octop.infra.auth.enterprise import CENTER_PATH, EnterpriseClient
from octop.infra.auth.tokens import PURPOSE_ACCESS, sign_token
from octop.infra.db.repos.channels import ChannelRepo
from octop.infra.db.repos.secrets import SecretRepo
from octop.infra.db.repos.settings import SettingsRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.utils.paths import PathLayout

logger = logging.getLogger("octop.meeting-relay")
RECORD_PATH = re.compile(
    r"(?:^|/)(inbound/feishu-meetings/[0-9a-f]{24}/[0-9a-f]{24}/[0-9]{1,40}/record\.json)$"
)
FIELDS = (
    "app_id",
    "inviter_id",
    "meeting_id",
    "status",
    "joined_at",
    "meeting_started_at",
    "stopped_at",
    "saved_at",
    "end_reason",
)
LINE_FIELDS = ("key", "timestamp", "sender_id", "sender_name", "text")


class ReadOnlyPool:
    dialect = "sqlite"

    def __init__(self, path: Path):
        self.connection = sqlite3.connect(
            "file:" + str(path) + "?mode=ro", uri=True, check_same_thread=False
        )
        self.connection.row_factory = sqlite3.Row
        self.lock = threading.RLock()

    @contextmanager
    def connect(self):
        with self.lock:
            yield self.connection

    @contextmanager
    def transaction(self):
        raise RuntimeError("the relay cannot write to the desktop database")
        yield


def relative_record(path: str) -> str | None:
    found = RECORD_PATH.search(path.replace("\\", "/"))
    return found.group(1) if found else None


def submission(agent_id: str, record: dict, since: float) -> dict | None:
    if float(record.get("saved_at") or 0) < since or not record.get("lines"):
        return None
    clean = {key: record[key] for key in FIELDS if key in record}
    clean["lines"] = [
        {key: line[key] for key in LINE_FIELDS if key in line} for line in record["lines"]
    ]
    return {"agent_id": agent_id, "record": clean}


class Relay:
    def __init__(self, home: Path, user_id: int, authority: str, checkpoint: Path, since: float):
        self.home, self.user_id, self.authority = home, user_id, authority.rstrip("/")
        self.checkpoint, self.since = checkpoint, since
        self.pool = ReadOnlyPool(home / "octop.db")
        self.secrets = SecretRepo(self.pool)
        self.users, self.channels = UserRepo(self.pool), ChannelRepo(self.pool)
        server = SimpleNamespace(
            paths=PathLayout(home),
            services=SimpleNamespace(
                config=OctopConfig(enterprise_authority_url=self.authority, bind_host="127.0.0.1"),
                secret_repo=self.secrets,
                settings_repo=SettingsRepo(self.pool),
            ),
        )
        self.enterprise = EnterpriseClient(server)
        self.saved = (
            json.loads(checkpoint.read_text())
            if checkpoint.exists()
            else {"user_id": user_id, "authority": self.authority, "acks": {}}
        )
        if self.saved["user_id"] != user_id or self.saved["authority"] != self.authority:
            raise ValueError("checkpoint belongs to another identity")

    def save(self):
        self.checkpoint.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.checkpoint.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.saved, separators=(",", ":")))
        temporary.chmod(0o600)
        temporary.replace(self.checkpoint)

    async def once(self) -> dict:
        row = await asyncio.to_thread(self.users.get, self.user_id)
        if row is None or row.disabled:
            raise PermissionError("relay identity is disabled")
        identity = await asyncio.to_thread(self.enterprise._state, self.user_id)
        profile = await self.enterprise._remote(
            "GET", CENTER_PATH + "/session", token=identity["token"]
        )
        if profile.get("subject") != identity["subject"]:
            raise PermissionError("company identity changed")
        if self.saved.get("subject") not in (None, identity["subject"]):
            raise PermissionError("checkpoint belongs to another company identity")
        self.saved["subject"] = identity["subject"]
        access = await self.enterprise._remote(
            "GET", CENTER_PATH + "/meeting-knowledge/access", token=identity["token"]
        )
        if access.get("enabled") is not True:
            return {"enabled": False, "submitted": 0}
        secret = await asyncio.to_thread(self.secrets.get, "jwt")
        if secret is None:
            raise PermissionError("desktop identity is not ready")
        jwt = sign_token(
            secret,
            sub=row.id,
            uname=row.username,
            role=row.role,
            purpose=PURPOSE_ACCESS,
            ttl_seconds=120,
            mfa_version=int(row.mfa_version or 0),
            password_version=int(row.password_version or 0),
        )
        port = int((await asyncio.to_thread((self.home / "custom-desktop-port").read_text)).strip())
        if not 1 <= port <= 65535:
            raise ValueError("invalid desktop port")
        agents = {
            c.agent_id
            for c in await asyncio.to_thread(self.channels.list_all, include_disabled=False)
            if c.user_id == self.user_id and c.kind == "feishu"
        }
        count, candidates = 0, 0
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            headers={"Authorization": "Bearer " + jwt},
            timeout=20,
        ) as client:
            for agent in sorted(agents):
                root = "/api/agents/" + quote(agent, safe="") + "/workspace"
                response = await client.get(
                    root + "/glob",
                    params={
                        "path": "inbound/feishu-meetings",
                        "pattern": "**/record.json",
                        "from_workspace": "true",
                    },
                )
                if response.status_code == 404:
                    continue
                response.raise_for_status()
                for entry in response.json():
                    path = relative_record(str(entry.get("path") or ""))
                    if path is None:
                        continue
                    candidates += 1
                    response = await client.get(
                        root + "/file", params={"path": path, "from_workspace": "true"}
                    )
                    response.raise_for_status()
                    record = json.loads(response.json()["content"])
                    body = submission(agent, record, self.since)
                    if body is None:
                        continue
                    encoded = json.dumps(
                        body, sort_keys=True, ensure_ascii=False, separators=(",", ":")
                    )
                    digest = hashlib.sha256(encoded.encode()).hexdigest()
                    key = agent + ":" + path
                    if self.saved["acks"].get(key) == digest:
                        continue
                    await self.enterprise._remote(
                        "POST",
                        CENTER_PATH + "/meeting-knowledge/transcripts",
                        token=identity["token"],
                        body=body,
                    )
                    self.saved["acks"][key] = digest
                    await asyncio.to_thread(self.save)
                    count += 1
        return {
            "enabled": True,
            "agents": len(agents),
            "candidate_records": candidates,
            "submitted": count,
        }


async def run(args):
    relay = await asyncio.to_thread(
        Relay, Path(args.home), args.user, args.authority, Path(args.checkpoint), args.since
    )
    try:
        while True:
            try:
                result = await relay.once()
                logger.info("status %s", json.dumps(result, separators=(",", ":")))
            except Exception as exc:
                logger.warning("delivery deferred: %s", type(exc).__name__)
                if args.once:
                    raise
            if args.once:
                break
            await asyncio.sleep(30)
    finally:
        await asyncio.to_thread(relay.pool.connection.close)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", required=True)
    parser.add_argument("--user", type=int, required=True)
    parser.add_argument("--authority", required=True)
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--since", type=float, required=True)
    parser.add_argument("--once", action="store_true")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(run(parser.parse_args()))
