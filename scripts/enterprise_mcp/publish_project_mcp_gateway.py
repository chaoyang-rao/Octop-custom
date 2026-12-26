#!/usr/bin/env python3
"""Move standard-operations and training-platform behind the enterprise MCP gateway.

Preserves member open permissions. Catalogue entries switch to gateway URLs with
company-identity auth; upstream targets keep the existing HTTPS team-mcp bridges.
Run on the enterprise center host with the live OCTOP_HOME and PYTHONPATH.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from types import SimpleNamespace
from urllib.parse import urlsplit

from octop.cli.support.db import open_cli_services
from octop.infra.connectors.enterprise_catalog import CatalogEntry, EnterpriseMcpCatalog
from octop.infra.connectors.enterprise_mcp_gateway import PROJECT_ENTRY_IDS, TARGETS_KEY
from octop.infra.connectors.enterprise_mcp_protocol import gateway_url
from octop.infra.enterprise_resources.member_access import ACCESS_KEY
from octop.infra.users.manager import UserManager

_ENTRIES = (
    (
        "standard-operations",
        "标准运营系统 MCP",
        "查询线上标准、规则、模板和已登记的线上素材。经企业网关按成员开放权限使用，上游沿用服务器绑定的只读业务会话。",
    ),
    (
        "training-platform",
        "培训管理平台 MCP",
        "查询培训业务及权限范围内的数据。经企业网关按成员开放权限使用，上游沿用服务器绑定的只读业务会话。",
    ),
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--admin-user-id", type=int, required=True)
    admin_user_id = parser.parse_args().admin_user_id
    with open_cli_services() as services:
        server = SimpleNamespace(
            services=services,
            config=services.config,
            paths=services.paths,
            user_manager=UserManager(services),
            app_runtime=None,
        )
        asyncio.run(server.user_manager.boot())
        owner = server.user_manager.get_by_id(admin_user_id)
        if owner is None or not owner.is_admin:
            raise RuntimeError("Unable to verify the intended enterprise administrator")
        origin = os.environ["OCTOP_MCP_ACCOUNT_ORIGIN"].rstrip("/")
        address = urlsplit(origin)
        policy = services.settings_repo.get(ACCESS_KEY)
        if (
            not policy
            or address.scheme != "https"
            or not address.hostname
            or address.username is not None
            or address.path
            or address.query
            or address.fragment
        ):
            raise RuntimeError("Expected the configured enterprise gateway and member policy")
        for entry_id in PROJECT_ENTRY_IDS:
            prefix = "OCTOP_PROJECT_AUTH_" + entry_id.upper().replace("-", "_")
            if not os.environ.get(prefix + "_ORIGIN", "").startswith("https://"):
                raise RuntimeError(f"Missing {prefix}_ORIGIN")
            if len(os.environ.get(prefix + "_DELEGATION_SECRET", "")) < 32:
                raise RuntimeError(f"Missing {prefix}_DELEGATION_SECRET")
        if not os.environ.get("OCTOP_PROJECT_MCP_SERVICE_SUBJECT", "").strip():
            raise RuntimeError("Missing OCTOP_PROJECT_MCP_SERVICE_SUBJECT")

        catalog = EnterpriseMcpCatalog(server)
        before = catalog.get_admin(owner)
        if before.draft.entries != before.published.entries:
            raise RuntimeError("Publish or discard the unpublished MCP catalogue draft first")

        raw = services.settings_repo.get(TARGETS_KEY)
        current = json.loads(raw or "[]")
        by_id = {row["entry_id"]: row for row in current}
        targets = []
        for entry_id, display_name, description in _ENTRIES:
            target = CatalogEntry(
                entry_id=entry_id,
                display_name=display_name,
                description=description,
                url=origin + "/team-mcp/" + entry_id,
                auth_kind="bearer",
                enabled=True,
            )
            data = target.model_dump(mode="json")
            existing = by_id.get(entry_id)
            if existing is not None and existing != data:
                raise RuntimeError(f"Preserve the existing gateway target for {entry_id}")
            targets.append(data)
            by_id[entry_id] = data
        updated_targets = [by_id[row["entry_id"]] for row in current]
        for entry_id, _, _ in _ENTRIES:
            if not any(row["entry_id"] == entry_id for row in updated_targets):
                updated_targets.append(by_id[entry_id])
        serialized = json.dumps(updated_targets, ensure_ascii=False)
        if serialized != (raw or "[]"):
            if not services.settings_repo.compare_and_set(TARGETS_KEY, raw, serialized):
                raise RuntimeError("The gateway configuration changed. Retry after reloading.")
            services.audit_repo.write(
                actor=owner.username,
                action="enterprise.mcp.gateway.configure",
                target=TARGETS_KEY,
                payload=json.dumps(sorted(PROJECT_ENTRY_IDS)),
            )

        next_entries = []
        for entry in before.draft.entries:
            match = next((row for row in _ENTRIES if row[0] == entry.entry_id), None)
            if match is None:
                next_entries.append(entry)
                continue
            entry_id, display_name, description = match
            next_entries.append(
                entry.model_copy(
                    update={
                        "display_name": display_name,
                        "description": description,
                        "url": gateway_url(origin, entry_id),
                        "auth_kind": "none",
                        "enabled": True,
                        "allowed_subjects": [],
                    }
                )
            )
        if {e.entry_id for e in next_entries} != {e.entry_id for e in before.draft.entries}:
            raise RuntimeError("Refusing to add or remove unrelated catalogue entries")
        if next_entries == before.draft.entries:
            published = before
        else:
            draft = catalog.save_draft(owner, next_entries, before.etag)
            published = catalog.publish(owner, draft.etag)

        assert services.settings_repo.get(ACCESS_KEY) == policy
        after = catalog.get_admin(owner)
        for entry_id, _, _ in _ENTRIES:
            entry = next(row for row in after.published.entries if row.entry_id == entry_id)
            assert entry.url == gateway_url(origin, entry_id)
            assert entry.auth_kind == "none"
            assert entry.enabled
            assert entry.allowed_subjects == []
            targets = json.loads(services.settings_repo.get(TARGETS_KEY) or "[]")
            target = next(row for row in targets if row["entry_id"] == entry_id)
            assert target["url"] == origin + "/team-mcp/" + entry_id
            assert target["auth_kind"] == "bearer"
        print(
            json.dumps(
                {
                    "revision": published.published.revision,
                    "entry_ids": sorted(PROJECT_ENTRY_IDS),
                    "member_policy_preserved": True,
                    "auth_kind": "none",
                    "gateway": True,
                },
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    main()
