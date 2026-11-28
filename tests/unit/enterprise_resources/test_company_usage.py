"""Company usage windows, privacy, metering accuracy and export-source consistency."""

from dataclasses import replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from test_inference import configured, request

from octop.api.routers.companion import CompanyUsageSummary
from octop.infra.db.repos import company_model_usage
from octop.infra.enterprise_resources.company_usage import CompanyUsageAnalysis
from octop.infra.enterprise_resources.inference_node import company_model_usage as proxy_usage
from octop.infra.errors import OctopError
from octop.infra.mobile_access.access import authorize_device_path
from octop.infra.users.identity import Role


def stamp(value):
    return int(datetime.fromisoformat(value).timestamp())


def record(company, monkeypatch, user, ts, tokens=10, model="model-a", estimated=False):
    monkeypatch.setattr(company_model_usage, "now_ts", lambda: ts)
    company.center.services.repos.company_model_usage_repo.record(
        user_id=user.id,
        model=model,
        request_id=f"record-{user.id}-{ts}-{model}",
        input_tokens=tokens,
        output_tokens=2,
        source="dora_model_estimate" if estimated else "dora_model",
    )


def test_local_dates_and_equal_previous_period_keep_daily_and_totals_consistent(
    company, monkeypatch
):
    monkeypatch.setattr(
        "octop.infra.enterprise_resources.company_usage.time.time",
        lambda: stamp("2026-11-21T04:00:00+00:00"),
    )
    record(company, monkeypatch, company.alice, stamp("2026-11-19T15:59:59+00:00"), 999)
    record(
        company, monkeypatch, company.alice, stamp("2026-11-19T16:00:00+00:00"), 20, estimated=True
    )
    record(company, monkeypatch, company.bob, stamp("2026-11-20T15:59:59+00:00"), 40)
    record(company, monkeypatch, company.bob, stamp("2026-11-20T16:00:00+00:00"), 777)
    result = CompanyUsageAnalysis(company.center).summary(
        company.admin, start=date(2026, 11, 20), end=date(2026, 11, 20)
    )
    assert result["range_start"] == stamp("2026-11-19T16:00:00+00:00")
    assert result["range_end"] - result["range_start"] == 86400
    assert result["previous_end"] - result["previous_start"] == 86400
    assert result["totals"]["total_tokens"] == 64
    assert result["totals"]["estimated_requests"] == 1
    assert sum(row["total_tokens"] for row in result["daily"]) == 64
    assert result["calendar"] == ["2026-11-20"]
    assert {row["day"] for row in result["previous_daily"]} == {"2026-11-20"}
    assert result["timezone"] == "Asia/Shanghai" and result["utc_offset"] == "UTC+08:00"
    CompanyUsageSummary.model_validate(result)


def test_dst_uses_real_calendar_boundaries_and_equal_elapsed_comparison(company, monkeypatch):
    monkeypatch.setattr(
        company.center,
        "services",
        replace(
            company.center.services,
            config=replace(company.center.services.config, default_timezone="America/New_York"),
        ),
    )
    monkeypatch.setattr(
        "octop.infra.enterprise_resources.company_usage.time.time",
        lambda: stamp("2026-03-10T12:00:00+00:00"),
    )
    result = CompanyUsageAnalysis(company.center).summary(
        company.admin, start=date(2026, 3, 8), end=date(2026, 3, 8)
    )
    assert result["range_end"] - result["range_start"] == 23 * 3600
    assert result["previous_end"] - result["previous_start"] == 23 * 3600
    assert result["rows"] == []


@pytest.mark.parametrize(
    "start,end",
    [
        (date(2026, 11, 20), None),
        (date(2026, 11, 21), date(2026, 11, 20)),
        (date(2025, 1, 1), date(2026, 11, 20)),
        (date(2099, 1, 1), date(2099, 1, 2)),
    ],
)
def test_rejects_partial_reversed_oversized_and_future_ranges(company, start, end):
    with pytest.raises(OctopError):
        CompanyUsageAnalysis(company.center).summary(company.admin, start=start, end=end)


def test_self_scope_and_estimate_drilldown_cannot_be_expanded_by_client_roles(company, monkeypatch):
    now = int(datetime.now(UTC).timestamp())
    for who in (company.alice, company.bob):
        record(company, monkeypatch, who, now - 5, estimated=True)
    analysis = CompanyUsageAnalysis(company.center)
    fake_admin = replace(company.alice, role=Role.ADMIN)
    own = analysis.summary(fake_admin)
    assert own["scope"] == "self"
    assert {row["user_id"] for row in own["rows"] + own["daily"]} == {company.alice.id}
    details = analysis.estimates(fake_admin, now - 10, now + 1)
    assert details["total"] == 1 and details["rows"][0]["user_id"] == company.alice.id
    assert set(details["rows"][0]) == {
        "request_id",
        "ts",
        "user_id",
        "model",
        "member_name",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "source",
    }
    with pytest.raises(OctopError):
        analysis.estimates(fake_admin, now - 10, now + 1, member_id=company.bob.id)


