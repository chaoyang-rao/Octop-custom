"""Node and enterprise center endpoints for data-free board templates."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, Query, Response

from octop.api.deps import current_user, get_server, require_permission
from octop.api.routers.enterprise_mcp_admin import _no_store
from octop.api.routers.enterprise_resources_admin import ResourceRoute
from octop.infra.connectors.accounts.actor import authenticated_vault_actor
from octop.infra.enterprise_resources.board_templates import (
    BoardCatalog,
    BoardTemplates,
    Publication,
    PublishedTemplate,
    Snapshot,
    Template,
    TemplateCopy,
    TemplateId,
    TemplateInput,
    TemplateLibrary,
    TemplateVersion,
)
from octop.infra.users.identity import User

router = APIRouter(prefix="/boards/templates", route_class=ResourceRoute)
center_router = APIRouter(prefix="/enterprise/resources/board-templates", route_class=ResourceRoute)


async def _templates(
    response: Response,
    local: bool = Query(False, description="Use only this installation's template library."),
    user: User = Depends(require_permission("connector_enabled")),
    server: Any = Depends(get_server),
) -> AsyncIterator[BoardTemplates]:
    _no_store(response)
    with authenticated_vault_actor(user.id):
        yield BoardTemplates(server, user, local=local)


def _version(template_id: TemplateId, revision: int = Query(ge=1)) -> TemplateVersion:
    return TemplateVersion(id=template_id, revision=revision)


@router.get("", summary="List visible board templates and eligible members")
async def catalog(templates: BoardTemplates = Depends(_templates)) -> TemplateLibrary:
    return await templates.catalog()


@router.post(
    "",
    summary="Share a data-free board layout",
    description="Includes only named chart layouts and portable read definitions. Private filters, "
    "scripts, results, actions and alerts are never published.",
)
async def publish(
    body: TemplateInput, templates: BoardTemplates = Depends(_templates)
) -> PublishedTemplate:
    return await templates.publish(body)


@router.put("/{template_id}", summary="Replace an owned board template at its current revision")
async def update(
    template_id: TemplateId,
    body: TemplateInput,
    templates: BoardTemplates = Depends(_templates),
) -> PublishedTemplate:
    return await templates.publish(body, template_id)


@router.delete("/{template_id}", status_code=204, summary="Withdraw an owned board template")
async def withdraw(
    version: TemplateVersion = Depends(_version), templates: BoardTemplates = Depends(_templates)
) -> None:
    await templates.withdraw(version)


@router.post(
    "/{template_id}/copy",
    summary="Bind a selected template revision to the current member",
    description="Rechecks available MCPs and tool signatures without fetching business rows. "
    "Reports unavailable sources separately. The caller decides whether to save the copy.",
    response_model_exclude_none=True,
)
async def copy(
    version: TemplateVersion = Depends(_version), templates: BoardTemplates = Depends(_templates)
) -> TemplateCopy:
    return await templates.copy(version)


def _company(
    response: Response, user: User = Depends(current_user), server: Any = Depends(get_server)
) -> BoardCatalog:
    _no_store(response)
    return BoardCatalog(server, user, enterprise=True)


@center_router.get("/catalog", summary="List company board templates for a verified employee")
def company_catalog(catalog: BoardCatalog = Depends(_company)) -> TemplateLibrary:
    return catalog.catalog()


@center_router.post("/publish", summary="Publish or update an employee's portable board layout")
def company_publish(body: Publication, catalog: BoardCatalog = Depends(_company)) -> Template:
    return catalog.publish(body)


@center_router.post("/copy", summary="Read a visible company board layout without any data")
def company_copy(body: TemplateVersion, catalog: BoardCatalog = Depends(_company)) -> Snapshot:
    return catalog.copy(body)


@center_router.post("/withdraw", status_code=204, summary="Withdraw an employee's board template")
def company_withdraw(body: TemplateVersion, catalog: BoardCatalog = Depends(_company)) -> None:
    catalog.withdraw(body)
