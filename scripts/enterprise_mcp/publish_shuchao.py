#!/usr/bin/env python3
"""Publish the prepared shared transport for the verified owner only.

Run with the enterprise center stopped, its current configuration and the
staged release on PYTHONPATH. Read the independent bridge secret from stdin;
never read or copy the upstream 数巢 access/refresh credentials.
"""

import asyncio
import json
import os
import sys
from types import SimpleNamespace

from octop.cli.support.db import open_cli_services
from octop.infra.auth.enterprise import center_for
from octop.infra.connectors.enterprise_catalog import CatalogEntry, EnterpriseMcpCatalog
from octop.infra.connectors.enterprise_mcp_gateway import SHUCHAO_SECRET_KEY, gateway_for
from octop.infra.connectors.enterprise_mcp_protocol import gateway_url
from octop.infra.crypto.fernet import encrypt_str
from octop.infra.users.manager import UserManager


def main():
    print("READY_FOR_BRIDGE_TOKEN", flush=True)
    token = sys.stdin.read().strip()
    assert len(token) >= 32
    with open_cli_services() as services:
        server = SimpleNamespace(
            services=services,
            config=services.config,
            paths=services.paths,
            user_manager=UserManager(services),
            app_runtime=None,
        )
        asyncio.run(server.user_manager.boot())
        owner = server.user_manager.get_by_id(1)
        assert owner is not None and owner.is_admin and owner.label == "饶朝洋"
        subject = center_for(server).require_employee(owner)
        catalog = EnterpriseMcpCatalog(server)
        state = catalog.get_admin(owner)
        assert state.draft.entries == state.published.entries, "Preserve the administrator's unpublished draft"
        assert all(entry.entry_id != "shuchao" for entry in state.published.entries)
        gateway = gateway_for(server)
        targets = list(gateway.targets().values())
        origin = "https://120.79.0.171:18443"
        target = CatalogEntry(
            entry_id="shuchao", display_name="数巢", url=origin + "/team-mcp/shuchao"
        )
        gateway.configure(owner, [*targets, target])
        services.secret_repo.set(
            SHUCHAO_SECRET_KEY,
            encrypt_str(services.secret_repo, SHUCHAO_SECRET_KEY + ".fernet", token),
        )
        entry = target.model_copy(update={
            "url": gateway_url(origin, "shuchao"),
            "allowed_subjects": [subject],
            "description": "检索数仓表与报表、查看字段、只读查询。复用服务器既有数巢会话，无需本地登录数巢；数据范围按共享数巢账号权限，成员使用受企业授权控制。",
        })
        draft = catalog.save_draft(owner, [*state.draft.entries, entry], state.etag)
        published = catalog.publish(owner, draft.etag)
        assert any(e.entry_id == "shuchao" for e in catalog.snapshot_for(owner).entries)

        async def smoke_grants():
            return [await gateway.issue(owner, "shuchao", "none") for _ in range(2)]

        # Temporary member-only grants for live SDK validation; removed after testing.
        path = services.paths.root / ".shuchao-smoke-grants.json"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            json.dump(asyncio.run(smoke_grants()), stream)
        print(json.dumps({
            "revision": published.published.revision,
            "entry_id": "shuchao",
            "enabled_for_user_ids": [owner.id],
            "entry_count": len(published.published.entries),
            "upstream_credentials_distributed": False,
        }, ensure_ascii=False))


if __name__ == "__main__":
    main()
