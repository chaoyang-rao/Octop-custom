"""Route knowledge-base embeddings to local ONNX or a configured provider."""

from __future__ import annotations

import json
from typing import Any

import httpx

from octop.infra.agents.providers.onnx_service import embed_texts
from octop.infra.agents.providers.opencode_session import ensure_opencode_session_header
from octop.infra.agents.providers.probe import provider_headers
from octop.infra.enterprise_resources.inference_node import BUILTIN_KIND, embedding_name

# Remote OpenAI-compatible embedding APIs cap the number of inputs per request.
_KNOWLEDGE_EMBEDDING_BATCH_LIMIT = 20


def embed_knowledge_texts(
    services: Any, texts: list[str], *, user_id: int | None = None
) -> list[list[float]]:
    """Embed texts through the selected knowledge embedding backend."""
    settings = services.settings_repo
    backend = (settings.get("knowledge_embedding_backend") or "onnx").strip().lower()
    model = (settings.get("knowledge_embedding_model") or "").strip()
    if backend != "remote":
        return embed_texts(model, texts)

    provider_id = (settings.get("knowledge_embedding_provider_id") or "").strip()
    provider = services.provider_repo.get(int(provider_id)) if provider_id.isdigit() else None
    if provider is not None and getattr(provider, "kind", None) == BUILTIN_KIND:
        provider = (
            services.provider_repo.get_by_name(embedding_name(user_id))
            if user_id is not None
            else None
        )
        if (
            provider is None
            or provider.kind != BUILTIN_KIND
            or not provider.enabled
            or json.loads(provider.extra_json or "{}").get("managed_owner") != user_id
            or model not in {item.get("id") for item in provider.get_models()}
        ):
            raise RuntimeError("knowledge company embedding is not available for this member")
    if provider is None or not provider.base_url or not provider.api_key:
        raise RuntimeError("knowledge remote embedding provider is not ready")
    headers: dict[str, str] = {"Authorization": f"Bearer {provider.api_key}"}
    extra = ensure_opencode_session_header(
        getattr(provider, "name", None),
        provider_headers(provider),
        base_url=provider.base_url,
    )
    if extra:
        headers.update(extra)
    with httpx.Client(timeout=60.0) as client:
        return _embed_remote_batched(client, provider.base_url.rstrip("/"), headers, model, texts)


def _embed_remote_batched(
    client: httpx.Client,
    base: str,
    headers: dict[str, str],
    model: str,
    texts: list[str],
) -> list[list[float]]:
    """Request a remote embedding API in <=batch-limit slices.

    Slices preserve input order so the merged vectors stay aligned with
    ``texts`` for :meth:`KnowledgeIndex.replace_doc_chunks`.
    """
    if not texts:
        return []
    # DashScope V3/V4 accepts at most ten texts, including behind company gateways.
    batch_limit = (
        10
        if model.rsplit("/", 1)[-1] in {"text-embedding-v3", "text-embedding-v4"}
        else _KNOWLEDGE_EMBEDDING_BATCH_LIMIT
    )
    out: list[list[float]] = []
    for start in range(0, len(texts), batch_limit):
        batch = texts[start : start + batch_limit]
        response = client.post(
            f"{base}/embeddings",
            headers=headers,
            json={"model": model, "input": batch},
        )
        response.raise_for_status()
        data = response.json().get("data")
        if not isinstance(data, list):
            raise RuntimeError("knowledge embedding response has no data")
        ordered: list[list[float] | None] = [None] * len(batch)
        for item in data:
            if not isinstance(item, dict):
                raise RuntimeError("knowledge embedding response has invalid data item")
            index = item.get("index")
            if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(batch):
                raise RuntimeError("knowledge embedding response has invalid index")
            if ordered[index] is not None:
                raise RuntimeError("knowledge embedding response has duplicate index")
            embedding = item.get("embedding")
            if not isinstance(embedding, list):
                raise RuntimeError("knowledge embedding response has invalid embedding")
            ordered[index] = list(embedding)
        if any(embedding is None for embedding in ordered):
            raise RuntimeError("knowledge embedding response has missing index")
        out.extend(embedding for embedding in ordered if embedding is not None)
    if len(out) != len(texts):
        raise RuntimeError("knowledge embedding count mismatch")
    return out
