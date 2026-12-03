"""Publication authenticity, bounded metadata and administrator/device separation."""

from __future__ import annotations

import base64
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from octop.infra.client_updates.catalog import ClientUpdateCatalog, initialize_signer
from octop.infra.client_updates.github import (
    companion_metadata,
    github_download_host,
    package_metadata,
)
from octop.infra.client_updates.models import (
    PLATFORMS,
    ClientPackage,
    ClientRelease,
    CompanionRelease,
    SignedRelease,
    asset_name,
    canonical,
    companion_asset_name,
    release_asset_url,
    verify_release,
)
from octop.infra.errors import OctopError
from octop.infra.mobile_access.access import MobileUser
from octop.infra.users.identity import User

ORIGIN = "https://company.example"
VERSION = "1.0.3b3.post2026111801"
TAG = "custom-1.0.3b3-20261118.1"


class Settings:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def get(self, key: str) -> str | None:
        return self.values.get(key)

    def compare_and_set(self, key: str, before: str | None, after: str) -> bool:
        if self.values.get(key) != before:
            return False
        self.values[key] = after
        return True


class Secrets:
    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}

    def get(self, key: str) -> bytes | None:
        return self.values.get(key)

    def set(self, key: str, value: bytes) -> None:
        self.values[key] = value

    def get_or_create(self, key: str, create: object) -> bytes:
        if key not in self.values:
            assert callable(create)
            self.values[key] = create()
        return self.values[key]


def packages() -> list[ClientPackage]:
    return [
        ClientPackage(
            platform=p,
            filename=asset_name(p, VERSION),
            url=release_asset_url(TAG, asset_name(p, VERSION)),
            sha256="a" * 64,
            size=100000001,
        )
        for p in PLATFORMS
    ]


