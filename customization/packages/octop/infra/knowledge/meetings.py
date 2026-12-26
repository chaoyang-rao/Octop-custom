"""Department-scoped, durable meeting intake and server-side knowledge distillation."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from octop_gateway.channels.feishu_minutes_sections import (
    MINUTES_FOOTER,
    has_strategy_content,
    is_strategy_heading,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

from octop.i18n import tr
from octop.infra.agents.providers.reasoning import (
    reasoning_capability,
    reasoning_request_parameters,
)
from octop.infra.auth.enterprise import center_for
from octop.infra.enterprise_resources.catalog import ResourceCatalog
from octop.infra.enterprise_resources.inference import inference_for
from octop.infra.enterprise_resources.models import canonical, conflict, digest
from octop.infra.enterprise_resources.starter_experts import expert_prompt
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.knowledge.citations import strip_citations_marker
from octop.infra.knowledge.gate import assert_knowledge_usable
from octop.infra.knowledge.jobs import enqueue_index_document
from octop.infra.knowledge.meeting_materials import MeetingSupplement, annotate_summary
from octop.infra.knowledge.meeting_scope import CONFIG_KEY, meeting_base_scope
from octop.infra.knowledge.retrieve import retrieve_context
from octop.infra.knowledge.service import KnowledgeService
from octop.infra.mobile_access.access import MobileUser
from octop.infra.users.identity import User

logger = logging.getLogger(__name__)
NAMESPACE = "meeting_knowledge"


class _SummaryBudgetExceeded(ValueError):
    """The model could not complete a summary within its output budget."""


def _recount_summary_items(text: str) -> str:
    """Keep model-generated counts consistent with the actual numbered topics."""
    pattern = re.compile(
        r"^(##[ \t]+(?:二、会议结论|三、会议待办|四、(?:会议)?策略|2\. Meeting conclusions|3\. Meeting action items|4\. Meeting strategy)"
        r"[ \t]*[\uff08(])(\d+|N)([ \t]*)(项|items?)([\uff09)])[ \t]*$"
    )
    headings = list(re.finditer(r"^##[ \t]+.+$", text, re.M))
    for index in range(len(headings) - 1, -1, -1):
        heading = headings[index]
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        if index >= 3 and is_strategy_heading(heading[0][2:]):
            body = text[heading.end() : end]
            if not has_strategy_content(body):
                links = "".join(m[0] + "\n" for m in MINUTES_FOOTER.finditer(body))
                text = text[: heading.start()] + links + text[end:]
                continue
        match = pattern.fullmatch(heading[0])
        if match is None:
            continue
        count = len(
            re.findall(r"^###[ \t]+\d+[ \t]*[|\uff5c][ \t]*\S", text[heading.end() : end], re.M)
        )
        if not count:
            continue
        unit = match[4]
        if unit.startswith("item"):
            unit = unit[:4] + ("s" if count != 1 else "")
        replacement = f"{match[1]}{count}{match[3]}{unit}{match[5]}"
        text = text[: heading.start()] + replacement + text[heading.end() :]
    return text


def _merge_completed_parts(parts: list[str], locale: str) -> str:
    labels = tr("knowledge.meetings.fallback_sections", locale).split("\n")
    background, conclusions, actions, no_conclusions, no_actions = labels
    headings = re.compile(r"^##[ \t]+(.+)$", re.M)
    items = re.compile(r"^###[ \t]+\d+[ \t]*[|｜][ \t]*", re.M)
    preamble = ""
    bodies: list[list[str]] = [[], [], [], []]
    for part in parts:
        source = part.strip()
        if source.startswith(("```", "~~~")) and source.endswith(source[:3]):
            source = source.partition("\n")[2][:-3].strip()
        sections = list(headings.finditer(source))
        if len(sections) < 3 or not all(
            section[1].startswith(label)
            for section, label in zip(sections[:3], labels[:3], strict=True)
        ):
            raise _SummaryBudgetExceeded("meeting summary sections could not be merged")
        if not preamble:
            candidate = source[: sections[0].start()].strip()
            if candidate.startswith("# ") and len(candidate.encode()) <= 1000:
                preamble = candidate
        for index, section in enumerate(sections):
            stop = sections[index + 1].start() if index + 1 < len(sections) else len(source)
            body = source[section.end() : stop].strip()
            if index < 3:
                bodies[index].append(body)
            elif is_strategy_heading(section[1]) and has_strategy_content(body):
                bodies[3].append(MINUTES_FOOTER.sub("", body).strip())

    def collect(section_bodies: list[str], budget: int) -> str:
        groups = [items.split(body)[1:] for body in section_bodies]
        selected: dict[str, None] = {}
        # Keep whole entries and give each portion of a long meeting space in the card.
        for position in range(max(map(len, groups), default=0)):
            for group in groups:
                if position >= len(group):
                    continue
                item = group[position].strip()
                size = len(item.encode()) + 22
                if item and item not in selected and len(selected) < 16 and size <= budget:
                    selected[item] = None
                    budget -= size
        return "\n\n".join(f"### {number} | {item}" for number, item in enumerate(selected, 1))

    context = next(
        (
            paragraph
            for body in bodies[0]
            for paragraph in body.split("\n\n")
            if paragraph and len(paragraph.encode()) <= 1600
        ),
        "",
    )
    if not preamble or not context:
        raise _SummaryBudgetExceeded("meeting summary background could not be merged")
    decisions = collect(bodies[1], 6900)
    tasks = collect(bodies[2], 5200)
    result = (
        f"{preamble}\n\n## {background}\n{context}\n\n"
        f"## {conclusions}\n{decisions or no_conclusions}\n\n"
        f"## {actions}\n{tasks or no_actions}"
    )
    if bodies[3]:
        strategy = tr("knowledge.meetings.strategy_heading", locale)
        numbered = collect(bodies[3], 2400)
        plain = list(dict.fromkeys(body for body in bodies[3] if not items.search(body)))
        content = "\n\n".join(filter(None, [numbered, *plain]))
        if content:
            result += f"\n\n## {strategy}\n{content}"
    return result


async def summarize_transcript(
    text: str, complete: Callable[[str], Awaitable[str]], locale: str
) -> str:
    chunks = [text[i : i + 14000] for i in range(0, len(text), 14000)]
    if not chunks:
        raise ValueError("empty transcript")
    parts = [
        await complete(tr("knowledge.meetings.chunk_prompt", locale) + "\n" + chunk)
        for chunk in chunks
    ]
    completed_parts = parts
    while len(parts) > 1:
        groups: list[str] = []
        group = ""
        for part in parts:
            if group and len(group) + len(part) > 22000:
                groups.append(group)
                group = ""
            group += part + "\n\n"
        if group:
            groups.append(group)
        try:
            parts = [
                await complete(tr("knowledge.meetings.merge_prompt", locale) + "\n" + value)
                for value in groups
            ]
        except _SummaryBudgetExceeded:
            summary = _merge_completed_parts(completed_parts, locale)
            logger.info(
                "Meeting minutes assembled from %d complete summaries", len(completed_parts)
            )
            return summary
    return _recount_summary_items(parts[0])


class MeetingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    name: str = Field(default="部门会议知识库", min_length=1, max_length=100)
    kb_id: str = Field(default="", max_length=80)
    user_ids: list[int] = Field(default_factory=list, max_length=1000)
    group_ids: list[str] = Field(default_factory=list, max_length=100)
    owner_user_id: int = 0


class TranscriptLine(BaseModel):
    key: str = Field(min_length=1, max_length=300)
    timestamp: float = Field(ge=0)
    sender_id: str = Field(default="", max_length=300)
    sender_name: str = Field(default="", max_length=300)
    text: str = Field(max_length=16000)


class TranscriptRecord(BaseModel):
    app_id: str = Field(min_length=1, max_length=128)
    inviter_id: str = Field(min_length=1, max_length=300)
    meeting_id: str = Field(pattern=r"^[0-9]{1,40}$")
    status: str = Field(pattern=r"^(joining|active|ended|stopped)$")
    joined_at: float = Field(ge=0)
    meeting_started_at: float = Field(ge=0)
    stopped_at: float = Field(default=0, ge=0)
    saved_at: float = Field(ge=0)
    end_reason: str = Field(default="", max_length=80)
    lines: list[TranscriptLine] = Field(max_length=12000)

    @model_validator(mode="after")
    def bounded(self) -> TranscriptRecord:
        if len(canonical(self.model_dump()).encode()) > 2 * 1024 * 1024:
            raise ValueError("transcript exceeds the meeting intake limit")
        if len({line.key for line in self.lines}) != len(self.lines):
            raise ValueError("duplicate transcript sentence key")
        return self


class MeetingSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str = Field(min_length=1, max_length=80)
    record: TranscriptRecord
    native: MeetingSupplement | None = None

    @model_validator(mode="after")
    def check_materials(self) -> MeetingSubmission:
        if self.native is not None:
            if self.native.meeting_id != self.record.meeting_id or self.record.status != "ended":
                raise ValueError("Native materials must belong to this ended meeting")
            if not self.native.materials and not any(
                line.text.strip() for line in self.record.lines
            ):
                raise ValueError("A partial meeting requires captured speech")
            if len(canonical(self.model_dump()).encode()) > 2 * 1024 * 1024:
                raise ValueError("Combined meeting evidence exceeds the intake limit")
        return self


def user_identity(row: Any) -> User:
    return User(
        id=row.id,
        username=row.username,
        role=row.role,
        display_name=row.display_name,
        locale=row.locale,
        permissions=list(row.permissions),
    )


class MeetingKnowledge:
    def __init__(self, server: Any) -> None:
        self.server = server
        self.services = server.services
        self.settings = self.services.settings_repo
        self.files = self.services.control_file_repo
        self.knowledge = KnowledgeService(self.services)
        self._task: asyncio.Task[None] | None = None

    def config(self) -> tuple[str, MeetingConfig]:
        raw = self.settings.get(CONFIG_KEY)
        return digest(raw or ""), MeetingConfig.model_validate_json(raw or "{}")

    def _admin(self, user: User) -> None:
        center_for(self.server).require_employee(user)
        if isinstance(user, MobileUser) or not user.is_admin:
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        _, config = self.config()
        if config.owner_user_id and config.owner_user_id != user.id:
            raise OctopError.localized(ErrorCode.FORBIDDEN)

    def allowed(self, user: User) -> MeetingConfig:
        center_for(self.server).require_employee(user)
        _, config = self.config()
        row = self.services.user_repo.get(user.id)
        if (
            row is None
            or row.disabled
            or not config.enabled
            or meeting_base_scope(self.services, config.kb_id, user.id) is not True
        ):
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        try:
            self.knowledge.get_readable_base(config.kb_id, actor_user_id=user.id, is_admin=False)
        except LookupError:
            raise OctopError.localized(ErrorCode.KNOWLEDGE_NOT_FOUND) from None
        return config

    def save_config(self, user: User, config: MeetingConfig, expected: str) -> dict[str, Any]:
        self._admin(user)
        etag, _ = self.config()
        if expected != etag:
            raise conflict()
        if config.enabled and (not config.kb_id or not (config.user_ids or config.group_ids)):
            raise OctopError.localized(ErrorCode.ENTERPRISE_RESOURCE_INVALID)
        if config.kb_id:
            # Choosing an existing base explicitly transfers its audience to this department.
            try:
                self.knowledge.require_owner(config.kb_id, actor_user_id=user.id, is_admin=False)
            except PermissionError:
                raise OctopError.localized(ErrorCode.KNOWLEDGE_FORBIDDEN) from None
            except LookupError:
                raise OctopError.localized(ErrorCode.KNOWLEDGE_NOT_FOUND) from None
        for uid in config.user_ids:
            member = self.services.user_repo.get(uid)
            if member is None or member.disabled:
                raise OctopError.localized(ErrorCode.ENTERPRISE_RESOURCE_INVALID)
        for gid in config.group_ids:
            group = self.services.repos.user_group_repo.get(gid)
            if group is None or not group.enabled:
                raise OctopError.localized(ErrorCode.ENTERPRISE_RESOURCE_INVALID)
        config = config.model_copy(
            update={
                "owner_user_id": user.id,
                "user_ids": sorted(set(config.user_ids)),
                "group_ids": sorted(set(config.group_ids)),
            }
        )
        raw = self.settings.get(CONFIG_KEY)
        if digest(raw or "") != expected or not self.settings.compare_and_set(
            CONFIG_KEY, raw, canonical(config.model_dump())
        ):
            raise conflict()
        self.services.audit_repo.write(
            actor=user.username,
            action="knowledge.meetings.configure",
            target=config.kb_id,
            payload=canonical({"enabled": config.enabled}),
        )
        return self.admin(user)

    def admin(self, user: User) -> dict[str, Any]:
        self._admin(user)
        etag, config = self.config()
        return {"etag": etag, "config": config.model_dump(), "meetings": self._records()}

    def _state(self, key: str) -> tuple[str | None, dict[str, Any]]:
        raw = self.settings.get("knowledge.meetings.record." + key)
        return raw, json.loads(raw or "{}")

    def _cas(self, key: str, raw: str | None, state: dict[str, Any]) -> bool:
        return bool(
            self.settings.compare_and_set("knowledge.meetings.record." + key, raw, canonical(state))
        )

    def _records(self) -> list[dict[str, Any]]:
        result = []
        _, config = self.config()
        for key in self.files.owners(NAMESPACE):
            _, state = self._state(key)
            if state and state.get("kb_id") == config.kb_id:
                result.append(
                    {
                        k: state.get(k)
                        for k in (
                            "id",
                            "meeting_id",
                            "status",
                            "updated_at",
                            "sentence_count",
                            "source_count",
                            "error",
                            "summary_doc_id",
                            "transcript_doc_id",
                        )
                    }
                )
        return sorted(result, key=lambda row: row.get("updated_at") or 0, reverse=True)

    def submit(
        self, user: User, submission: MeetingSubmission, *, expected_kb_id: str = ""
    ) -> dict[str, str]:
        config = self.allowed(user)
        if expected_kb_id and config.kb_id != expected_kb_id:
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        tenant = self.settings.get("enterprise.tenant_key") or ""
        key = digest([tenant, config.kb_id, submission.record.meeting_id])
        source_key = digest([user.id, submission.agent_id, submission.record.app_id])
        source = submission.record.model_dump()
        if submission.native is not None:
            source["native"] = submission.native.model_dump()
        # Volatile timestamps do not schedule another model call for identical sentences.
        content_digest = digest({k: v for k, v in source.items() if k != "saved_at"})
        # Unique immutable paths make retiring the previous full snapshot safe,
        # including when a member intentionally reverts a sentence's text.
        path = source_key + "-" + uuid.uuid4().hex + ".json"
        for _ in range(8):
            raw, state = self._state(key)
            sources = dict(state.get("sources") or {})
            old = sources.get(source_key)
            if old and old["digest"] == content_digest:
                self.files.delete_file(NAMESPACE, key, path)
                return {"id": key, "status": state["status"]}
            if old and float(old.get("saved_at") or 0) > source["saved_at"]:
                self.files.delete_file(NAMESPACE, key, path)
                return {"id": key, "status": state["status"]}
            self.files.upsert_file(NAMESPACE, key, path, canonical(source).encode())
            sources[source_key] = {
                "path": path,
                "digest": content_digest,
                "saved_at": source["saved_at"],
                "user_id": user.id,
                "member": user.label,
                "agent_id": submission.agent_id,
                "has_native": submission.native is not None,
            }
            state = {
                **state,
                "id": key,
                "kb_id": config.kb_id,
                "meeting_id": source["meeting_id"],
                "sources": sources,
                "source_count": len(sources),
                "status": "pending",
                "error": None,
                "updated_at": int(time.time()),
                "input_digest": digest(sources),
            }
            if self._cas(key, raw, state):
                if old:
                    self.files.delete_file(NAMESPACE, key, old["path"])
                return {"id": key, "status": "pending"}
        self.files.delete_file(NAMESPACE, key, path)
        raise conflict()

    def _merged(self, state: dict[str, Any]) -> tuple[str, int, bool]:
        lines: dict[str, dict[str, Any]] = {}
        closed = False
        for source in sorted(state["sources"].values(), key=lambda row: row["saved_at"]):
            record = json.loads(self.files.get(NAMESPACE, state["id"], source["path"]) or b"{}")
            closed = closed or record.get("status") in {"ended", "stopped"}
            for line in record.get("lines", []):
                lines[line["key"]] = line
        ordered = sorted(lines.values(), key=lambda line: (line["timestamp"], line["key"]))
        text = "\n\n".join(
            f"[S{i}] {line['sender_name']}\n{line['text']}" for i, line in enumerate(ordered, 1)
        )
        return text, len(ordered), closed

    def _native_materials(
        self, state: dict[str, Any], locale: str
    ) -> tuple[MeetingSupplement | None, str]:
        for source in sorted(
            state["sources"].values(), key=lambda row: row["saved_at"], reverse=True
        ):
            if source.get("has_native"):
                record = json.loads(self.files.get(NAMESPACE, state["id"], source["path"]) or b"{}")
                native = MeetingSupplement.model_validate(record["native"])
                coverage = native.describe(record, locale, self.services.config.default_timezone)
                return native, coverage
        return None, ""

    async def _summarize(self, user: User, text: str) -> str:
        service = inference_for(self.server)
        profile = await asyncio.to_thread(service.profile, user)
        prompt = await asyncio.to_thread(expert_prompt, "meeting-organizer")
        state = await asyncio.to_thread(ResourceCatalog(self.server).admin, user)
        entry = next(
            (
                entry
                for entry in state.published.entries
                if entry.resource_id == "meeting-organizer" and entry.enabled
            ),
            None,
        )
        if entry is not None:
            bundle = await asyncio.to_thread(ResourceCatalog(self.server)._bundle, entry.digest)
            prompt = bundle.content_files().get("SOUL.md", prompt.encode()).decode("utf-8")

        # Published expert instructions keep their business rules; every chunk
        # and reduction still uses the current shared presentation contract.
        format_prompt = tr("knowledge.meetings.format_prompt", user.locale)
        format_prompt += "\n\n" + tr("knowledge.meetings.native.merge_rule", user.locale)
        prompt += "\n\n" + format_prompt

        model = next(
            (dict(m) for m in profile.get("models", []) if m.get("id") == profile["default_model"]),
            {"id": profile["default_model"]},
        )
        # The enterprise catalogue may predate the current DeepSeek aliases.
        if str(model["id"]).lower().rsplit("/", 1)[-1] in {"deepseek-flash", "deepseek-pro"}:
            model["reasoning"] = True
        overrides = reasoning_request_parameters(
            reasoning_capability(model), mode="disabled", effort=None
        )
        completion_options = {
            **overrides.get("model_fields", {}),
            **overrides.get("extra_body", {}),
        }

        async def complete(content: str) -> str:
            retry_content = (
                tr("knowledge.meetings.compact_retry_prompt", user.locale) + "\n\n" + content
            )
            oversized_summary = None
            for attempt in range(3):
                if attempt == 2:
                    if oversized_summary is None:
                        break
                    system_prompt = (
                        tr("knowledge.meetings.compact_summary_prompt", user.locale)
                        + "\n\n"
                        + format_prompt
                    )
                    material = oversized_summary
                else:
                    system_prompt = prompt
                    material = content if attempt == 0 else retry_content
                reply = await service.open(
                    user,
                    "chat/completions",
                    {
                        "model": profile["default_model"],
                        "stream": False,
                        "max_tokens": 8192,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": material},
                        ],
                        **completion_options,
                    },
                )
                value = await reply.json()
                choice = value["choices"][0]
                summary = choice["message"]["content"]
                if choice.get("finish_reason") == "length":
                    error = "meeting summary exhausted its output budget"
                elif not isinstance(summary, str) or not summary.strip():
                    raise ValueError("empty meeting summary")
                elif len(summary) > 10000:
                    error = "meeting summary exceeds the reduction limit"
                    oversized_summary = summary
                else:
                    return summary.strip()
            raise _SummaryBudgetExceeded(error)

        return await summarize_transcript(text, complete, user.locale)

    async def process_once(self) -> None:
        _, config = await asyncio.to_thread(self.config)
        if not config.enabled:
            return
        owner = await asyncio.to_thread(self.services.user_repo.get, config.owner_user_id)
        if owner is None or owner.disabled or owner.role != "admin":
            return
        user = user_identity(owner)
        for key in await asyncio.to_thread(self.files.owners, NAMESPACE):
            raw, state = await asyncio.to_thread(self._state, key)
            if state.get("kb_id") == config.kb_id and state.get("status") == "indexing":
                docs = [
                    await asyncio.to_thread(
                        self.services.knowledge_repo.get_document, state.get(name)
                    )
                    for name in ("summary_doc_id", "transcript_doc_id")
                ]
                if all(doc is not None and doc.status == "ready" for doc in docs):
                    await asyncio.to_thread(self._cas, key, raw, {**state, "status": "ready"})
                elif any(doc is None or doc.status == "failed" for doc in docs):
                    await asyncio.to_thread(
                        self._cas, key, raw, {**state, "status": "index_failed"}
                    )
                continue
            if (
                not state
                or state.get("kb_id") != config.kb_id
                or state.get("status") not in {"pending", "processing"}
                or state.get("lease_until", 0) > time.time()
            ):
                continue
            text, count, closed = await asyncio.to_thread(self._merged, state)
            native, coverage = await asyncio.to_thread(self._native_materials, state, user.locale)
            if not closed or (not count and not native):
                continue
            leased = {
                **state,
                "status": "processing",
                "lease_until": int(time.time()) + 1800,
                "sentence_count": count,
            }
            if not await asyncio.to_thread(self._cas, key, raw, leased):
                continue
            try:
                await asyncio.to_thread(
                    assert_knowledge_usable, self.settings.get, self.services.provider_repo
                )
                await asyncio.to_thread(
                    self.knowledge.require_owner,
                    config.kb_id,
                    actor_user_id=user.id,
                    is_admin=False,
                )
                if leased.get("completed_digest") == leased["input_digest"]:
                    for name in ("summary_doc_id", "transcript_doc_id"):
                        doc = await asyncio.to_thread(
                            self.knowledge.reindex_document,
                            config.kb_id,
                            leased[name],
                            actor_user_id=user.id,
                        )
                        enqueue_index_document(self.services, config.kb_id, doc.id)
                    current_raw, current = await asyncio.to_thread(self._state, key)
                    if current.get("input_digest") == leased["input_digest"]:
                        await asyncio.to_thread(
                            self._cas,
                            key,
                            current_raw,
                            {**current, "status": "indexing", "lease_until": 0},
                        )
                    continue
                evidence = native.combine(text, count, user.locale) if native else text
                summary = await self._summarize(user, evidence)
                if native:
                    summary = annotate_summary(summary, coverage)
                current_raw, current = await asyncio.to_thread(self._state, key)
                _, latest_config = await asyncio.to_thread(self.config)
                if (
                    current.get("input_digest") != leased["input_digest"]
                    or not latest_config.enabled
                    or latest_config.kb_id != config.kb_id
                ):
                    if current.get("status") == "pending":
                        await asyncio.to_thread(
                            self._cas, key, current_raw, {**current, "lease_until": 0}
                        )
                    continue
                provenance = canonical(
                    {
                        "meeting_id": state["meeting_id"],
                        "source_members": sorted({s["member"] for s in state["sources"].values()}),
                        "input_digest": state["input_digest"],
                        "captured_only": not (native and native.materials),
                        "native_sources": list(native.materials) if native else [],
                    }
                )
                heading = (
                    "---\ntags: [Octop, meeting]\noctop_meeting: "
                    + json.dumps(state["meeting_id"])
                    + "\noctop_source_digest: "
                    + state["input_digest"]
                    + "\n---\n\n"
                )
                note = (
                    "\n\n> "
                    + (
                        tr("knowledge.meetings.native.archive_note", user.locale)
                        if native
                        else tr("knowledge.meetings.captured_note", user.locale)
                    )
                    + "\n\n"
                    + tr("knowledge.meetings.source_label", user.locale)
                    + ": `"
                    + provenance
                    + "`\n"
                )
                documents = {}
                for kind, title, content in [
                    (
                        "transcript",
                        tr("knowledge.meetings.transcript_title", user.locale),
                        text or tr("knowledge.meetings.native.no_live", user.locale),
                    ),
                    ("summary", tr("knowledge.meetings.summary_title", user.locale), summary),
                ]:
                    name = f"{state['meeting_id']}-{title}-{state['input_digest'][:16]}.md"
                    document = await asyncio.to_thread(
                        self.services.knowledge_repo.get_document_by_path, config.kb_id, name
                    )
                    if document is None:
                        document = await asyncio.to_thread(
                            self.knowledge.create_text_document,
                            config.kb_id,
                            actor_user_id=user.id,
                            name=name,
                            format="md",
                            content=heading + content + note,
                        )
                    documents[kind + "_doc_id"] = document.id
                    enqueue_index_document(self.services, config.kb_id, document.id)
                result = {
                    **current,
                    **documents,
                    "status": "indexing",
                    "error": None,
                    "lease_until": 0,
                    "sentence_count": count,
                    "completed_digest": leased["input_digest"],
                }
                await asyncio.to_thread(self._cas, key, current_raw, result)
                await asyncio.to_thread(
                    self.services.audit_repo.write,
                    actor=user.username,
                    action="knowledge.meetings.organized",
                    target=key,
                    payload=canonical({"source_count": state["source_count"], "sentences": count}),
                )
            except asyncio.CancelledError:
                latest_raw, latest = await asyncio.to_thread(self._state, key)
                if (
                    latest.get("input_digest") == leased["input_digest"]
                    and latest.get("status") == "processing"
                ):
                    await asyncio.to_thread(
                        self._cas,
                        key,
                        latest_raw,
                        {**latest, "status": "pending", "lease_until": 0},
                    )
                raise
            except Exception as exc:
                logger.exception("Meeting knowledge processing failed: %s", key)
                latest_raw, latest = await asyncio.to_thread(self._state, key)
                if latest.get("input_digest") == leased["input_digest"]:
                    await asyncio.to_thread(
                        self._cas,
                        key,
                        latest_raw,
                        {
                            **latest,
                            "status": "failed",
                            "error": exc.code.value
                            if isinstance(exc, OctopError)
                            else "MEETING_PROCESSING_FAILED",
                            "lease_until": 0,
                        },
                    )

    def retry(self, user: User, key: str) -> dict[str, str]:
        self._admin(user)
        raw, state = self._state(key)
        if (
            not state
            or state["kb_id"] != self.config()[1].kb_id
            or state.get("lease_until", 0) > time.time()
        ):
            raise conflict()
        if not self._cas(key, raw, {**state, "status": "pending", "error": None, "lease_until": 0}):
            raise conflict()
        return {"id": key, "status": "pending"}

    async def search(self, user: User, query: str) -> dict[str, str]:
        config = await asyncio.to_thread(self.allowed, user)
        context = await retrieve_context(
            self.services,
            user_id=user.id,
            is_admin=False,
            query=query,
            knowledge_base_ids=[config.kb_id],
            k=8,
            locale=user.locale,
        )
        return {"kb_id": config.kb_id, "context": strip_citations_marker(context)}

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._serve())

    async def _serve(self) -> None:
        while True:
            try:
                await self.process_once()
            except Exception:
                logger.exception("Meeting knowledge worker failed")
            await asyncio.sleep(10)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None


def meetings_for(server: Any) -> MeetingKnowledge:
    service = getattr(server, "_meeting_knowledge", None)
    if service is None:
        service = MeetingKnowledge(server)
        server._meeting_knowledge = service
    return service
