from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

from octop.infra.db import migrate
from octop.infra.db.pool import SqlitePool
from octop.infra.db.services import RepoBundle

NOW = 1_798_432_200
HUB = "hub-test"
Stored = tuple[SqlitePool, RepoBundle, int]


@pytest.fixture
def stored(tmp_path: Path) -> Iterator[Stored]:
    pool = SqlitePool(tmp_path / "proactive.sqlite")
    migrate.run_migrations(pool)
    repos = RepoBundle.from_pool(pool)
    user_id = repos.user_repo.create(username="owner", password_hash="hash", role="admin")
    repos.agent_repo.create(agent_id=HUB, user_id=user_id, name="总助手")
    try:
        yield pool, repos, user_id
    finally:
        pool.close()


def test_migration_v36_upgrade_and_sql_reentry(tmp_path: Path) -> None:
    pool = SqlitePool(tmp_path / "upgrade.sqlite")
    discover = migrate._discover
    with patch.object(
        migrate,
        "_discover",
        side_effect=lambda dialect: [
            (version, path) for version, path in discover(dialect) if version <= 36
        ],
    ):
        migrate.run_migrations(pool)
    assert migrate._current_version(pool) == 36
    old_repos = RepoBundle.from_pool(pool)
    owner = old_repos.user_repo.create(username="owner", password_hash="hash", role="admin")
    with pool.connect() as conn:
        before = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    migrate.run_migrations(pool)
    assert migrate._current_version(pool) == 39
    sql = (migrate._MIGRATIONS_DIR / "037_proactive.sql").read_text()
    with pool.connect() as conn:
        conn.executescript(sql)
        conn.executescript(sql)
        after = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    assert after - before == {
        "proactive_onboarding",
        "proactive_findings",
        "proactive_rules",
        "proactive_open_loops",
        "proactive_runs",
        "proactive_deliveries",
        "proactive_action_tokens",
    }
    row = old_repos.user_repo.get(owner)
    assert row is not None and row.username == "owner"
    pool.close()


def test_postgresql_table_and_index_parity() -> None:
    base = migrate._MIGRATIONS_DIR
    sqlite = (
        (base / "037_proactive.sql")
        .read_text()
        .removeprefix("BEGIN;\n\n")
        .removesuffix("\nCOMMIT;\n")
    )
    postgres = (base / "037_proactive.pg.sql").read_text()
    assert postgres.replace("BIGINT", "INTEGER") == sqlite


def test_run_slot_lease_and_owner_fencing(stored: Stored) -> None:
    _, repos, uid = stored
    repo = repos.proactive_repo
    first = repo.claim_run(uid, HUB, "scan:date", now=NOW, lease_seconds=60)
    assert first
    assert repo.claim_run(uid, HUB, "scan:date", now=NOW + 59, lease_seconds=60) is None
    second = repo.claim_run(uid, HUB, "scan:date", now=NOW + 60, lease_seconds=60)
    assert second and second != first
    assert not repo.finish_run(uid, HUB, first, now=NOW + 61, succeeded=True)
    assert repo.finish_run(uid, HUB, second, now=NOW + 61, succeeded=True)
    assert repo.claim_run(uid, HUB, "scan:date", now=NOW + 1000, lease_seconds=60) is None


def test_two_pool_delivery_reservations_share_the_same_daily_cap(stored: Stored) -> None:
    pool, repos, uid = stored
    second = SqlitePool(pool.path)
    peer = RepoBundle.from_pool(second).proactive_repo

    def reserve(index: int) -> str | None:
        repo = repos.proactive_repo if index % 2 else peer
        return repo.reserve_delivery(
            uid,
            HUB,
            kind="morning" if index == 0 else "weekly",
            delivery_key=f"slot:{index}",
            biz_date="2026-12-28",
            finding_ids=[],
            standalone_fingerprint=f"card:{index}",
            now=NOW,
        )

    try:
        with ThreadPoolExecutor(max_workers=5) as workers:
            results = list(workers.map(reserve, range(14)))
        assert sum(result is not None for result in results) == 8
        with pool.connect() as conn:
            assert conn.execute("SELECT COUNT(*) FROM proactive_deliveries").fetchone()[0] == 8
    finally:
        second.close()
