"""Read personal dashboard metrics with the signed-in member's MCP grants."""

import asyncio
from typing import Any, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from octop.api.deps import current_user, get_server, require_permission
from octop.api.routers.board_monitors import router as monitor_router
from octop.i18n import tr
from octop.infra.connectors.accounts.actor import authenticated_vault_actor
from octop.infra.connectors.board_code import (
    PageCodeInput,
    SensitiveWidgetInput,
    WidgetCode,
    WidgetCodeInput,
    generate_widget_code,
    widget_model,
)
from octop.infra.connectors.board_dispatch import ReportPreview, ReportReceipt, dispatch_for
from octop.infra.connectors.board_edit import EditProposal, EditRequest, preview_edits
from octop.infra.connectors.board_insights import BoardAnswer, BoardQuestion, analyze_board
from octop.infra.connectors.board_metrics import BoardMetrics, BoardSource, read_board_metrics
from octop.infra.connectors.board_plan import BoardPlan, BoardPlanner, DynamicCard
from octop.infra.connectors.board_widget import WidgetSpec, generate_widget
from octop.infra.connectors.enterprise_mcp_sync import sync_for
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.text_assist import require_host_models
from octop.infra.users.identity import User
from octop.infra.users.permissions import user_has_permission
from octop.infra.utils.locale import resolve_request_locale

router = APIRouter()
router.include_router(monitor_router)
_SOURCE = "(aftersales|production|negative_profit)"


@router.get(
    "/boards/metrics",
    response_model=BoardMetrics,
    summary="Read the signed-in member's weekly board metrics",
    description="Uses the member's enabled enterprise connectors. Each source reports its own "
    "period and availability. No model calls or business writes.",
)
async def board_metrics(
    request: Request,
    response: Response,
    sources: str = Query(
        default="aftersales,production,negative_profit",
        pattern=f"^{_SOURCE}(,{_SOURCE}){{0,2}}$",
        description="Comma-separated sources: aftersales, production, negative_profit.",
    ),
    user: User = Depends(require_permission("connector_enabled")),
    server: Any = Depends(get_server),
) -> BoardMetrics:
    response.headers["Cache-Control"] = "no-store"
    kinds = cast(list[BoardSource], list(dict.fromkeys(sources.split(","))))
    with authenticated_vault_actor(user.id):
        return await read_board_metrics(
            sync_for(server), user.id, kinds, user.locale or resolve_request_locale(request)
        )


class BoardRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(
        min_length=1,
        max_length=1200,
        pattern=r"\S",
        description="Requested report, period, dimensions and chart preferences.",
    )


class RefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    all_rows: bool = Field(
        default=False,
        strict=True,
        description="Remove the saved display limit and return an updated recipe. Source filters and permissions still apply.",
    )
    recipe: str = Field(
        min_length=1,
        max_length=65536,
        description="Opaque recipe issued to the current member in a preview.",
    )


@router.post(
    "/boards/plan",
    summary="Preview a personal dashboard from a natural language request",
    description="Discovers authorized read-only MCP tools, queries actual data, and prepares cards. No layout is saved until the user accepts.",
    response_model=BoardPlan,
)
async def plan_board(
    body: BoardRequest,
    request: Request,
    response: Response,
    user: User = Depends(require_permission("connector_enabled")),
    server: Any = Depends(get_server),
) -> BoardPlan:
    response.headers["Cache-Control"] = "no-store"
    with authenticated_vault_actor(user.id):
        planner = BoardPlanner(
            sync_for(server), user.id, user.locale or resolve_request_locale(request)
        )
        return await planner.plan(body.prompt, require_host_models(server))


@router.post(
    "/boards/refresh",
    summary="Refresh a confirmed personal MCP card",
    description="Verifies the member and current tool contract before replaying the read. Does not invoke a model.",
    response_model=DynamicCard,
)
async def refresh_card(
    body: RefreshRequest,
    request: Request,
    response: Response,
    user: User = Depends(require_permission("connector_enabled")),
    server: Any = Depends(get_server),
) -> DynamicCard:
    response.headers["Cache-Control"] = "no-store"
    with authenticated_vault_actor(user.id):
        return await BoardPlanner(
            sync_for(server), user.id, user.locale or resolve_request_locale(request)
        ).refresh(body.recipe, all_rows=body.all_rows)


