"""Retrieve readable knowledge-base chunks for one chat turn."""

from __future__ import annotations

import asyncio
import logging
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from octop.i18n import tr
from octop.infra.knowledge.citations import append_citations_marker, citations_from_ranked
from octop.infra.knowledge.embed import embed_knowledge_texts
from octop.infra.knowledge.gate import assert_knowledge_usable
from octop.infra.knowledge.index import Hit
from octop.infra.knowledge.plane import open_knowledge_index
from octop.infra.knowledge.rerank import candidate_count, rerank_scores
from octop.infra.knowledge.segments import group_start

DEFAULT_RETRIEVAL_K = 8
DEFAULT_CONTEXT_CHAR_BUDGET = 6000

logger = logging.getLogger(__name__)


async def retrieve_context(
    services: Any,
    *,
    user_id: int,
    is_admin: bool,
    query: str | None,
    knowledge_base_ids: Sequence[str],
    k: int = DEFAULT_RETRIEVAL_K,
    char_budget: int = DEFAULT_CONTEXT_CHAR_BUDGET,
    locale: str = "en",
    visible_bases: Sequence[Any] | None = None,
) -> str:
    """Return formatted readable context, skipping unavailable or failed retrieval."""
    if not (query or "").strip() or not knowledge_base_ids or k <= 0 or char_budget <= 0:
        return ""
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(
            None,
            lambda: _retrieve_context_sync(
                services,
                user_id=user_id,
                is_admin=is_admin,
                query=query,
                knowledge_base_ids=knowledge_base_ids,
                k=k,
                char_budget=char_budget,
                locale=locale,
                visible_bases=visible_bases,
            ),
        )
    except Exception:
        logger.warning("knowledge retrieval skipped for user=%s", user_id, exc_info=True)
        return ""


def _retrieve_context_sync(
    services: Any,
    *,
    user_id: int,
    is_admin: bool,
    query: str | None,
    knowledge_base_ids: Sequence[str],
    k: int,
    char_budget: int,
    locale: str,
    visible_bases: Sequence[Any] | None,
) -> str:
    matches = search_knowledge(
        services,
        user_id=user_id,
        is_admin=is_admin,
        query=query or "",
        knowledge_base_ids=knowledge_base_ids,
        k=k,
        visible_bases=visible_bases,
    )
    return _format_context(
        [(m.base, m.hit, m.document) for m in matches], char_budget=char_budget, locale=locale
    )


@dataclass
class Match:
    base: Any
    hit: Hit
    document: Any
    vector: int | None = None
    keyword: int | None = None
    score: float = 0.0
    reranked: bool = False


def _terms(query: str) -> list[str]:
    # Preserve product codes and include short phrases in unspaced Chinese queries.
    tokens = re.findall(r"[a-zA-Z0-9_]+(?:[.-][a-zA-Z0-9_]+)*|[㐀-鿿]+", query.casefold())
    grams = [
        s[i : i + 2] for s in tokens if len(s) > 2 and not s.isascii() for i in range(len(s) - 1)
    ]
    return list(dict.fromkeys(tokens + grams))[:32]


def search_knowledge(
    services: Any,
    *,
    user_id: int,
    is_admin: bool,
    query: str,
    knowledge_base_ids: Sequence[str],
    k: int,
    visible_bases: Sequence[Any] | None = None,
) -> list[Match]:
    """Shared, access-scoped search for both the assistant and the diagnostic view."""
    from octop.infra.knowledge.meeting_scope import scoped_meeting_bases

    if not query.strip() or not knowledge_base_ids or k < 1:
        return []
    assert_knowledge_usable(services.settings_repo.get, getattr(services, "provider_repo", None))
    repo = services.knowledge_repo
    visible = (
        visible_bases
        if visible_bases is not None
        else (repo.list_all() if is_admin else repo.list_visible(user_id))
    )
    allowed = {base.id: base for base in scoped_meeting_bases(services, list(visible), user_id)}
    selected = [key for key in _unique_ids(knowledge_base_ids) if key in allowed]
    if not selected:
        return []
    query = query.strip()
    try:
        vectors = embed_knowledge_texts(services, [query], user_id=user_id)
    except (RuntimeError, ValueError, OSError, httpx.HTTPError) as exc:
        logger.warning("knowledge embedding unavailable: %s", type(exc).__name__)
        vectors = []
    terms = _terms(query)
    pool: dict[tuple[str, str, int], Match] = {}
    n = candidate_count(k)
    for kb_id in selected:
        ready = {
            doc.id: doc
            for doc in repo.list_documents(kb_id)
            if doc.status == "ready" and not doc.is_dir
        }
        if not ready:
            continue
        index = open_knowledge_index(services, kb_id)
        lexical = index.search_keyword(" ".join(terms), n, doc_ids=ready.keys()) if terms else []
        semantic = index.search(vectors[0], n, doc_ids=ready.keys()) if vectors else []
        for channel, hits in (("keyword", lexical), ("vector", semantic)):
            for rank, hit in enumerate(hits, 1):
                if hit.doc_id not in ready:
                    continue
                key = (kb_id, hit.doc_id, group_start(hit.ordinal, hit.metadata))
                item = pool.setdefault(key, Match(allowed[kb_id], hit, ready[hit.doc_id]))
                setattr(item, channel, rank)
                item.score += 1 / (60 + rank)
    # Re-rank the fused candidates locally, preferring exact identifiers and phrases.
    for item in pool.values():
        haystack = (item.document.filename + " " + item.hit.text).casefold()
        if terms:
            item.score += 0.02 * sum(term in haystack for term in terms) / len(terms)
        if query.casefold() in haystack:
            item.score += 0.025
    ranked = sorted(pool.values(), key=lambda item: -item.score)[:n]
    if ranked and str(services.settings_repo.get("knowledge_rerank_enabled")).lower() in {
        "true",
        "1",
    }:
        try:
            scores = rerank_scores(services, query, [m.hit.text for m in ranked])
        except (RuntimeError, ValueError, OSError, httpx.HTTPError) as exc:
            logger.warning("knowledge rerank unavailable: %s", type(exc).__name__)
        else:
            if (
                scores is not None
                and len(scores) == len(ranked)
                and any(math.isfinite(s) for s in scores)
            ):
                paired = sorted(zip(scores, ranked, strict=True), key=lambda pair: -pair[0])
                ranked = [m for _, m in paired]
                for score, m in paired:
                    m.reranked = True
                    m.score = score if math.isfinite(score) else 0.0
    return ranked[:k]


def _unique_ids(ids: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(str(kb_id).strip() for kb_id in ids if str(kb_id).strip()))


def _format_context(
    ranked: Sequence[tuple[Any, Hit, Any]], *, char_budget: int, locale: str
) -> str:
    sections: list[str] = []
    cited = []
    remaining = char_budget
    for base, hit, document in ranked:
        citation = tr(
            "knowledge.retrieval.citation",
            locale,
            name=base.name,
            filename=document.filename,
            ordinal=hit.ordinal + 1,
        )
        if remaining <= len(citation):
            break
        text = hit.text.strip()[: remaining - len(citation)]
        if not text:
            continue
        section = f"{citation}{text}"
        sections.append(section)
        cited.append((base, hit, document))
        remaining -= len(section)
    if not sections:
        return ""
    body = tr("knowledge.retrieval.preamble", locale) + "\n\n" + "\n\n".join(sections)
    return append_citations_marker(body, citations_from_ranked(cited))