def test_estimate_pagination_and_filters_preserve_actual_records(company, monkeypatch):
    now = int(datetime.now(UTC).timestamp())
    for index in range(4):
        record(company, monkeypatch, company.alice, now - index - 1, estimated=index != 0)
    analysis = CompanyUsageAnalysis(company.center)
    page = analysis.estimates(company.admin, now - 10, now + 1, model="model-a", offset=1, limit=1)
    assert page["total"] == 3 and len(page["rows"]) == 1
    assert page["rows"][0]["ts"] == now - 3
    assert analysis.estimates(company.admin, now - 10, now + 1, offset=20)["total"] == 3
    assert analysis.estimates(company.admin, now - 10, now + 1, model="other")["rows"] == []


def test_lifetime_quota_is_independent_of_the_selected_window(company, monkeypatch):
    now = int(datetime.now(UTC).timestamp())
    record(company, monkeypatch, company.alice, now - 90 * 86400, tokens=80)
    company.center.services.user_policy_repo.set(company.alice.id, "token_quota", "100")
    result = CompanyUsageAnalysis(company.center).summary(company.admin, days=1)
    assert result["totals"]["total_tokens"] == 0
    assert result["quotas"] == [
        {"user_id": company.alice.id, "member_name": company.alice.label, "quota": 100, "used": 82}
    ]


async def test_remote_proxy_encodes_custom_windows_and_details_without_changing_identity(
    company, monkeypatch
):
    from octop.infra.enterprise_resources import inference_node

    client = SimpleNamespace(
        _state=lambda uid: {"token": "fixture-personal-token"}, _remote=AsyncMock(return_value={})
    )
    monkeypatch.setattr(inference_node, "client_for", lambda server: client)
    await proxy_usage(
        company.nodes[0].server, company.nodes[0].user, 30, date(2026, 1, 1), date(2026, 1, 2)
    )
    assert "start=2026-01-01&end=2026-01-02" in client._remote.call_args.args[1]
    await proxy_usage(
        company.nodes[0].server,
        company.nodes[0].user,
        30,
        estimates={"since": 1, "until": 2, "model": "a&b"},
    )
    assert "model=a%26b" in client._remote.call_args.args[1]
    assert client._remote.call_args.kwargs == {"token": "fixture-personal-token"}


async def test_remote_management_shortcut_is_pinned_to_the_configured_center(company, monkeypatch):
    from octop.infra.enterprise_resources import inference_node

    client = SimpleNamespace(
        authority="https://company.example",
        _state=lambda uid: {"token": "fixture-personal-token"},
        _remote=AsyncMock(
            return_value={
                "can_manage_members": True,
                "management_url": "https://untrusted.invalid/",
            }
        ),
    )
    monkeypatch.setattr(inference_node, "client_for", lambda server: client)
    result = await proxy_usage(company.nodes[0].server, company.nodes[0].user, 30)
    assert (
        result["management_url"]
        == "https://company.example/enterprise/admin?tab=users&usersTab=local"
    )
    client._remote.return_value = {"can_manage_members": False}
    assert (await proxy_usage(company.nodes[0].server, company.nodes[0].user, 30))[
        "management_url"
    ] is None


def test_estimate_device_path_is_read_only_and_not_available_to_companion_only_grants():
    path = "/api/enterprise/companion/inference/usage/estimates"
    authorize_device_path(SimpleNamespace(scopes=("enterprise",)), path, "GET")
    for scopes, method in [(("enterprise",), "POST"), (("companion",), "GET")]:
        with pytest.raises(OctopError):
            authorize_device_path(
                SimpleNamespace(scopes=scopes, kind="device", user_id=1), path, method
            )


@pytest.mark.parametrize(
    "usage,estimated",
    [
        ({"prompt_tokens": 7}, True),
        ({"prompt_tokens": None, "completion_tokens": 4}, True),
        ({"prompt_tokens": 7, "completion_tokens": 4}, False),
        ({"prompt_tokens": 0, "completion_tokens": 0}, False),
    ],
)
async def test_partial_upstream_metering_is_estimated_without_losing_valid_counts(
    company, usage, estimated
):
    service = configured(company)
    service.transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"choices": [], "usage": usage})
    )
    reply = await service.open(company.alice, "chat/completions", request())
    await reply.json()
    summary = service.usage(company.alice, 30)
    assert summary["totals"]["estimated_requests"] == int(estimated)
    if isinstance(usage.get("prompt_tokens"), int):
        assert summary["totals"]["input_tokens"] == usage["prompt_tokens"]
    if isinstance(usage.get("completion_tokens"), int):
        assert summary["totals"]["output_tokens"] == usage["completion_tokens"]
