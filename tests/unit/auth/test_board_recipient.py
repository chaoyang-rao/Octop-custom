"""Personal board alert recipients are taken only from authenticated company identities."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from octop_gateway.models import InboundMessage
from tests.unit.auth.test_enterprise import approved, connect_transport, employee
from tests.unit.auth.test_enterprise import servers as servers

from octop.api.app import build_app
from octop.config import OctopConfig
from octop.infra.auth import enterprise
from octop.infra.auth.enterprise import FEISHU_SENDER_PATH, EnterpriseCenter, EnterpriseClient
from octop.infra.errors import OctopError

SESSION = "/api/enterprise/session"


@pytest.fixture
async def member(servers):
    server = servers("center", OctopConfig(enterprise_center_enabled=True))
    owner = await employee(server, subject="on_owner")
    await server.user_manager.set_permissions(owner.username, ["connector_enabled"])
    center = EnterpriseCenter(server)
    _, grant = await approved(center, owner)
    node = servers("node", OctopConfig(enterprise_authority_url="https://company.example"))
    local = await employee(node, subject="on_local_not_the_company_recipient")
    client = EnterpriseClient(node)
    subject = center.require_employee(owner)
    client._store_state(
        local.id,
        {"authority": client.authority, "token": grant["access_token"], "subject": subject},
    )
    return SimpleNamespace(
        server=server,
        center=center,
        owner=owner,
        token=grant["access_token"],
        node=node,
        client=client,
        uid=local.id,
        subject=subject,
    )


async def test_profile_returns_owner_only_on_explicit_authorized_request(member):
    transport = httpx.ASGITransport(app=build_app(member.server))
    async with httpx.AsyncClient(transport=transport, base_url=member.client.authority) as http:
        assert (await http.get(SESSION + "?board_recipient=true")).status_code == 401
        http.headers["Authorization"] = "Bearer " + member.token
        ordinary = await http.get(SESSION)
        assert ordinary.status_code == 200 and "on_owner" not in ordinary.text
        requested = await http.get(
            SESSION, params={"board_recipient": True, "union_id": "on_stranger", "user_id": 99}
        )
        assert requested.headers["cache-control"] == "no-store"
        assert requested.json()["subject"] == member.subject
        assert requested.json()["board_recipient"] == "on_owner"
        await member.server.user_manager.set_permissions(member.owner.username, [])
        denied = await http.get(SESSION + "?board_recipient=true")
        assert denied.status_code == 200 and not denied.json().get("board_recipient")
        assert "on_owner" not in denied.text


async def test_open_id_fallback_from_sso_is_not_a_union_id(servers):
    server = servers("center", OctopConfig(enterprise_center_enabled=True))
    owner = await employee(server, subject="ou_local_open_id")
    await server.user_manager.set_permissions(owner.username, ["connector_enabled"])
    center = EnterpriseCenter(server)
    _, grant = await approved(center, owner)
    assert not center.profile(grant["access_token"], board_recipient=True).get("board_recipient")


async def test_client_checks_bound_subject_and_live_permissions_without_a_dm(member, monkeypatch):
    transport = httpx.ASGITransport(app=build_app(member.server))
    monkeypatch.setattr(
        enterprise,
        "httpx",
        SimpleNamespace(
            AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=transport, **kwargs),
            HTTPError=httpx.HTTPError,
        ),
    )
    recipient = member.client.board_recipient
    assert await recipient(member.uid, "another-employee") is None
    assert await recipient(member.uid, member.subject) == "on_owner"
    await member.server.user_manager.set_permissions(member.owner.username, [])
    assert await recipient(member.uid, member.subject) is None
    await member.center.revoke(member.token)
    with pytest.raises(OctopError):
        await recipient(member.uid, member.subject)


async def test_legacy_center_requires_verified_private_ingress_and_live_reverification(
    member, monkeypatch
):
    # The legacy transport ignores unknown session query parameters.
    requests = connect_transport(monkeypatch, member.center)
    recipient = member.client.board_recipient
    key = f"enterprise.board_sender.{member.uid}"
    repo = member.node.services.secret_repo
    channel = SimpleNamespace(enabled=True, kind="feishu", user_id=member.uid, agent_id="expert")
    monkeypatch.setattr(member.node.services.repos.channel_repo, "get", Mock(return_value=channel))
    msg = InboundMessage(
        channel_id="owner-bot",
        channel_type="feishu",
        tenant_id="expert",
        content=[],
        metadata={
            "chat_type": "group",
            "sender_union_id": "on_owner",
            "sender_tenant_key": "company-tenant",
            "chat_id": "oc_private_chat",
        },
    )
    await member.client.authorize_feishu_sender(msg, member.uid)
    assert not repo.get(key) and await recipient(member.uid, member.subject) is None
    msg.metadata.update(chat_type="p2p", sender_union_id="on_stranger")
    with pytest.raises(OctopError):
        await member.client.authorize_feishu_sender(msg, member.uid)
    assert not repo.get(key)
    msg.metadata["sender_union_id"] = "on_owner"
    await member.client.authorize_feishu_sender(msg, member.uid)
    ciphertext = repo.get(key)
    assert ciphertext and b"on_owner" not in ciphertext and b"company-tenant" not in ciphertext
    requests.clear()
    assert await recipient(member.uid, member.subject) == "on_owner"
    assert [req.url.path for req in requests] == [SESSION, FEISHU_SENDER_PATH]
    assert json.loads(requests[-1].content) == {
        "union_id": "on_owner",
        "tenant_key": "company-tenant",
    }
    for proof in (
        {"verified": False, "subject": member.subject},
        {"verified": True, "subject": "other-account"},
    ):
        monkeypatch.setattr(member.center, "verify_feishu_sender", Mock(return_value=proof))
        assert await recipient(member.uid, member.subject) is None
    await member.server.user_manager.set_permissions(member.owner.username, [])
    requests.clear()
    assert await recipient(member.uid, member.subject) is None
    assert [req.url.path for req in requests] == [SESSION]