@router.post(
    "/boards/edit",
    summary="Preview changes to an existing personal dashboard",
    description="Returns card changes for user confirmation. Data edits perform an authorized MCP read. No board or chat state is written.",
    response_model=EditProposal,
    response_model_exclude_none=True,
)
async def edit_board(
    body: EditRequest,
    request: Request,
    response: Response,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> EditProposal:
    response.headers["Cache-Control"] = "no-store"
    with authenticated_vault_actor(user.id):
        planner = BoardPlanner(
            sync_for(server), user.id, user.locale or resolve_request_locale(request)
        )
        return await preview_edits(
            body,
            planner,
            require_host_models(server),
            can_query=user_has_permission(user, "connector_enabled"),
        )


class WidgetRequest(BoardRequest):
    columns: list[str] = Field(
        min_length=1, description="Column names in the selected result, without cell values."
    )
    numeric: list[str] = Field(description="Numeric columns in this result.")


@router.post(
    "/boards/widget",
    summary="Design an interactive widget for a table schema",
    response_model=WidgetSpec,
    description="Generates a validated layout and field bindings. It never accepts or executes HTML or scripts.",
)
async def widget(
    body: WidgetRequest,
    request: Request,
    response: Response,
    user: User = Depends(require_permission("connector_enabled")),
    server: Any = Depends(get_server),
) -> WidgetSpec:
    response.headers["Cache-Control"] = "no-store"
    locale = user.locale or resolve_request_locale(request)
    try:
        return await generate_widget(
            require_host_models(server), body.prompt, body.columns, body.numeric, locale
        )
    except ValueError:
        raise HTTPException(status_code=422, detail=tr("boards.widgetMismatch", locale)) from None
    except (TimeoutError, RuntimeError):
        raise OctopError.localized(ErrorCode.ENTERPRISE_UNAVAILABLE, locale) from None


@router.post(
    "/boards/ask",
    summary="Analyze a filtered dashboard or ask about a selected point",
    description="Uses only selected tables and point context. Additional authorized, read-only MCP queries require explicit lookup.",
    response_model=BoardAnswer,
)
async def ask(
    body: BoardQuestion,
    request: Request,
    response: Response,
    user: User = Depends(require_permission("connector_enabled")),
    server: Any = Depends(get_server),
) -> BoardAnswer:
    response.headers["Cache-Control"] = "no-store"
    with authenticated_vault_actor(user.id):
        planner = BoardPlanner(
            sync_for(server), user.id, user.locale or resolve_request_locale(request)
        )
        return await analyze_board(body, planner, require_host_models(server))


@router.post(
    "/boards/widget-code",
    summary="Generate or revise a JavaScript widget renderer",
    description="Uses field names, an instruction and optional source. No result rows, MCP reads, "
    "server-side code execution or saved board changes.",
    response_model=WidgetCode,
)
async def widget_code(
    body: WidgetCodeInput,
    request: Request,
    response: Response,
    user: User = Depends(require_permission("connector_enabled")),
    server: Any = Depends(get_server),
) -> WidgetCode:
    return await _code_response(body, request, response, user, server)


@router.post(
    "/boards/page-code",
    summary="Generate or revise one interactive dashboard page",
    description="Uses the member's preferred permitted model with table aliases and field names. "
    "No row data, query definitions, MCP reads, server-side execution or board writes.",
    response_model=WidgetCode,
)
async def page_code(
    body: PageCodeInput,
    request: Request,
    response: Response,
    user: User = Depends(require_permission("connector_enabled")),
    server: Any = Depends(get_server),
) -> WidgetCode:
    return await _code_response(body, request, response, user, server)


async def _code_response(
    body: WidgetCodeInput | PageCodeInput,
    request: Request,
    response: Response,
    user: User,
    server: Any,
) -> WidgetCode:
    response.headers["Cache-Control"] = "no-store"
    locale = user.locale or resolve_request_locale(request)
    model = await asyncio.to_thread(widget_model, server, require_host_models(server), user.id)
    try:
        return await generate_widget_code(model, body, locale)
    except TimeoutError:
        raise HTTPException(
            status_code=504, detail=tr("boards.widgetCodeTimeout", locale)
        ) from None
    except SensitiveWidgetInput:
        raise HTTPException(
            status_code=422, detail=tr("boards.widgetCodeSensitive", locale)
        ) from None
    except ValueError:
        key = (
            "boards.pageCodeInvalid"
            if isinstance(body, PageCodeInput)
            else "boards.widgetCodeInvalid"
        )
        raise HTTPException(status_code=422, detail=tr(key, locale)) from None


@router.post(
    "/boards/reports",
    summary="Freeze a private report for review without sending",
    response_model=ReportReceipt,
)
async def prepare_report(
    body: ReportPreview,
    user: User = Depends(require_permission("connector_enabled")),
    server: Any = Depends(get_server),
) -> ReportReceipt:
    return await dispatch_for(server).prepare(user, body)


@router.post(
    "/boards/reports/{ticket}/{decision}",
    summary="Cancel or deliver the reviewed report to the verified Feishu identity",
    description="Consumes the one-time ticket. Only a positive Feishu receipt is reported as accepted. Never retries.",
    response_model=ReportReceipt,
)
async def decide_report(
    ticket: str,
    decision: Literal["send", "cancel"],
    user: User = Depends(require_permission("connector_enabled")),
    server: Any = Depends(get_server),
) -> ReportReceipt:
    return await dispatch_for(server).finish(user, ticket, decision == "send")


@router.get(
    "/boards/reports",
    summary="Inspect personal report receipts without message content",
    response_model=list[ReportReceipt],
)
async def report_history(
    response: Response,
    user: User = Depends(require_permission("connector_enabled")),
    server: Any = Depends(get_server),
) -> list[ReportReceipt]:
    response.headers["Cache-Control"] = "no-store"
    return await asyncio.to_thread(dispatch_for(server).history, user)
