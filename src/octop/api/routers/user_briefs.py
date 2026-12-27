"""Per-(user, agent) preferences, confirmed brief subscriptions, and daily brief dry-run API.

Strictly isolated to the authenticated user (admins may optionally specify ``as_user``).
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from octop.api.common.agent import require_agent_row
from octop.api.deps import current_user, get_server
from octop.infra.briefs.card import BriefPresentation
from octop.infra.briefs.extractor import UserBriefExtractor
from octop.infra.briefs.normalize import normalize_question_template
from octop.infra.briefs.proactive_card import VALID_PROACTIVE_FINDING_STATUSES
from octop.infra.briefs.runner import (
    DailyBriefService,
    agent_can_host_brief_hub,
    parse_hhmm,
)
from octop.infra.db.repos.user_briefs import (
    VALID_DELIVERY_CHANNELS,
    VALID_SUBSCRIPTION_STATUSES,
    UserBriefPushLogRow,
    UserBriefSubscriptionRow,
    UserExpertPreferenceRow,
    merge_hub_preference_keys,
)
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.users.groups import expert_visible_to

router = APIRouter()


def _resolve_target_user_id(
    *,
    agent_id: str,
    user: Any,
    as_user: int | None,
    server: Any,
) -> int:
    """Validate agent access and strictly resolve the scoped ``user_id``.

    Admins may inspect/preview a shared expert on behalf of any user who has
    visibility to that expert (``expert_visible_to``), not only the expert owner.
    """
    if as_user is not None and as_user != user.id:
        if not user.is_admin:
            raise OctopError(ErrorCode.FORBIDDEN, "as_user requires admin")
        assert server.app_runtime is not None
        row = server.app_runtime.agent_registry.get_row(agent_id)
        if row is None:
            raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {agent_id!r} not found")
        target = server.user_manager.get_by_id(as_user)
        if target is None:
            raise OctopError(ErrorCode.NOT_FOUND, f"user {as_user} not found")
        if not expert_visible_to(
            server.services.repos,
            row,
            user_id=target.id,
            is_admin=(str(getattr(target, "role", "") or "") == "admin"),
        ):
            raise OctopError(ErrorCode.FORBIDDEN, "agent not accessible to target user")
        return int(target.id)
    require_agent_row(agent_id, user=user, as_user=None, server=server)
    return int(user.id)


def _brief_service_for(server: Any) -> DailyBriefService:
    rt = getattr(server, "app_runtime", None)
    existing = getattr(rt, "daily_brief_service", None)
    if isinstance(existing, DailyBriefService):
        return existing
    return DailyBriefService(
        repos=server.services.repos,
        gateway=getattr(rt, "gateway", None),
        agent_manager=getattr(rt, "agent_registry", None),
        timezone=server.services.config.default_timezone,
    )


def _pref_to_dict(row: UserExpertPreferenceRow, *, timezone: str) -> dict[str, Any]:
    return {
        "user_id": row.user_id,
        "agent_id": row.agent_id,
        "preferences": row.preferences,
        "daily_brief_enabled": row.daily_brief_enabled,
        "push_time": row.push_time,
        "weekdays_only": row.weekdays_only,
        "only_on_anomaly": row.only_on_anomaly,
        "delivery_channel": row.delivery_channel,
        "user_edited": row.user_edited,
        "timezone": timezone,
        "updated_at": row.updated_at,
    }


def _sub_to_dict(row: UserBriefSubscriptionRow) -> dict[str, Any]:
    return {
        "subscription_id": row.subscription_id,
        "user_id": row.user_id,
        "agent_id": row.agent_id,
        "template_key": row.template_key,
        "template_title": row.template_title,
        "canonical_prompt": row.canonical_prompt,
        "tool_blueprint": row.tool_blueprint,
        "hit_count": row.hit_count,
        "last_asked_at": row.last_asked_at,
        "status": row.status,
        "suggested_at": row.suggested_at,
        "confirmed_at": row.confirmed_at,
        "last_pushed_at": row.last_pushed_at,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _push_log_to_dict(row: UserBriefPushLogRow | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "push_id": row.push_id,
        "biz_date": row.biz_date,
        "status": row.status,
        "delivery_channel": row.delivery_channel,
        "session_key": row.session_key,
        "summary_preview": row.summary_preview,
        "created_at": row.created_at,
    }


class BriefDryRunResponse(BaseModel):
    user_id: int
    agent_id: str
    biz_date: str
    status: str
    delivered: bool
    dry_run: bool
    has_anomaly: bool
    delivery_channel: str
    session_key: str
    brief_text: str
    items: list[dict[str, Any]]
    error: str | None
    preview: BriefPresentation | None = Field(
        default=None, description="Structured brief headline, metric sections, and watermark notes."
    )


class UserBriefPreferenceBody(BaseModel):
    """Update per-(user, agent) expression preferences and daily brief schedule."""

    preferences: dict[str, Any] | None = Field(
        default=None,
        description="Structured style/perspective preferences (e.g. style, focus_topics, notes).",
    )
    daily_brief_enabled: bool | None = Field(
        default=None, description="Enable daily proactive brief push."
    )
    push_time: str | None = Field(
        default=None, description="Daily push time in HH:MM (server timezone)."
    )
    weekdays_only: bool | None = Field(default=None, description="Push on Mon-Fri only when true.")
    only_on_anomaly: bool | None = Field(
        default=None, description="Skip push when all subscribed metrics are stable."
    )
    delivery_channel: str | None = Field(
        default=None, description="Delivery channel: auto, feishu, or web."
    )

    @field_validator("push_time")
    @classmethod
    def _validate_push_time(cls, v: str | None) -> str | None:
        if v is None:
            return None
        parse_hhmm(v)
        return v.strip()

    @field_validator("delivery_channel")
    @classmethod
    def _validate_channel(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip().lower()
        if cleaned not in VALID_DELIVERY_CHANNELS:
            raise ValueError(f"delivery_channel must be one of {sorted(VALID_DELIVERY_CHANNELS)}")
        return cleaned


class ManualSubscriptionBody(BaseModel):
    """Manually add a confirmed daily brief topic for the current user and expert."""

    template_title: str = Field(..., min_length=2, max_length=80)
    canonical_prompt: str = Field(..., min_length=4, max_length=300)
    tool_blueprint: list[dict[str, Any]] | None = None


class DryRunBriefBody(BaseModel):
    """Trigger a single dry-run daily brief preview without pushing to IM/web."""

    dry_run: bool = Field(default=True, description="Must remain true for preview runs.")
    live: bool = Field(
        default=False,
        description="When true, run the live agent read-only as the current user; otherwise preview from沉淀摘要.",
    )
    include_suggested: bool = Field(
        default=True,
        description="Fallback to suggested items during preview when nothing is subscribed yet.",
    )


@router.get(
    "/agents/{agent_id}/briefs/preferences",
    summary="Get personal expert preferences and daily brief settings",
)
async def get_brief_preferences(
    agent_id: str,
    as_user: int | None = Query(default=None),
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    uid = _resolve_target_user_id(agent_id=agent_id, user=user, as_user=as_user, server=server)
    pref = server.services.repos.user_brief_repo.get_preference(uid, agent_id)
    return _pref_to_dict(pref, timezone=server.services.config.default_timezone)


@router.put(
    "/agents/{agent_id}/briefs/preferences",
    summary="Update personal expert preferences and daily brief settings",
)
async def put_brief_preferences(
    agent_id: str,
    body: UserBriefPreferenceBody,
    as_user: int | None = Query(default=None),
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    uid = _resolve_target_user_id(agent_id=agent_id, user=user, as_user=as_user, server=server)
    preferences = body.preferences
    if preferences is not None:
        current = server.services.repos.user_brief_repo.get_preference(uid, agent_id)
        preferences = merge_hub_preference_keys(current.preferences, preferences)
        if preferences.get("brief_hub_mode"):
            agent_row = server.services.repos.agent_repo.get(agent_id)
            if not agent_can_host_brief_hub(agent_row, uid):
                raise OctopError(
                    ErrorCode.FORBIDDEN,
                    "brief_hub_mode is only allowed on an enabled unshared expert or team owned by this user",
                )
    updated = server.services.repos.user_brief_repo.upsert_preference(
        user_id=uid,
        agent_id=agent_id,
        preferences=preferences,
        daily_brief_enabled=body.daily_brief_enabled,
        push_time=body.push_time,
        weekdays_only=body.weekdays_only,
        only_on_anomaly=body.only_on_anomaly,
        delivery_channel=body.delivery_channel,
        user_edited=True if body.preferences is not None else None,
    )
    return _pref_to_dict(updated, timezone=server.services.config.default_timezone)


@router.get(
    "/agents/{agent_id}/briefs/subscriptions",
    summary="List suggested and subscribed daily brief items for the current user",
)
async def list_brief_subscriptions(
    agent_id: str,
    status: str | None = Query(default=None),
    as_user: int | None = Query(default=None),
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    uid = _resolve_target_user_id(agent_id=agent_id, user=user, as_user=as_user, server=server)
    if status is not None and status not in VALID_SUBSCRIPTION_STATUSES:
        raise HTTPException(status_code=400, detail=f"invalid status: {status!r}")
    repo = server.services.repos.user_brief_repo
    items = repo.list_subscriptions(uid, agent_id, status=status)
    suggested = [_sub_to_dict(r) for r in items if r.status == "suggested"]
    subscribed = [_sub_to_dict(r) for r in items if r.status == "subscribed"]
    return {
        "user_id": uid,
        "agent_id": agent_id,
        "items": [_sub_to_dict(r) for r in items],
        "suggested": suggested,
        "subscribed": subscribed,
        "digest_count": repo.count_digests(uid, agent_id),
        "latest_push": _push_log_to_dict(repo.latest_push_log(uid, agent_id)),
    }


@router.post(
    "/agents/{agent_id}/briefs/subscriptions",
    summary="Manually add a confirmed daily brief subscription",
)
async def create_brief_subscription(
    agent_id: str,
    body: ManualSubscriptionBody,
    as_user: int | None = Query(default=None),
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    uid = _resolve_target_user_id(agent_id=agent_id, user=user, as_user=as_user, server=server)
    norm = normalize_question_template(body.canonical_prompt) or normalize_question_template(
        body.template_title
    )
    if norm is None:
        raise HTTPException(status_code=400, detail="prompt is too short to form a template")
    row = server.services.repos.user_brief_repo.create_manual_subscription(
        user_id=uid,
        agent_id=agent_id,
        template_key=norm.template_key,
        template_title=body.template_title.strip(),
        canonical_prompt=body.canonical_prompt.strip(),
        tool_blueprint=body.tool_blueprint,
    )
    return _sub_to_dict(row)


@router.post(
    "/agents/{agent_id}/briefs/subscriptions/{subscription_id}/confirm",
    summary="Confirm a suggested brief template into the daily brief",
)
async def confirm_brief_subscription(
    agent_id: str,
    subscription_id: str,
    as_user: int | None = Query(default=None),
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    uid = _resolve_target_user_id(agent_id=agent_id, user=user, as_user=as_user, server=server)
    row = server.services.repos.user_brief_repo.set_subscription_status(
        user_id=uid,
        agent_id=agent_id,
        subscription_id=subscription_id,
        status="subscribed",
    )
    if row is None:
        raise OctopError(ErrorCode.NOT_FOUND, "subscription not found")
    return _sub_to_dict(row)


@router.post(
    "/agents/{agent_id}/briefs/subscriptions/{subscription_id}/dismiss",
    summary="Dismiss a suggested brief template so it is not recommended again",
)
async def dismiss_brief_subscription(
    agent_id: str,
    subscription_id: str,
    as_user: int | None = Query(default=None),
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    uid = _resolve_target_user_id(agent_id=agent_id, user=user, as_user=as_user, server=server)
    row = server.services.repos.user_brief_repo.set_subscription_status(
        user_id=uid,
        agent_id=agent_id,
        subscription_id=subscription_id,
        status="dismissed",
    )
    if row is None:
        raise OctopError(ErrorCode.NOT_FOUND, "subscription not found")
    return _sub_to_dict(row)


@router.post(
    "/agents/{agent_id}/briefs/subscriptions/{subscription_id}/toggle",
    summary="Toggle a subscription between subscribed and paused candidate",
)
async def toggle_brief_subscription(
    agent_id: str,
    subscription_id: str,
    as_user: int | None = Query(default=None),
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    uid = _resolve_target_user_id(agent_id=agent_id, user=user, as_user=as_user, server=server)
    repo = server.services.repos.user_brief_repo
    existing = repo.get_subscription(uid, agent_id, subscription_id)
    if existing is None:
        raise OctopError(ErrorCode.NOT_FOUND, "subscription not found")
    next_status = "candidate" if existing.status == "subscribed" else "subscribed"
    row = repo.set_subscription_status(
        user_id=uid,
        agent_id=agent_id,
        subscription_id=subscription_id,
        status=next_status,
    )
    assert row is not None
    return _sub_to_dict(row)


@router.delete(
    "/agents/{agent_id}/briefs/subscriptions/{subscription_id}",
    summary="Delete a daily brief subscription owned by the current user",
)
async def delete_brief_subscription(
    agent_id: str,
    subscription_id: str,
    as_user: int | None = Query(default=None),
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    uid = _resolve_target_user_id(agent_id=agent_id, user=user, as_user=as_user, server=server)
    deleted = server.services.repos.user_brief_repo.delete_subscription(
        user_id=uid,
        agent_id=agent_id,
        subscription_id=subscription_id,
    )
    if not deleted:
        raise OctopError(ErrorCode.NOT_FOUND, "subscription not found")
    return {"deleted": True, "subscription_id": subscription_id}


@router.post(
    "/agents/{agent_id}/briefs/extract",
    summary="Run incremental query digest & suggestion extraction for this user and expert",
)
async def extract_brief_digests(
    agent_id: str,
    window_days: int = Query(default=14, ge=1, le=90),
    threshold: int = Query(default=3, ge=1, le=20),
    as_user: int | None = Query(default=None),
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    uid = _resolve_target_user_id(agent_id=agent_id, user=user, as_user=as_user, server=server)
    extractor = UserBriefExtractor(server.services.db, server.services.repos.user_brief_repo)
    stats = await asyncio.to_thread(
        extractor.extract_incremental,
        user_id=uid,
        agent_id=agent_id,
        window_days=window_days,
        threshold=threshold,
    )
    return {
        "user_id": uid,
        "agent_id": agent_id,
        "threads_scanned": stats.threads_scanned,
        "messages_scanned": stats.messages_scanned,
        "digests_inserted": stats.digests_inserted,
        "subscriptions_updated": stats.subscriptions_updated,
        "newly_suggested": stats.newly_suggested,
        "preferences_updated": stats.preferences_updated,
    }


@router.post(
    "/agents/{agent_id}/briefs/dry-run",
    summary="Preview today's daily brief without pushing to Feishu or web",
    response_model=BriefDryRunResponse,
)
async def dry_run_brief(
    agent_id: str,
    body: DryRunBriefBody | None = None,
    as_user: int | None = Query(default=None),
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> BriefDryRunResponse:
    uid = _resolve_target_user_id(agent_id=agent_id, user=user, as_user=as_user, server=server)
    payload = body or DryRunBriefBody()
    if not payload.dry_run:
        raise HTTPException(status_code=400, detail="dry-run endpoint only accepts dry_run=true")
    svc = _brief_service_for(server)
    res = await svc.run_for_user_agent(
        user_id=uid,
        agent_id=agent_id,
        dry_run=True,
        use_live_agent=payload.live,
        include_suggested_in_dry_run=payload.include_suggested,
    )
    return BriefDryRunResponse.model_validate(res, from_attributes=True)


def _proactive_repo_for(server: Any) -> Any:
    repo = getattr(server, "proactive_repo", None)
    if repo is not None:
        return repo
    services = getattr(server, "services", None)
    repos = getattr(services, "repos", None)
    return getattr(repos, "proactive_repo", None)


def _serialize_proactive_record(item: Any) -> dict[str, Any]:
    if isinstance(item, Mapping):
        return dict(item)
    if dataclasses.is_dataclass(item) and not isinstance(item, type):
        return dataclasses.asdict(item)
    if hasattr(item, "model_dump") and callable(item.model_dump):
        dumped = item.model_dump()
        if isinstance(dumped, Mapping):
            return dict(dumped)
    return {k: v for k, v in vars(item).items() if not k.startswith("_")}


async def _invoke_repo_method(
    repo: Any, method_names: tuple[str, ...], **kwargs: Any
) -> tuple[bool, Any]:
    for name in method_names:
        fn = getattr(repo, name, None)
        if not callable(fn):
            continue
        sig = inspect.signature(fn)
        params = sig.parameters
        accepts_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        call_kwargs = kwargs if accepts_varkw else {k: v for k, v in kwargs.items() if k in params}
        res = fn(**call_kwargs)
        if inspect.isawaitable(res):
            res = await res
        return True, res
    return False, None


@router.get(
    "/briefs/proactive/findings",
    summary="List proactive advisor findings for the current user",
)
async def list_proactive_findings(
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    uid = int(user.id)
    if status is not None and status not in VALID_PROACTIVE_FINDING_STATUSES:
        raise HTTPException(status_code=400, detail=f"invalid status: {status!r}")
    repo = _proactive_repo_for(server)
    if repo is None:
        return {"user_id": uid, "available": False, "items": []}
    found, raw_items = await _invoke_repo_method(
        repo,
        ("list_findings", "list_user_findings"),
        user_id=uid,
        status=status,
        limit=limit,
    )
    if not found or not raw_items:
        return {"user_id": uid, "available": found, "items": []}
    items: list[dict[str, Any]] = []
    for raw in raw_items:
        rec = _serialize_proactive_record(raw)
        if "user_id" in rec and rec["user_id"] is not None and int(rec["user_id"]) != uid:
            continue
        items.append(rec)
    return {"user_id": uid, "available": True, "items": items[:limit]}


@router.get(
    "/briefs/proactive/rules",
    summary="List proactive advisor mute/exclusion rules for the current user",
)
async def list_proactive_rules(
    active_only: bool = Query(default=True),
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    uid = int(user.id)
    repo = _proactive_repo_for(server)
    if repo is None:
        return {"user_id": uid, "available": False, "items": []}
    found, raw_items = await _invoke_repo_method(
        repo,
        ("list_rules", "list_mute_rules"),
        user_id=uid,
        active_only=active_only,
    )
    if not found or not raw_items:
        return {"user_id": uid, "available": found, "items": []}
    items: list[dict[str, Any]] = []
    for raw in raw_items:
        rec = _serialize_proactive_record(raw)
        if "user_id" in rec and rec["user_id"] is not None and int(rec["user_id"]) != uid:
            continue
        items.append(rec)
    return {"user_id": uid, "available": True, "items": items}


@router.delete(
    "/briefs/proactive/rules/{rule_id}",
    summary="Restore a muted category or excluded business source in one click",
)
async def delete_proactive_rule(
    rule_id: str,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    uid = int(user.id)
    repo = _proactive_repo_for(server)
    if repo is None:
        raise HTTPException(status_code=503, detail="proactive advisor service unavailable")
    found, deleted = await _invoke_repo_method(
        repo,
        ("delete_rule", "restore_rule", "delete_mute_rule"),
        user_id=uid,
        rule_id=rule_id,
    )
    if not found:
        raise HTTPException(status_code=503, detail="proactive advisor service unavailable")
    if not deleted:
        raise OctopError(ErrorCode.NOT_FOUND, "proactive rule not found")
    return {"restored": True, "deleted": True, "rule_id": rule_id, "user_id": uid}
