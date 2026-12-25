"""Personal alert definitions, live checks and delivery history."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel

from octop.api.deps import get_server, require_permission
from octop.infra.connectors.board_formula import BoardMonitor, MonitorInput, Reading
from octop.infra.connectors.board_monitor_chat import (
    MonitorChatInput,
    MonitorProposal,
    plan_monitor,
)
from octop.infra.connectors.board_monitors import (
    BoardMonitors,
    DeliverySettings,
    Inbox,
    monitors_for,
)
from octop.infra.text_assist import require_host_models
from octop.infra.users.identity import User

router = APIRouter(prefix="/boards/monitors")
Member = Annotated[User, Depends(require_permission("connector_enabled"))]


def _service(response: Response, server: Any = Depends(get_server)) -> BoardMonitors:
    response.headers["Cache-Control"] = "no-store"
    return monitors_for(server)


Service = Annotated[BoardMonitors, Depends(_service)]


class Switch(BaseModel, extra="forbid"):
    enabled: bool


class ConfirmMonitor(BaseModel, extra="forbid"):
    previous: MonitorInput
    input: MonitorInput


@router.post(
    "/plan",
    summary="Propose a board metric or alert from a conversation",
    description="Uses the member's existing cards and monitor settings. Reads live data for the preview, without saving or notifying.",
    response_model_exclude_none=True,
)
async def plan(
    body: MonitorChatInput, user: Member, service: Service, server: Any = Depends(get_server)
) -> MonitorProposal:
    return await plan_monitor(body, user, service, require_host_models(server))


@router.post(
    "/{monitor_id}/apply",
    summary="Apply a confirmed proposal if its original rule is still current",
)
async def apply(
    monitor_id: str, body: ConfirmMonitor, user: Member, service: Service
) -> BoardMonitor:
    return await service.save(user, body.input, monitor_id, previous=body.previous)


@router.get("", summary="List my metrics, alert rules and recent events")
async def monitors(user: Member, service: Service) -> list[BoardMonitor]:
    return await service.list_rules(user)


@router.get("/inbox", summary="Count unread in-app board alerts and return the latest")
async def inbox(user: Member, service: Service) -> Inbox:
    return await service.inbox(user)


@router.get("/settings", summary="Read my quiet-hour delivery settings")
async def delivery_settings(user: Member, service: Service) -> DeliverySettings:
    return await service.settings(user)


@router.put("/settings", summary="Save my quiet-hour delivery settings")
async def save_delivery_settings(
    body: DeliverySettings, user: Member, service: Service
) -> DeliverySettings:
    return await service.save_settings(user, body)


@router.post(
    "/preview", summary="Calculate a metric on live personal data without notifying or saving"
)
async def preview(body: MonitorInput, user: Member, service: Service) -> Reading:
    return await service.preview(user, body)


@router.post(
    "",
    summary="Save a metric and optionally start scheduled checks",
    description="Enabled alerts use the owner's connected Feishu bot, falling back to a private in-app notification.",
)
async def create(body: MonitorInput, user: Member, service: Service) -> BoardMonitor:
    return await service.save(user, body)


@router.put("/{monitor_id}", summary="Edit my metric and alert settings")
async def update(
    monitor_id: str, body: MonitorInput, user: Member, service: Service
) -> BoardMonitor:
    return await service.save(user, body, monitor_id)


@router.post("/{monitor_id}/check", summary="Check an enabled metric now and deliver any new alert")
async def check(monitor_id: str, user: Member, service: Service) -> BoardMonitor:
    return await service.check(user, monitor_id)


@router.post("/{monitor_id}/toggle", summary="Pause or resume a personal metric")
async def toggle(monitor_id: str, body: Switch, user: Member, service: Service) -> BoardMonitor:
    return await service.toggle(user, monitor_id, body.enabled)


@router.post("/{monitor_id}/read", status_code=204, summary="Acknowledge this metric's alerts")
async def read(monitor_id: str, user: Member, service: Service) -> None:
    await service.read(user, monitor_id)


@router.delete("/{monitor_id}", status_code=204, summary="Delete my metric and its event history")
async def delete(monitor_id: str, user: Member, service: Service) -> None:
    await service.remove(user, monitor_id)
