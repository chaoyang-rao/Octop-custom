"""Administrator publication and revocable, signed company desktop releases."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from packaging.version import Version

from octop.infra.auth.enterprise import center_for
from octop.infra.client_updates.github import companion_metadata, package_metadata, release_index
from octop.infra.client_updates.models import (
    ClientRelease,
    CompanionRelease,
    DeviceReport,
    Product,
    SignedRelease,
    canonical,
    failure,
    fingerprint,
)
from octop.infra.connectors.enterprise_catalog import EnterpriseMcpCatalog
from octop.infra.crypto.fernet import decrypt_json, encrypt_json
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.users.identity import User

CATALOG_KEY = "enterprise.client_updates.catalog.v1"
SIGNER_KEY = "enterprise.client_updates.signer.v1"
REPORTS_KEY = "enterprise.client_updates.reports.v1"
_PURPOSE = "enterprise_client_update_signer"


def initialize_signer(services: Any, authority: str) -> dict[str, Any]:
    """Deployment-only bootstrap. Export public material, never the private key."""
    repo = services.secret_repo
    raw = repo.get(SIGNER_KEY)
    if raw is None:
        key = Ed25519PrivateKey.generate()
        material = {
            "authority": authority.rstrip("/"),
            "private": base64.b64encode(
                key.private_bytes(
                    serialization.Encoding.Raw,
                    serialization.PrivateFormat.Raw,
                    serialization.NoEncryption(),
                )
            ).decode(),
        }
        repo.set(SIGNER_KEY, encrypt_json(repo, _PURPOSE, material))
    else:
        material = decrypt_json(repo, _PURPOSE, raw)
        if material["authority"] != authority.rstrip("/"):
            raise failure(ErrorCode.CLIENT_UPDATE_INTEGRITY)
    key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(material["private"]))
    public = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    key_id = hashlib.sha256(public).hexdigest()[:16]
    return {
        "schema_version": 1,
        "authorities": {material["authority"]: {key_id: base64.b64encode(public).decode()}},
    }


class ClientUpdateCatalog:
    def __init__(self, server: Any) -> None:
        self.server = server
        self.settings = server.services.settings_repo
        self.secrets = server.services.secret_repo
        self.center = center_for(server)

    def _admin(self, user: User) -> None:
        EnterpriseMcpCatalog(self.server)._admin(user)

    def _read(self) -> tuple[str | None, dict[str, Any]]:
        raw = self.settings.get(CATALOG_KEY)
        try:
            state = (
                json.loads(raw)
                if raw
                else {"revision": 0, "draft": None, "published": None, "history": []}
            )
            if not isinstance(state, dict) or not isinstance(state["revision"], int):
                raise ValueError
            if "companion" not in state:
                state["companion"] = {
                    "draft": (state.get("draft") or {}).get("companion"),
                    "published": (state.get("published") or {}).get("companion"),
                    "history": [
                        {"release": row["companion"], "published_by": row["published_by"]}
                        for row in state["history"]
                        if row.get("companion")
                    ],
                }
            return raw, state
        except (ValueError, KeyError, TypeError):
            raise failure() from None

    def _sign(self, release: ClientRelease) -> SignedRelease:
        raw = self.secrets.get(SIGNER_KEY)
        if raw is None:
            raise failure(ErrorCode.CLIENT_UPDATE_NOT_CONFIGURED)
        try:
            material = decrypt_json(self.secrets, _PURPOSE, raw)
            if material["authority"] != release.authority:
                raise ValueError
            key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(material["private"]))
            public = key.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            )
            data = canonical(release.model_dump(mode="json"))
            return SignedRelease(
                key_id=hashlib.sha256(public).hexdigest()[:16],
                payload=base64.b64encode(data).decode(),
                signature=base64.b64encode(key.sign(data)).decode(),
            )
        except (ValueError, KeyError, TypeError):
            raise failure(ErrorCode.CLIENT_UPDATE_INTEGRITY) from None

    def _origin(self) -> str:
        raw = self.secrets.get(SIGNER_KEY)
        if raw is None:
            raise failure(ErrorCode.CLIENT_UPDATE_NOT_CONFIGURED)
        return str(decrypt_json(self.secrets, _PURPOSE, raw)["authority"])

    @staticmethod
    def _view(state: dict[str, Any], product: Product) -> dict[str, Any]:
        return state["companion"] if product == "octop-companion" else state

    def _save(
        self,
        user: User,
        raw: str | None,
        state: dict[str, Any],
        action: str,
        product: Product = "octop-desktop",
    ) -> dict[str, Any]:
        if not self.settings.compare_and_set(CATALOG_KEY, raw, canonical(state).decode()):
            raise failure(ErrorCode.CLIENT_UPDATE_CONFLICT)
        self.server.services.audit_repo.write(
            actor=user.username,
            action="enterprise.client_updates." + action,
            target=CATALOG_KEY,
            payload=canonical({"revision": state["revision"], "product": product}).decode(),
        )
        return self.admin(user, product)

    def admin(self, user: User, product: Product = "octop-desktop") -> dict[str, Any]:
        self._admin(user)
        raw, state = self._read()
        view = self._view(state, product)
        reports = json.loads(self.settings.get(REPORTS_KEY) or "{}")
        users = {
            row.id: row.display_name or row.username
            for row in self.server.services.user_repo.list()
        }
        return {
            "etag": fingerprint(raw),
            "product": product,
            "revision": state["revision"],
            "signing_configured": bool(self.secrets.get(SIGNER_KEY)),
            "draft": view["draft"],
            "published": view["published"],
            "history": view["history"],
            "devices": [
                {**value, "display_name": users.get(value["user_id"], "")}
                for value in reports.values()
            ],
        }

    async def releases(
        self, user: User, product: Product = "octop-desktop"
    ) -> list[dict[str, Any]]:
        await asyncio.to_thread(self._admin, user)
        result: list[dict[str, Any]] = []
        for row in await release_index():
            try:
                if product == "octop-companion":
                    metadata = companion_metadata(row)
                    if metadata:
                        result.append(
                            {key: value for key, value in metadata.items() if key != "packages"}
                        )
                else:
                    tag, version, commit, _, notes = package_metadata(row)
                    result.append(
                        {"tag": tag, "version": version, "source_commit": commit, "notes": notes}
                    )
            except (OctopError, ValueError, TypeError, KeyError):
                continue
        return sorted(result, key=lambda row: Version(row["version"]), reverse=True)

    async def import_release(
        self,
        user: User,
        tag: str,
        expected_etag: str,
        product: Product = "octop-desktop",
    ) -> dict[str, Any]:
        await asyncio.to_thread(self._admin, user)
        raw, state = await asyncio.to_thread(self._read)
        if fingerprint(raw) != expected_etag:
            raise failure(ErrorCode.CLIENT_UPDATE_CONFLICT)
        chosen = next((row for row in await release_index() if row.get("tag_name") == tag), None)
        if chosen is None:
            raise failure()
        if product == "octop-companion":
            draft = companion_metadata(chosen)
            if draft is None:
                raise failure()
        else:
            tag, version, commit, packages, notes = package_metadata(chosen)
            draft = {
                "version": version,
                "tag": tag,
                "source_commit": commit,
                "notes": notes,
                "packages": [item.model_dump(mode="json") for item in packages],
            }
        self._view(state, product)["draft"] = draft
        return await asyncio.to_thread(self._save, user, raw, state, "import", product)

    def publish(
        self,
        user: User,
        expected_etag: str,
        allowed_subjects: list[str],
        product: Product = "octop-desktop",
    ) -> dict[str, Any]:
        self._admin(user)
        raw, state = self._read()
        if fingerprint(raw) != expected_etag:
            raise failure(ErrorCode.CLIENT_UPDATE_CONFLICT)
        view = self._view(state, product)
        if not view["draft"]:
            raise failure()
        draft = dict(view["draft"])
        draft.pop("companion", None)
        eligible = {item.subject for item in EnterpriseMcpCatalog(self.server).members(user)}
        if not set(allowed_subjects) <= eligible:
            raise failure()
        for previous in view["history"]:
            value = previous["release"]
            if Version(draft["version"]) < Version(value["version"]):
                raise failure(ErrorCode.CLIENT_UPDATE_CONFLICT)
            if draft["version"] == value["version"] and draft["packages"] != value["packages"]:
                raise failure(ErrorCode.CLIENT_UPDATE_INTEGRITY)
        release_type = CompanionRelease if product == "octop-companion" else ClientRelease
        release = release_type(
            **draft,
            authority=self._origin(),
            revision=state["revision"] + 1,
            published_at=int(time.time()),
            allowed_subjects=allowed_subjects,
        )
        view["published"] = {
            "release": release.model_dump(mode="json"),
            "envelope": self._sign(release).model_dump(mode="json"),
        }
        view["history"] = [
            {"release": release.model_dump(mode="json"), "published_by": user.username},
            *view["history"],
        ][:30]
        state["revision"] = release.revision
        return self._save(user, raw, state, "publish", product)

    def withdraw(
        self, user: User, expected_etag: str, product: Product = "octop-desktop"
    ) -> dict[str, Any]:
        self._admin(user)
        raw, state = self._read()
        view = self._view(state, product)
        if fingerprint(raw) != expected_etag or view["published"] is None:
            raise failure(ErrorCode.CLIENT_UPDATE_CONFLICT)
        release_type = CompanionRelease if product == "octop-companion" else ClientRelease
        release = release_type.model_validate(view["published"]["release"]).model_copy(
            update={"enabled": False, "revision": state["revision"] + 1}
        )
        view["published"] = {
            "release": release.model_dump(mode="json"),
            "envelope": self._sign(release).model_dump(mode="json"),
        }
        state["revision"] = release.revision
        return self._save(user, raw, state, "withdraw", product)

    def member(self, user: User, product: Product | None = None) -> dict[str, Any]:
        subject = self.center.require_employee(user)
        _, state = self._read()

        def envelope(selected: Product) -> dict[str, Any] | None:
            published = self._view(state, selected)["published"]
            if not published:
                return None
            allowed = published["release"]["allowed_subjects"]
            if allowed and subject not in allowed:
                return None
            if product is not None:
                return dict(published["envelope"])
            # Older clients require both envelopes to match the catalog clock.
            # Keep that read-only projection out of the independent stored streams.
            release_type = CompanionRelease if selected == "octop-companion" else ClientRelease
            release = release_type.model_validate(published["release"]).model_copy(
                update={"revision": state["revision"]}
            )
            return self._sign(release).model_dump(mode="json")

        return {
            "revision": state["revision"],
            "product_revision": (
                (self._view(state, product)["published"] or {})
                .get("release", {})
                .get("revision", state["revision"])
                if product
                else None
            ),
            "envelope": envelope("octop-desktop"),
            "companion_envelope": envelope("octop-companion"),
        }

    def report(self, user: User, token: str, report: DeviceReport) -> dict[str, bool]:
        profile = self.center.profile(token)
        session = self.center.devices.authenticate(token)
        if session.user_id != user.id or session.scopes != ("enterprise",):
            raise failure(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        device_id = profile["device_id"]
        if report.product == "octop-companion":
            device_id += ":octop-companion"
        value = {
            **report.model_dump(mode="json"),
            "device_id": device_id,
            "user_id": user.id,
            "last_seen_at": int(time.time()),
        }
        for _ in range(5):
            raw = self.settings.get(REPORTS_KEY)
            reports = json.loads(raw or "{}")
            if device_id not in reports and len(reports) >= 10000:
                raise failure()
            previous = reports.get(device_id)
            reports[device_id] = value
            if self.settings.compare_and_set(REPORTS_KEY, raw, canonical(reports).decode()):
                if (
                    previous is None
                    or previous.get("phase") != value["phase"]
                    or previous.get("current_version") != value["current_version"]
                ):
                    self.server.services.audit_repo.write(
                        actor=user.username,
                        action="enterprise.client_updates.report",
                        target=device_id,
                        payload=canonical(report.model_dump(mode="json")).decode(),
                    )
                return {"ok": True}
        raise failure(ErrorCode.CLIENT_UPDATE_CONFLICT)