@pytest.fixture
def company(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[ClientUpdateCatalog, User, dict[str, dict[str, str]]]:
    admin = User(id=1, username="publisher", role="admin", display_name="Publisher", locale="zh")
    employee = replace(admin, id=2, username="member", role="user")
    center = SimpleNamespace(require_employee=lambda user: str(user.id).zfill(64))
    monkeypatch.setattr("octop.infra.auth.enterprise.center_for", lambda server: center)
    monkeypatch.setattr("octop.infra.client_updates.catalog.center_for", lambda server: center)
    services = SimpleNamespace(
        settings_repo=Settings(),
        secret_repo=Secrets(),
        user_repo=SimpleNamespace(list=lambda **kwargs: [admin, employee]),
        audit_repo=SimpleNamespace(write=lambda **kwargs: None),
    )
    server = SimpleNamespace(
        services=services,
        user_manager=SimpleNamespace(
            get_by_id=lambda identifier: admin if identifier == 1 else employee
        ),
    )
    trust = initialize_signer(services, ORIGIN)["authorities"]
    return ClientUpdateCatalog(server), admin, trust


def publish(
    company: tuple[ClientUpdateCatalog, User, dict[str, dict[str, str]]],
    *,
    companion: bool = False,
) -> tuple[SignedRelease, ClientRelease]:
    catalog, admin, _ = company
    _, state = catalog._read()
    state["draft"] = {
        "version": VERSION,
        "tag": TAG,
        "source_commit": "b" * 40,
        "notes": "Changes",
        "packages": [p.model_dump() for p in packages()],
    }
    if companion:
        state["draft"]["companion"] = {
            "version": "0.10.0",
            "tag": TAG,
            "source_commit": "b" * 40,
            "notes": "Companion update",
            "packages": companion_packages(),
        }
    catalog.settings.compare_and_set(
        "enterprise.client_updates.catalog.v1", None, canonical(state).decode()
    )
    result = catalog.publish(admin, catalog.admin(admin)["etag"], [])
    return SignedRelease.model_validate(
        result["published"]["envelope"]
    ), ClientRelease.model_validate(result["published"]["release"])


def companion_packages() -> list[dict[str, object]]:
    return [
        {
            **p.model_dump(),
            "filename": companion_asset_name(p.platform, "0.10.0"),
            "url": release_asset_url(TAG, companion_asset_name(p.platform, "0.10.0")),
        }
        for p in packages()
    ]


def stage_companion(catalog, version="0.10.0"):
    raw, state = catalog._read()
    state["companion"]["draft"] = {
        "version": version,
        "tag": TAG,
        "source_commit": "b" * 40,
        "notes": "Companion update",
        "packages": companion_packages(),
    }
    assert catalog.settings.compare_and_set(
        "enterprise.client_updates.catalog.v1", raw, canonical(state).decode()
    )


def test_products_publish_and_withdraw_independently(company, monkeypatch):
    catalog, admin, trust = company
    desktop_envelope, desktop = publish(company)
    stage_companion(catalog)
    monkeypatch.setattr(
        "octop.infra.connectors.enterprise_catalog.EnterpriseMcpCatalog.members",
        lambda *args: [SimpleNamespace(subject="2".zfill(64))],
    )
    result = catalog.publish(
        admin, catalog.admin(admin)["etag"], ["2".zfill(64)], "octop-companion"
    )
    assert result["product"] == "octop-companion"
    envelope = SignedRelease.model_validate(result["published"]["envelope"])
    release = verify_release(envelope, ORIGIN, trust, product="octop-companion")
    assert release.version == "0.10.0"
    assert catalog.admin(admin)["published"]["envelope"] == desktop_envelope.model_dump()
    assert verify_release(desktop_envelope, ORIGIN, trust) == desktop
    assert catalog.member(admin, "octop-desktop")["companion_envelope"] is None
    employee = replace(admin, id=2)
    assert (
        catalog.member(employee, "octop-companion")["companion_envelope"] == envelope.model_dump()
    )
    withdrawn = catalog.withdraw(admin, result["etag"], "octop-companion")
    assert not withdrawn["published"]["release"]["enabled"]
    assert catalog.member(employee, "octop-companion")["envelope"] == desktop_envelope.model_dump()
    assert len(withdrawn["history"]) == 1
    with pytest.raises(OctopError):
        catalog.withdraw(admin, result["etag"])


def test_legacy_joint_release_preserves_companion_bytes_scope_and_history(company):
    catalog, admin, trust = company
    desktop_envelope, desktop = publish(company)
    companion = CompanionRelease(
        **{
            **desktop.model_dump(),
            "version": "0.10.0",
            "packages": companion_packages(),
            "allowed_subjects": ["2".zfill(64)],
        }
    )
    signed = catalog._sign(companion).model_dump()
    raw, state = catalog._read()
    state.pop("companion")
    state["published"]["companion"] = {"release": companion.model_dump(), "envelope": signed}
    state["history"][0]["companion"] = companion.model_dump()
    assert catalog.settings.compare_and_set(
        "enterprise.client_updates.catalog.v1", raw, canonical(state).decode()
    )
    before = catalog.settings.get("enterprise.client_updates.catalog.v1")
    view = catalog.admin(admin, "octop-companion")
    assert catalog.settings.get("enterprise.client_updates.catalog.v1") == before
    assert (
        view["published"]["envelope"] == signed
        and view["history"][0]["release"] == companion.model_dump()
    )
    catalog.withdraw(admin, catalog.admin(admin)["etag"])
    assert catalog.admin(admin, "octop-companion")["published"]["envelope"] == signed
    assert catalog.member(admin, "octop-desktop")["companion_envelope"] is None
    assert catalog.member(replace(admin, id=2), "octop-companion")["companion_envelope"] == signed
    assert verify_release(
        SignedRelease.model_validate(signed), ORIGIN, trust, product="octop-companion"
    ).enabled


async def test_companion_only_import_never_creates_or_publishes_desktop(company, monkeypatch):
    catalog, admin, _ = company
    raw = {
        "tag_name": TAG,
        "target_commitish": "b" * 40,
        "assets": [
            {
                "name": p["filename"],
                "size": p["size"],
                "browser_download_url": p["url"],
                "digest": "sha256:" + str(p["sha256"]),
            }
            for p in companion_packages()
        ],
    }
    monkeypatch.setattr(
        "octop.infra.client_updates.catalog.release_index", AsyncMock(return_value=[raw])
    )
    assert await catalog.releases(admin) == []
    assert (await catalog.releases(admin, "octop-companion"))[0]["version"] == "0.10.0"
    draft = await catalog.import_release(
        admin, TAG, catalog.admin(admin)["etag"], "octop-companion"
    )
    assert draft["draft"]["version"] == "0.10.0"
    assert catalog.admin(admin)["draft"] is None
    catalog.publish(admin, draft["etag"], [], "octop-companion")
    assert catalog.member(admin, "octop-desktop")["envelope"] is None
    assert catalog.member(admin, "octop-desktop")["companion_envelope"] is not None


def test_legacy_clients_receive_matching_clocks_without_changing_stored_releases(company):
    catalog, admin, trust = company
    original, _ = publish(company)
    stage_companion(catalog)
    catalog.publish(admin, catalog.admin(admin)["etag"], [], "octop-companion")
    before = catalog.settings.get("enterprise.client_updates.catalog.v1")
    legacy = catalog.member(admin)
    for key, product in [("envelope", "octop-desktop"), ("companion_envelope", "octop-companion")]:
        release = verify_release(
            SignedRelease.model_validate(legacy[key]), ORIGIN, trust, product=product
        )
        assert release.revision == legacy["revision"]
    assert catalog.settings.get("enterprise.client_updates.catalog.v1") == before
    current = catalog.member(admin, "octop-desktop")
    assert current["envelope"] == original.model_dump()
    assert current["product_revision"] < current["revision"]


def test_companion_import_requires_all_its_platforms_with_digests() -> None:
    all_packages = [p.model_dump() for p in packages()] + companion_packages()
    raw = {
        "tag_name": TAG,
        "target_commitish": "b" * 40,
        "assets": [
            {
                "name": p["filename"],
                "size": p["size"],
                "browser_download_url": p["url"],
                "digest": "sha256:" + str(p["sha256"]),
            }
            for p in all_packages
        ],
    }
    assert companion_metadata(raw)["version"] == "0.10.0"  # type: ignore[index]
    raw["assets"].pop()
    with pytest.raises(OctopError):
        companion_metadata(raw)
    raw["assets"] = raw["assets"][:3]
    assert companion_metadata(raw) is None


def test_signer_stays_private_and_is_stable(
    company: tuple[ClientUpdateCatalog, User, dict[str, dict[str, str]]],
) -> None:
    catalog, _, trust = company
    assert initialize_signer(catalog.server.services, ORIGIN)["authorities"] == trust
    assert b'"private"' not in catalog.secrets.get("enterprise.client_updates.signer.v1")
    assert not any("private" in key for key in trust[ORIGIN])


def test_signed_release_round_trip_and_tamper_detection(
    company: tuple[ClientUpdateCatalog, User, dict[str, dict[str, str]]],
) -> None:
    envelope, release = publish(company)
    trust = company[2]
    assert verify_release(envelope, ORIGIN, trust) == release
    forged = json.loads(base64.b64decode(envelope.payload))
    forged["version"] = "1.0.3b3.post2099010101"
    with pytest.raises(OctopError):
        verify_release(
            envelope.model_copy(update={"payload": base64.b64encode(canonical(forged)).decode()}),
            ORIGIN,
            trust,
        )
    with pytest.raises(OctopError):
        verify_release(envelope, "https://other.example", trust)
    with pytest.raises(OctopError):
        verify_release(envelope.model_copy(update={"key_id": "0" * 16}), ORIGIN, trust)


def test_member_and_device_cannot_publish(
    company: tuple[ClientUpdateCatalog, User, dict[str, dict[str, str]]],
) -> None:
    catalog, admin, _ = company
    for user in [
        replace(admin, role="user"),
        MobileUser(id=1, username="device", role="admin", display_name="", locale="zh"),
    ]:
        with pytest.raises(OctopError):
            catalog.admin(user)


def test_withdraw_is_signed_and_does_not_delete_history(
    company: tuple[ClientUpdateCatalog, User, dict[str, dict[str, str]]],
) -> None:
    catalog, admin, trust = company
    _, published = publish(company)
    result = catalog.withdraw(admin, catalog.admin(admin)["etag"])
    release = verify_release(
        SignedRelease.model_validate(result["published"]["envelope"]), ORIGIN, trust
    )
    assert not release.enabled and release.revision > published.revision
    assert len(result["history"]) == 1


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/a",
        "https://evil.example/a",
        "https://github.com.evil.example/a",
        "https://user:pw@github.com/a",
        "https://github.com:8080/a",
    ],
)
def test_download_host_rejects_unsafe_destinations(url: str) -> None:
    assert not github_download_host(url)


