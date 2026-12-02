#!/usr/bin/python3
"""Add the shared 数巢 transport while preserving the deployed member policy.

Pass a staged copy of the currently deployed release, never an older checkout.
Every replacement requires its exact previous context before writing anything.
"""

import argparse
import ast
from pathlib import Path


def replace_once(value, old, new):
    assert value.count(old) == 1, f"Review changed deployment context: {old[:100]}"
    return value.replace(old, new, 1)


def patched_files(root):
    paths = {
        "gateway": root / "octop/infra/connectors/enterprise_mcp_gateway.py",
        "catalog": root / "octop/infra/connectors/enterprise_catalog.py",
        "router": root / "octop/api/routers/enterprise_mcp_admin.py",
        "device": root / "octop/infra/mobile_access/access.py",
    }
    texts = {name: path.read_text() for name, path in paths.items()}
    value = texts["gateway"]
    for old, new in [
        ("from octop.infra.errors import ErrorCode, OctopError", "from octop.infra.crypto.fernet import decrypt_str\nfrom octop.infra.errors import ErrorCode, OctopError"),
        ('SUPPORTED = frozenset({"aftersales-quality", "quota-workbench", "negative-profit"})',
         'SUPPORTED = frozenset({"aftersales-quality", "quota-workbench", "negative-profit", "shuchao"})\nSHUCHAO_SECRET_KEY = "enterprise.mcp.gateway.shuchao.bridge"'),
        ('                "negative-profit": "none",', '                "negative-profit": "none",\n                "shuchao": "none",'),
        ('                path = "aftersales" if entry.entry_id == "aftersales-quality" else "workbench"',
         '                path = {"aftersales-quality": "aftersales", "quota-workbench": "workbench", "shuchao": "shuchao"}[entry.entry_id]'),
        ('if entry_id == "negative-profit":', 'if entry_id in {"negative-profit", "shuchao"}:'),
        ('if entry_id != "negative-profit"', 'if entry_id not in {"negative-profit", "shuchao"}'),
        ('    async def _upstream_headers(\n        self, user: User, target: CatalogEntry, record: dict[str, Any]\n    ) -> dict[str, str]:\n',
         '    async def _upstream_headers(\n        self, user: User, target: CatalogEntry, record: dict[str, Any]\n    ) -> dict[str, str]:\n'
         '        if target.entry_id == "shuchao":\n'
         '            def bridge_header() -> dict[str, str]:\n'
         '                blob = self.secrets.get(SHUCHAO_SECRET_KEY)\n'
         '                if blob is None:\n'
         '                    raise OctopError.localized(ErrorCode.ENTERPRISE_UNAVAILABLE)\n'
         '                token = decrypt_str(self.secrets, SHUCHAO_SECRET_KEY + ".fernet", blob)\n'
         '                return {"Authorization": "Bearer " + token}\n'
         '            return await asyncio.to_thread(bridge_header)\n'),
    ]:
        value = replace_once(value, old, new)
    texts["gateway"] = value
    texts["catalog"] = replace_once(texts["catalog"], "                for e in source\n", '                for e in source\n                if e.entry_id != "shuchao" or not is_gateway_entry(e, origin)\n')
    texts["router"] = replace_once(texts["router"], "entries: list[CatalogEntry] = Field(max_length=3)", "entries: list[CatalogEntry] = Field(max_length=4)")
    texts["device"] = replace_once(texts["device"], 'grants/(?:aftersales-quality|quota-workbench|negative-profit)', 'grants/(?:aftersales-quality|quota-workbench|negative-profit|shuchao)')
    for value in texts.values():
        ast.parse(value)
    return {paths[name]: value for name, value in texts.items()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release", type=Path)
    options = parser.parse_args()
    for path, value in patched_files(options.release).items():
        path.write_text(value)
        print(path.relative_to(options.release))
