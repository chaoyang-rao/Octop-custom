"""Integration tests for per-(user, agent) brief preferences, subscriptions, and dry-run API."""

from __future__ import annotations

import json
import time

import httpx
import pytest

from octop.infra.db.repos.thread_messages import ThreadMessageInput
from octop.infra.server import OctopServer
from tests.support.auth import create_user, resolve_user_id


@pytest.mark.asyncio
async def test_user_briefs_api_strict_isolation_and_lifecycle(
    env_with_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], str],
) -> None:
    client, srv, admin_auth, agent_id = env_with_agent
    assert srv.services is not None

    # Share the agent so both Alice and Bob can legitimately talk to it.
    res_share = await client.patch(
        f"/api/agents/{agent_id}",
        headers=admin_auth,
        json={"is_shared": True},
    )
    assert res_share.status_code == 200

    alice_auth = await create_user(client, admin_auth, username="alice_brief")
    bob_auth = await create_user(client, admin_auth, username="bob_brief")
    alice_id = await resolve_user_id(client, admin_auth, "alice_brief")
    bob_id = await resolve_user_id(client, admin_auth, "bob_brief")

    # Seed 3 similar queries for Alice so incremental extraction promotes a suggestion.
    now = int(time.time())
    repos = srv.services.repos
    for i, text in enumerate(
        [
            "帮我查一下昨天 外部供应商交付时效",
            "查一下 2026-12-22 外部供应商交付时效",
            "查一下上周 外部供应商交付时效",
        ],
        start=1,
    ):
        tid = f"thr_api_alice_{i}"
        repos.thread_repo.insert(
            thread_id=tid,
            agent_id=agent_id,
            user_id=alice_id,
            channel_type="dashboard",
            session_key=f"{agent_id}:dashboard:{alice_id}:dm",
            title=text[:20],
            last_active=now - i * 3600,
        )
        repos.thread_message_repo.append_if_ready(
            tid,
            [
                ThreadMessageInput(
                    message_id=f"{tid}:h1",
                    role="human",
                    message_json=json.dumps({"type": "human", "data": {"content": text}}),
                    created_at=now - i * 3600,
                ),
                ThreadMessageInput(
                    message_id=f"{tid}:a1",
                    role="ai",
                    message_json=json.dumps(
                        {
                            "type": "ai",
                            "data": {
                                "content": "结论：外部供应商平均交付时效 2.75 天，数据截至 2026-12-25。",
                                "tool_calls": [
                                    {
                                        "id": f"tc_{i}",
                                        "name": "corp_spms_query_metrics",
                                        "args": {
                                            "startDate": "2026-12-18",
                                            "endDate": "2026-12-24",
                                        },
                                    }
                                ],
                            },
                        }
                    ),
                    created_at=now - i * 3600 + 2,
                ),
            ],
        )

    # Alice runs extraction and sees her suggestion.
    ext = await client.post(f"/api/agents/{agent_id}/briefs/extract", headers=alice_auth)
    assert ext.status_code == 200
    assert ext.json()["digests_inserted"] == 3
    assert ext.json()["newly_suggested"] == 1

    alice_list = (
        await client.get(f"/api/agents/{agent_id}/briefs/subscriptions", headers=alice_auth)
    ).json()
    assert len(alice_list["suggested"]) == 1
    sub_id = alice_list["suggested"][0]["subscription_id"]

    # Bob sees ZERO of Alice's digests/suggestions and CANNOT access as_user=alice or confirm Alice's sub.
    bob_list = (
        await client.get(f"/api/agents/{agent_id}/briefs/subscriptions", headers=bob_auth)
    ).json()
    assert bob_list["suggested"] == []
    assert bob_list["subscribed"] == []
    assert bob_list["digest_count"] == 0

    forbid_as_user = await client.get(
        f"/api/agents/{agent_id}/briefs/subscriptions?as_user={alice_id}",
        headers=bob_auth,
    )
    assert forbid_as_user.status_code == 403

    bob_confirm_alice = await client.post(
        f"/api/agents/{agent_id}/briefs/subscriptions/{sub_id}/confirm",
        headers=bob_auth,
    )
    assert bob_confirm_alice.status_code == 404

    # Alice confirms subscription, updates preferences, and runs dry-run preview.
    conf = await client.post(
        f"/api/agents/{agent_id}/briefs/subscriptions/{sub_id}/confirm",
        headers=alice_auth,
    )
    assert conf.status_code == 200
    assert conf.json()["status"] == "subscribed"

    upd = await client.put(
        f"/api/agents/{agent_id}/briefs/preferences",
        headers=alice_auth,
        json={
            "daily_brief_enabled": True,
            "push_time": "08:30",
            "weekdays_only": True,
            "only_on_anomaly": False,
            "delivery_channel": "feishu",
            "preferences": {"style": "结论优先", "focus_topics": ["交付时效"]},
        },
    )
    assert upd.status_code == 200
    assert upd.json()["daily_brief_enabled"] is True
    assert upd.json()["user_edited"] is True

    # Bob's preferences remain untouched (default disabled).
    bob_pref = (
        await client.get(f"/api/agents/{agent_id}/briefs/preferences", headers=bob_auth)
    ).json()
    assert bob_pref["user_id"] == bob_id
    assert bob_pref["daily_brief_enabled"] is False
    assert bob_pref["preferences"] == {}

    # Dry-run preview returns rendered brief without pushing.
    dry = await client.post(
        f"/api/agents/{agent_id}/briefs/dry-run",
        headers=alice_auth,
        json={"dry_run": True, "live": False},
    )
    assert dry.status_code == 200
    body = dry.json()
    assert body["status"] == "dry_run"
    assert body["delivered"] is False
    assert "_time_meta" in body["brief_text"]
    assert "直接回复本消息即可继续追问" in body["brief_text"]
    assert body["preview"]["preference"] == "偏好已应用：结论优先"
    assert body["preview"]["expert_name"]
    assert body["preview"]["sections"][0]["metrics"][0]["title"]
    assert "_time_meta" not in body["preview"]["notes"][0]
    assert len(body["preview"]["notes"]) == 1
    assert len(body["preview"]["notes"][0]) <= 45

    # Reject dry_run=false and bad push_time.
    bad_dry = await client.post(
        f"/api/agents/{agent_id}/briefs/dry-run",
        headers=alice_auth,
        json={"dry_run": False},
    )
    assert bad_dry.status_code == 400

    bad_time = await client.put(
        f"/api/agents/{agent_id}/briefs/preferences",
        headers=alice_auth,
        json={"push_time": "25:99"},
    )
    assert bad_time.status_code == 422

    # P1-6: Admin ?as_user=<alice_id> succeeds on shared expert (even though Alice is not owner).
    admin_as_alice = await client.get(
        f"/api/agents/{agent_id}/briefs/subscriptions?as_user={alice_id}",
        headers=admin_auth,
    )
    assert admin_as_alice.status_code == 200
    assert admin_as_alice.json()["user_id"] == alice_id
    assert len(admin_as_alice.json()["subscribed"]) == 1

    admin_dry_alice = await client.post(
        f"/api/agents/{agent_id}/briefs/dry-run?as_user={alice_id}",
        headers=admin_auth,
        json={"dry_run": True, "live": False},
    )
    assert admin_dry_alice.status_code == 200
    assert admin_dry_alice.json()["user_id"] == alice_id

    # Admin ?as_user=<bob_id> on a private (non-shared) agent is rejected with 403.
    unshare = await client.patch(
        f"/api/agents/{agent_id}",
        headers=admin_auth,
        json={"is_shared": False},
    )
    assert unshare.status_code == 200
    admin_as_bob_private = await client.get(
        f"/api/agents/{agent_id}/briefs/subscriptions?as_user={bob_id}",
        headers=admin_auth,
    )
    assert admin_as_bob_private.status_code == 403