def test_release_rejects_incomplete_platforms_and_arbitrary_urls() -> None:
    release = {
        "authority": ORIGIN,
        "revision": 1,
        "version": VERSION,
        "tag": TAG,
        "source_commit": "b" * 40,
        "published_at": 1,
        "packages": packages(),
    }
    with pytest.raises(ValidationError):
        ClientRelease(**{**release, "packages": packages()[:2]})
    altered = packages()
    altered[0] = altered[0].model_copy(update={"url": "https://evil.example/installer.zip"})
    with pytest.raises(ValidationError):
        ClientRelease(**{**release, "packages": altered})


def test_repository_asset_import_requires_complete_bytes_and_digests() -> None:
    raw = {
        "tag_name": TAG,
        "target_commitish": "b" * 40,
        "assets": [
            {
                "name": p.filename,
                "size": p.size,
                "browser_download_url": p.url,
                "digest": "sha256:" + p.sha256,
            }
            for p in packages()
        ],
    }
    assert package_metadata(raw)[1] == VERSION
    raw["assets"][0]["digest"] = None  # type: ignore[index]
    with pytest.raises(OctopError):
        package_metadata(raw)


@pytest.mark.asyncio
async def test_release_options_order_by_version_not_github_position(
    company: tuple[ClientUpdateCatalog, User, dict[str, dict[str, str]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog, admin, _ = company
    versions = [
        "1.0.3b3.post2026112809",
        "1.0.3b3.post2026112703",
        "1.0.3b3.post2026112810",
        "1.0.3b10.post2026112801",
    ]
    releases = [
        {
            "tag_name": f"custom-{version}",
            "target_commitish": "b" * 40,
            "assets": [
                {
                    "name": asset_name(platform, version),
                    "size": 100000001,
                    "browser_download_url": release_asset_url(
                        f"custom-{version}", asset_name(platform, version)
                    ),
                    "digest": "sha256:" + "a" * 64,
                }
                for platform in PLATFORMS
            ],
        }
        for version in versions
    ]
    releases.insert(0, {"tag_name": "custom-incomplete"})
    monkeypatch.setattr(
        "octop.infra.client_updates.catalog.release_index", AsyncMock(return_value=releases)
    )

    options = await catalog.releases(admin)

    assert [row["version"] for row in options] == [
        "1.0.3b10.post2026112801",
        "1.0.3b3.post2026112810",
        "1.0.3b3.post2026112809",
        "1.0.3b3.post2026112703",
    ]


def test_task_gate_prevents_new_work_until_released() -> None:
    from octop.infra.agents.manager import AgentManager

    manager = AgentManager.__new__(AgentManager)
    manager._active_invocations = {}
    manager._invocation_waiters = {}
    manager._runtime_update_holds = {}
    manager._history_backfills = {}
    manager._reclaim_holds = {}
    assert manager.try_begin_application_update()
    assert not manager.try_begin_application_update()
    manager.end_application_update()
    manager._active_invocations["expert"] = 1
    assert not manager.try_begin_application_update()


def test_interrupt_update_keeps_runtime_maintenance_protected():
    from octop.infra.agents.manager import AgentManager

    manager = AgentManager.__new__(AgentManager)
    manager._active_invocations = {"expert": 1}
    manager._invocation_waiters = {"expert": 1}
    manager._runtime_update_holds = {"expert": object()}
    manager._history_backfills = {}
    manager._reclaim_holds = {}
    assert not manager.try_begin_application_update(interrupt=True)
    manager._runtime_update_holds.clear()
    assert manager.try_begin_application_update(interrupt=True)
    assert not manager.try_begin_application_update(interrupt=True)
    manager.end_application_update()
    assert not manager.try_begin_application_update()


@pytest.mark.asyncio
async def test_gate_rejects_a_turn_before_incrementing_activity() -> None:
    from octop.infra.agents.manager import AgentManager

    manager = AgentManager.__new__(AgentManager)
    manager._application_update_gate = True
    manager._active_invocations = {}
    with pytest.raises(OctopError) as error:
        await manager._begin_invocation("expert", "thread")
    assert error.value.code.value == "CLIENT_UPDATE_IN_PROGRESS"
    assert manager._active_invocations == {}
