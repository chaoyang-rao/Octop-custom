from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest

from octop.config import OctopConfig, load_config
from octop.infra.briefs.proactive_card import render_onboarding_card
from octop.infra.connectors.gateway import feishu_user_auth
from octop.infra.db import migrate
from octop.infra.db.pool import SqlitePool
from octop.infra.db.services import RepoBundle
from octop.infra.proactive.onboarding import (
    LOCAL_AUTHORITY,
    _authorization_url,
    console_links,
    local_onboarding_enabled,
    permission_manifest,
    pilot_delivery_allowed,
)

AUTHORITY = "https://company.example"
SUBJECT = "1" * 64


@pytest.mark.parametrize("existing", ["empty", "v38", "imported_v39"])
def test_migration_and_reentry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    existing: str,
) -> None:
    pool = SqlitePool(tmp_path / "octop.db")
    try:
        repos = RepoBundle.from_pool(pool)
        if existing != "empty":
            discover = migrate._discover
            with monkeypatch.context() as context:
                context.setattr(
                    migrate,
                    "_discover",
                    lambda dialect: [r for r in discover(dialect) if r[0] < 39],
                )
                migrate.run_migrations(pool)
            assert migrate._current_version(pool) == 38
            uid = repos.user_repo.create(username="legacy", role="user")
            repos.agent_repo.create(agent_id="preexisting", user_id=uid, name="Preexisting")
            if existing == "imported_v39":
                with pool.transaction() as conn:
                    conn.execute("UPDATE _schema_version SET version=39")
        migrate.run_migrations(pool)
        assert migrate._current_version(pool) == 39
        if existing != "empty":
            assert repos.agent_repo.get("preexisting") is not None
        else:
            uid = repos.user_repo.create(username="pilot", role="user")
        repo = repos.proactive_onboarding_repo
        repo.create(AUTHORITY, SUBJECT, uid, "08:30")
        repo.set_reminder(uid, until=200, dismissed=False)
        assert repo.reserve_binding(
            uid,
            app_id="cli_0123456789abcdef",
            hub_id="hub",
            channel_id="channel",
            connector_id="connector",
            tenant_key="tenant",
            union_id="on_owner",
        )
        migrate.run_migrations(pool)
        row = repo.get(AUTHORITY, SUBJECT)
        assert row and row["snoozed_until"] == 200 and row["app_id"] == "cli_0123456789abcdef"
        with pytest.raises(sqlite3.IntegrityError):
            repo.create(AUTHORITY, "2" * 64, uid, "08:32")
    finally:
        pool.close()


