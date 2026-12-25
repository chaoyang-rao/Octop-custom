"""Health-aware and context-safe model failover for AUTO-routed turns."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal, cast

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain.agents.middleware.model_retry import ModelRetryMiddleware
from langchain_core.messages import AIMessage
from langgraph.errors import GraphBubbleUp
from octop_harness.context_usage import breakdown_from_model_request
from octop_harness.middleware import summarization_limits as harness_compaction
from octop_harness.middleware.runtime import runtime_config
from octop_harness.middleware.turn_model import latest_human_needs_multimodal

from octop.i18n.domains.stream import model_retry_failure_prompt
from octop.infra.agents.providers.health import (
    FailureScope,
    ModelHealthRegistry,
    classify_model_failure,
)
from octop.infra.agents.providers.store import AutoRouteCandidate
from octop.infra.agents.settings.runtime_limits import CONFIGURABLE_MAX_INPUT_TOKENS

logger = logging.getLogger(__name__)

AUTO_ROUTE_CONFIG_KEY = "octop_auto_route"
_CONTEXT_SAFETY_RATIO = 0.9


def _configurable(request: ModelRequest[Any]) -> dict[str, Any]:
    config = runtime_config(request)
    configurable = config.get("configurable") if isinstance(config, dict) else None
    return configurable if isinstance(configurable, dict) else {}


def _estimated_input_tokens(request: ModelRequest[Any]) -> int:
    return sum(breakdown_from_model_request(request).values())


def _fits_context(
    candidate: AutoRouteCandidate,
    estimated_tokens: int,
    route_cap: int | None = None,
) -> bool:
    cap = candidate.max_input_tokens
    if cap <= 0:
        return False
    if route_cap is not None and route_cap > 0:
        cap = min(cap, route_cap) if cap > 0 else route_cap
    if cap <= 0:
        return True
    return estimated_tokens <= int(cap * _CONTEXT_SAFETY_RATIO)


class SafeModelFailoverMiddleware(AgentMiddleware[Any, Any]):
    """Retry one model, then switch only for AUTO and safe failure classes."""

    wraps_context_compaction = True

    def __init__(
        self,
        *,
        health: ModelHealthRegistry,
        note_retry: Callable[[str, int], None] | None = None,
        candidates: Callable[[str, bool], Sequence[AutoRouteCandidate]],
        model_for_ref: Callable[[str], Any],
        max_retries: int,
        initial_delay: float,
        max_delay: float,
        on_failure: Callable[[Exception], str] | Literal["error"] | None = None,
        allow_model: Callable[[int | None, str], bool] | None = None,
    ) -> None:
        super().__init__()
        self._health = health
        self._note_retry = note_retry
        self._candidates = candidates
        self._model_for_ref = model_for_ref
        self._on_failure = on_failure
        self._allow_model = allow_model
        self._fresh_compaction = (
            getattr(harness_compaction, "REQUEST_SCOPED_COMPACTION", False) is True
        )
        self._retry = ModelRetryMiddleware(
            max_retries=max_retries,
            initial_delay=initial_delay,
            max_delay=max_delay,
            on_failure="error",
        )

    def _failure_response(self, exc: Exception) -> ModelResponse[Any]:
        if self._on_failure == "error":
            raise exc
        content = (
            self._on_failure(exc)
            if self._on_failure is not None
            else model_retry_failure_prompt(exc, "en")
        )
        return ModelResponse(result=[AIMessage(content=content)])

    def _route(self, request: ModelRequest[Any]) -> tuple[str, bool]:
        configurable = _configurable(request)
        ref = configurable.get("model")
        return (
            ref.strip() if isinstance(ref, str) else "",
            configurable.get(AUTO_ROUTE_CONFIG_KEY) is True,
        )

    def _fallbacks(self, request: ModelRequest[Any], current_ref: str) -> list[AutoRouteCandidate]:
        needs_multimodal = latest_human_needs_multimodal(list(request.messages or []))
        estimated = _estimated_input_tokens(request)
        raw_route_cap = _configurable(request).get(CONFIGURABLE_MAX_INPUT_TOKENS)
        route_cap = raw_route_cap if isinstance(raw_route_cap, int) else None
        cfg = _configurable(request)
        raw_user = cfg.get("octop_execution_user_id") or cfg.get("user")
        user_id = (
            int(raw_user)
            if isinstance(raw_user, (str, int))
            and not isinstance(raw_user, bool)
            and str(raw_user).isdigit()
            else None
        )
        candidates = []
        for candidate in self._candidates(current_ref, needs_multimodal):
            if candidate.ref == current_ref or not self._health.is_routable(candidate.ref):
                continue
            if candidate.max_input_tokens <= 0:
                continue
            if self._allow_model is not None and not self._allow_model(user_id, candidate.ref):
                continue
            if self._fresh_compaction or _fits_context(candidate, estimated, route_cap):
                candidates.append(candidate)
        # Prefer routes that already fit. Smaller known routes run a fresh
        # compaction pass inside this middleware before any provider request.
        return sorted(candidates, key=lambda item: not _fits_context(item, estimated, route_cap))

    def _record_failure(self, ref: str, exc: Exception) -> bool:
        decision = classify_model_failure(exc)
        if decision.scope is not FailureScope.NONE:
            self._health.record_failure(ref, kind=decision.kind, scope=decision.scope)
        return decision.failover

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any]:
        current_ref, automatic = self._route(request)
        last_error: Exception | None = None
        attempts: list[tuple[str, Any]] = []
        if not automatic or not current_ref or self._health.begin_attempt(current_ref):
            attempts.append((current_ref, request.model))
        if automatic and current_ref:
            attempts.extend(
                (candidate.ref, self._model_for_ref(candidate.ref))
                for candidate in self._fallbacks(request, current_ref)
            )

        for ref, model in attempts:
            if automatic and ref != current_ref and not self._health.begin_attempt(ref):
                continue
            routed = request if model is request.model else request.override(model=model)
            configurable = _configurable(request)
            previous_model = configurable.get("model")
            if automatic and ref and ref != current_ref:
                _configurable(request)["model"] = ref
            try:
                response = self._retry.wrap_model_call(routed, handler)
            except GraphBubbleUp:
                raise
            except Exception as exc:
                last_error = exc
                may_failover = self._record_failure(ref, exc)
                if not automatic or not may_failover:
                    return self._failure_response(exc)
                logger.warning("AUTO model route failed; trying next candidate: model=%s", ref)
                continue
            finally:
                if automatic:
                    if previous_model is None:
                        configurable.pop("model", None)
                    else:
                        configurable["model"] = previous_model
            self._health.record_success(ref)
            if automatic and ref:
                configurable["model"] = ref
            return cast(ModelResponse[Any], response)

        return self._failure_response(
            last_error or RuntimeError("no healthy AUTO model is available")
        )

    async def _retry_model(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
        cfg: dict[str, Any],
    ) -> ModelResponse[Any]:
        # Re-enter only the model handler. Graph, approval and tool execution are outside this loop.
        from langchain.agents.middleware._retry import calculate_delay, should_retry_exception

        retry = self._retry
        for attempt in range(retry.max_retries + 1):
            try:
                return await handler(request)
            except GraphBubbleUp:
                raise
            except Exception as exc:
                if attempt >= retry.max_retries or not should_retry_exception(exc, retry.retry_on):
                    raise
                delay = calculate_delay(
                    attempt,
                    backoff_factor=retry.backoff_factor,
                    initial_delay=retry.initial_delay,
                    max_delay=retry.max_delay,
                    jitter=retry.jitter,
                )
                code = getattr(exc, "status_code", None)
                if code in (400, 401, 403, 404, 422):
                    raise
                if code == 429 or classify_model_failure(exc).kind == "rate_limit":
                    headers = getattr(getattr(exc, "response", None), "headers", {}) or {}
                    try:
                        requested = float(headers.get("retry-after", 0))
                    except (TypeError, ValueError):
                        requested = 0.0
                    if requested > retry.max_delay:
                        raise
                    delay = max(delay, requested)
                run = cfg.get("octop_run_id")
                if self._note_retry and run:
                    try:
                        await asyncio.to_thread(self._note_retry, str(run), math.ceil(delay))
                    except Exception:
                        logger.warning("Could not record retry timing")
                if delay > 0:
                    await asyncio.sleep(delay)
        raise RuntimeError("invalid retry count")

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any]:
        current_ref, automatic = self._route(request)
        last_error: Exception | None = None
        attempts: list[tuple[str, Any]] = []
        if not automatic or not current_ref or self._health.begin_attempt(current_ref):
            attempts.append((current_ref, request.model))
        if automatic and current_ref:
            attempts.extend(
                (candidate.ref, self._model_for_ref(candidate.ref))
                for candidate in self._fallbacks(request, current_ref)
            )

        for ref, model in attempts:
            if automatic and ref != current_ref and not self._health.begin_attempt(ref):
                continue
            routed = request if model is request.model else request.override(model=model)
            configurable = _configurable(request)
            previous_model = configurable.get("model")
            if automatic and ref and ref != current_ref:
                _configurable(request)["model"] = ref
            try:
                response = await self._retry_model(routed, handler, configurable)
            except GraphBubbleUp:
                raise
            except Exception as exc:
                last_error = exc
                may_failover = self._record_failure(ref, exc)
                if not automatic or not may_failover:
                    return self._failure_response(exc)
                logger.warning("AUTO model route failed; trying next candidate: model=%s", ref)
                continue
            finally:
                if automatic:
                    if previous_model is None:
                        configurable.pop("model", None)
                    else:
                        configurable["model"] = previous_model
            self._health.record_success(ref)
            if automatic and ref:
                configurable["model"] = ref
            return response

        return self._failure_response(
            last_error or RuntimeError("no healthy AUTO model is available")
        )


__all__ = [
    "AUTO_ROUTE_CONFIG_KEY",
    "AutoRouteCandidate",
    "SafeModelFailoverMiddleware",
]
