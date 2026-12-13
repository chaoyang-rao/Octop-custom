"""Register the protected Category Ops upstream and save unpublished drafts."""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
from types import SimpleNamespace
from urllib.parse import urlsplit

from octop.cli.support.db import open_cli_services
from octop.infra.connectors.enterprise_catalog import CatalogEntry, EnterpriseMcpCatalog
from octop.infra.connectors.enterprise_mcp_gateway import TARGETS_KEY
from octop.infra.connectors.enterprise_mcp_protocol import gateway_url
from octop.infra.enterprise_resources.catalog import ResourceCatalog
from octop.infra.enterprise_resources.member_access import ACCESS_KEY
from octop.infra.enterprise_resources.models import ResourceDefinition, ResourceFile
from octop.infra.users.manager import UserManager

MCP_ID = "category-ops"
EXPERT_ID = "category-ops-expert"
SOUL = """# 品类运营专家

通过品类运营平台 MCP 查询和解读手机、数码及全品类的经营指标、看板、供应链、维修体验、售后质量和 P1 负毛利占比。可查询平台的每日总结和策略库，提供后续建议。

- 明确品类、统计区间和分析维度。用户没给日期且平台有默认区间时，使用默认区间并在结果中写明。指标名称不确定时先查 `metric_catalog`，维度或阈值不确定时查 `query_config`。
- 用 `data_status` 核对数据截止日期。优先引用平台返回的本期、上期、环比、走势和阈值。沿用平台口径和单位；数据缺失、未同步或查询失败时如实说明。
- 用 `query_drill` 分组聚合定位差异，用 `quality_daily` 查售后质量趋势，按需读取策略记录和平台每日总结。给出结论、证据、统计口径和下一步建议，区分平台事实与分析判断。
- 本专家负责查询和分析。用户需要调整策略、上传同步数据、修改权限或配置时，提供操作建议供有权限的人审核执行。
"""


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
        mcp = EnterpriseMcpCatalog(server)
        experts = ResourceCatalog(server)
        mcp_before, experts_before = mcp.get_admin(owner), experts.admin(owner)
        policy = services.settings_repo.get(ACCESS_KEY)
        origin = os.environ["OCTOP_MCP_ACCOUNT_ORIGIN"].rstrip("/")
        address = urlsplit(origin)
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
        target = CatalogEntry(
            entry_id=MCP_ID, display_name="品类运营平台", url=origin + "/team-mcp/category-ops"
        )
        entry = target.model_copy(
            update={
                "url": gateway_url(origin, MCP_ID),
                "enabled": False,
                "description": "查经营指标、供应链、维修体验、售后质量、P1 负毛利占比、每日总结与策略库。通过企业成员授权访问。",
            }
        )
        expert = ResourceDefinition(
            resource_id=EXPERT_ID,
            kind="expert",
            display_name="品类运营专家",
            enabled=False,
            description="依据品类运营平台指标分析经营表现、维修质量与业务变化，查阅每日总结和策略记录。",
            mcp_refs=[MCP_ID],
            files=[
                ResourceFile(
                    path="SOUL.md", content_base64=base64.b64encode(SOUL.encode()).decode()
                )
            ],
        )
        old_entry = next((row for row in mcp_before.draft.entries if row.entry_id == MCP_ID), None)
        old_expert = next(
            (row for row in experts_before.draft if row.resource_id == EXPERT_ID), None
        )
        if any(row.entry_id == MCP_ID for row in mcp_before.published.entries) or any(
            row.resource_id == EXPERT_ID for row in experts_before.published.entries
        ):
            raise RuntimeError("Preserve the existing published resources")
        if old_entry and old_entry != entry:
            raise RuntimeError("Preserve the existing MCP draft")
        if old_expert and (
            old_expert.digest != expert.content_digest()
            or old_expert.enabled
            or old_expert.allowed_subjects
        ):
            raise RuntimeError("Preserve the existing expert draft")

        raw = services.settings_repo.get(TARGETS_KEY)
        current = json.loads(raw or "[]")
        existing = next((row for row in current if row["entry_id"] == MCP_ID), None)
        target_data = target.model_dump(mode="json")
        if existing is not None and existing != target_data:
            raise RuntimeError("Preserve the existing Category Ops gateway target")
        if existing is None:
            updated = json.dumps([*current, target_data], ensure_ascii=False)
            if not services.settings_repo.compare_and_set(TARGETS_KEY, raw, updated):
                raise RuntimeError(
                    "The gateway configuration changed. Read it again before retrying."
                )
            services.audit_repo.write(
                actor=owner.username,
                action="enterprise.mcp.gateway.configure",
                target=TARGETS_KEY,
                payload=json.dumps([MCP_ID]),
            )
        if old_entry is None:
            mcp.save_draft(owner, [*mcp_before.draft.entries, entry], mcp_before.etag)
        if old_expert is None:
            experts.save_entry(owner, expert, experts_before.etag)

        mcp_after, experts_after = mcp.get_admin(owner), experts.admin(owner)
        assert mcp_after.published == mcp_before.published
        assert experts_after.published == experts_before.published
        assert services.settings_repo.get(ACCESS_KEY) == policy
        assert next(row for row in mcp_after.draft.entries if row.entry_id == MCP_ID) == entry
        assert (
            next(row for row in experts_after.draft if row.resource_id == EXPERT_ID).digest
            == expert.content_digest()
        )
        print(
            json.dumps(
                {
                    "mcp_draft": entry.entry_id,
                    "expert_draft": expert.resource_id,
                    "expert_mcp_refs": expert.mcp_refs,
                    "enabled": False,
                    "published_revisions": [
                        mcp_after.published.revision,
                        experts_after.published.revision,
                    ],
                    "member_policy_preserved": True,
                },
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    main()