def test_postgresql_039_with_pglite() -> None:
    node = shutil.which("node")
    module = os.environ.get("PGLITE_MODULE")
    if not node or not module:
        pytest.skip("set PGLITE_MODULE to an installed @electric-sql/pglite module")
    script = """
      import assert from 'node:assert/strict';
      import {readFileSync} from 'node:fs';
      const {PGlite} = await import(process.argv[1]);
      const ddl = readFileSync(process.argv[2], 'utf8');
      for (const existing of [false, true]) {
        const db = new PGlite();
        try {
          await db.exec(`CREATE TABLE users(id BIGINT PRIMARY KEY);
            CREATE TABLE _schema_version(version INTEGER);
            INSERT INTO _schema_version VALUES(38);`);
          if (existing) await db.exec('INSERT INTO users VALUES (12), (15)');
          await db.exec(ddl);
          if (existing) {
            await db.exec(`INSERT INTO proactive_onboarding
              (authority,subject,user_id,app_id,push_time) VALUES ('a','s',12,'app','08:34')`);
            await assert.rejects(db.exec(`INSERT INTO proactive_onboarding
              (authority,subject,user_id,app_id) VALUES ('a','s2',15,'app')`), /unique constraint/);
          }
          await db.exec(ddl);
          assert.equal((await db.query('SELECT version FROM _schema_version')).rows[0].version, 39);
          assert.equal((await db.query('SELECT * FROM proactive_onboarding')).rows.length, +existing);
          if (existing) {
            const row = (await db.query('SELECT push_time, status FROM proactive_onboarding')).rows[0];
            assert.deepEqual(row, {push_time:'08:34',status:'not_started'});
          }
        } finally { await db.close(); }
      }
    """
    subprocess.run(
        [
            node,
            "--input-type=module",
            "-e",
            script,
            module,
            str(migrate._MIGRATIONS_DIR / "039_proactive_onboarding.pg.sql"),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_permission_manifest_links_and_card() -> None:
    scopes = permission_manifest()["scopes"]
    assert len(scopes["user"]) == 15
    assert scopes["user"] == list(feishu_user_auth.PERSONAL_FEISHU_MIN_SCOPES)
    assert scopes["tenant"] == ["im:message:send_as_bot", "im:message.p2p_msg:readonly"]
    assert console_links("cli_0123456789abcdef")["events"].endswith("/cli_0123456789abcdef/event")
    with pytest.raises(ValueError):
        console_links("cli_x/auth?redirect=https://elsewhere.example")
    for url in ("http://accounts.feishu.cn/auth", "https://open.feishu.cn@elsewhere.example/"):
        with pytest.raises(ValueError):
            _authorization_url(url)
    card = render_onboarding_card(locale="zh", delivery_key="welcome", action_id="opaque")
    assert card["config"]["update_multi"] is True
    assert card["config"]["enable_forward"] is False
    assert card["elements"][-1]["actions"][0]["value"]["action_id"] == "opaque"


def test_runtime_enforces_the_minimum_requested_scopes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(feishu_user_auth, "_prepare", lambda *args, **kwargs: ("cli", {}))

    def cli(args: list[str], **kwargs: Any) -> str:
        calls.append(args)
        return '{"device_code":"opaque","verification_url":"https://open.feishu.cn/ok"}'

    monkeypatch.setattr(feishu_user_auth, "run_cli", cli)
    feishu_user_auth.start_user_device_login(
        config_dir=tmp_path,
        app_id="cli_0123456789abcdef",
        app_secret="test-only",
        domains=[],
        scopes=list(feishu_user_auth.PERSONAL_FEISHU_MIN_SCOPES),
    )
    assert calls == [
        [
            "cli",
            "auth",
            "login",
            "--no-wait",
            "--json",
            "--scope",
            " ".join(feishu_user_auth.PERSONAL_FEISHU_MIN_SCOPES),
        ]
    ]


def test_empty_allowlist_fails_closed_only_on_the_pilot(tmp_path: Path) -> None:
    pool = SqlitePool(tmp_path / "test.db")
    try:
        migrate.run_migrations(pool)
        repos = RepoBundle.from_pool(pool)
        assert not pilot_delivery_allowed(OctopConfig(proactive_pilot_mode=True), repos, 1)
        assert not pilot_delivery_allowed(
            OctopConfig(local_proactive_onboarding_enabled=True), repos, 1
        )
        assert pilot_delivery_allowed(OctopConfig(), repos, 1)
    finally:
        pool.close()


def test_local_onboarding_defaults_to_desktop_only(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "config.json"
    monkeypatch.delenv("OCTOP_DESKTOP", raising=False)
    monkeypatch.delenv("OCTOP_LOCAL_PROACTIVE_ONBOARDING_ENABLED", raising=False)
    assert not local_onboarding_enabled(load_config(path))
    monkeypatch.setenv("OCTOP_DESKTOP", "1")
    assert local_onboarding_enabled(load_config(path))
    path.write_text('{"local_proactive_onboarding_enabled": false}', encoding="utf-8")
    assert not local_onboarding_enabled(load_config(path))
    monkeypatch.setenv("OCTOP_LOCAL_PROACTIVE_ONBOARDING_ENABLED", "1")
    assert local_onboarding_enabled(load_config(path))
    for key in ("enterprise_center_enabled", "proactive_pilot_mode"):
        path.write_text(f'{{"{key}": true}}', encoding="utf-8")
        assert not local_onboarding_enabled(load_config(path))


def test_managed_local_brief_cannot_bypass_gate_with_feature_off(tmp_path: Path) -> None:
    pool = SqlitePool(tmp_path / "test.db")
    try:
        migrate.run_migrations(pool)
        repos = RepoBundle.from_pool(pool)
        uid = repos.user_repo.create(username="desktop", role="user")
        repo = repos.proactive_onboarding_repo
        repo.create(LOCAL_AUTHORITY, str(uid), uid, "08:30")
        assert repo.reserve_binding(
            uid,
            app_id="cli_0123456789abcdef",
            hub_id="hub",
            channel_id="channel",
            connector_id="connector",
            tenant_key="",
            union_id="",
        )
        assert not pilot_delivery_allowed(OctopConfig(), repos, uid)
    finally:
        pool.close()


@pytest.mark.parametrize(
    ("refresh_expires", "accepted"),
    [
        ("2099-12-31T09:00:00Z", True),
        ("2000-01-01T00:00:00Z", False),
    ],
)
def test_completed_device_grant_verifies_scopes_and_refreshability(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refresh_expires: str,
    accepted: bool,
) -> None:
    import json

    app_id = "cli_0123456789abcdef"
    monkeypatch.setattr(feishu_user_auth, "_prepare", lambda *args, **kwargs: ("cli", {}))
    monkeypatch.setattr(
        feishu_user_auth,
        "read_auth_status",
        lambda **kwargs: {
            "appId": app_id,
            "identities": {"user": {"available": True, "refreshExpiresAt": refresh_expires}},
        },
    )
    calls = []

    def cli(args: list[str], **kwargs: Any) -> str:
        calls.append(args)
        if args[1:3] == ["auth", "check"]:
            return json.dumps({"ok": True, "granted": permission_manifest()["scopes"]["user"]})
        return json.dumps({"ok": True, "data": {"open_id": "ou_owner", "union_id": "on_owner"}})

    monkeypatch.setattr(feishu_user_auth, "run_cli", cli)
    kwargs = {"config_dir": tmp_path, "app_id": app_id, "app_secret": "test-only"}
    if accepted:
        assert feishu_user_auth.verify_personal_user_grant(**kwargs)["open_id"] == "ou_owner"
        assert calls == [
            ["cli", "auth", "check", "--scope", " ".join(permission_manifest()["scopes"]["user"])],
            ["cli", "api", "GET", "/open-apis/authen/v1/user_info", "--as", "user"],
        ]
    else:
        with pytest.raises(ValueError, match="not refreshable"):
            feishu_user_auth.verify_personal_user_grant(**kwargs)
        assert calls == []
