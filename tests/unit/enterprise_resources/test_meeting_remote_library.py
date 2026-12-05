from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import httpx
import pytest

from octop.infra.errors import ErrorCode, OctopError
from octop.infra.knowledge import meeting_vault

TOKEN = "omv_fixture-test-token"


async def test_manifest_releases_its_one_request_read_grant():
    user = SimpleNamespace(id=42)
    manifest = {"name": "部门会议知识库", "files": []}
    client = SimpleNamespace(
        meeting_vault_request=AsyncMock(side_effect=[{"token": TOKEN}, {}]),
        _remote=AsyncMock(return_value=manifest),
    )
    assert await meeting_vault.read_company_meeting_library(client, user) == manifest
    client._remote.assert_awaited_once_with("GET", "/integrations/obsidian/manifest", token=TOKEN)
    assert client.meeting_vault_request.await_args_list == [
        call(user, "token"),
        call(user, "revoke", {"token": TOKEN}),
    ]


@pytest.mark.parametrize("status", [200, 403, 404])
async def test_document_preserves_member_errors_and_revokes_grant(monkeypatch, status):
    user = SimpleNamespace(id=42)
    client = SimpleNamespace(
        authority="https://company.example",
        meeting_vault_request=AsyncMock(side_effect=[{"token": TOKEN}, {}]),
    )

    def upstream(request):
        assert request.url.path == "/integrations/obsidian/documents/private-doc"
        assert request.headers["authorization"] == "Bearer " + TOKEN
        return httpx.Response(status, text="private transcript")

    http_client = httpx.AsyncClient
    monkeypatch.setattr(
        meeting_vault.httpx,
        "AsyncClient",
        lambda **kwargs: http_client(transport=httpx.MockTransport(upstream), **kwargs),
    )
    if status == 200:
        assert await meeting_vault.read_company_meeting_library(client, user, "private-doc") == {
            "text": "private transcript"
        }
    else:
        with pytest.raises(OctopError) as error:
            await meeting_vault.read_company_meeting_library(client, user, "private-doc")
        assert error.value.code == (
            ErrorCode.ENTERPRISE_ACCESS_DENIED if status == 403 else ErrorCode.KNOWLEDGE_NOT_FOUND
        )
        assert TOKEN not in str(error.value)
    client.meeting_vault_request.assert_awaited_with(user, "revoke", {"token": TOKEN})
