"""Storage and model access for the dedicated company meeting channel."""

from __future__ import annotations

import asyncio
import json
import time
from functools import partial
from typing import Any

import httpx
from octop_gateway.channels.feishu_shared_meetings import SharedMeetingOptions
from octop_gateway.media import MediaBackend

from octop.config import SharedFeishuMeetingsConfig
from octop.i18n import tr
from octop.infra.agents.providers.probe import provider_headers
from octop.infra.agents.providers.reasoning import (
    reasoning_capability,
    reasoning_request_parameters,
)
from octop.infra.enterprise_resources.models import digest
from octop.infra.enterprise_resources.starter_experts import expert_prompt
from octop.infra.knowledge.meeting_materials import (
    annotate_summary,
    needs_native_materials,
    read_supplement,
)
from octop.infra.knowledge.meetings import TranscriptRecord, summarize_transcript
from octop.infra.knowledge.shared_feishu_summary_push import meeting_bot

_ARCHIVE = "shared_feishu_meetings"


class SharedMeetingArchiveBackend(MediaBackend):
    def __init__(self, files: Any, config: SharedFeishuMeetingsConfig) -> None:
        self._files = files
        self._owner = digest([config.channel_id, config.app_id, config.tenant_key])

    async def save(self, data: bytes, key: str) -> None:
        await asyncio.to_thread(self._files.upsert_file, _ARCHIVE, self._owner, key, data)

    async def read(self, key: str) -> bytes:
        data = await asyncio.to_thread(self._files.get, _ARCHIVE, self._owner, key)
        if data is None:
            raise FileNotFoundError(key)
        return bytes(data)

    async def exists(self, key: str) -> bool:
        return await asyncio.to_thread(self._files.get, _ARCHIVE, self._owner, key) is not None

    async def keys(self) -> list[str]:
        return await asyncio.to_thread(self._files.paths, _ARCHIVE, self._owner)


def shared_meeting_options(
    repos: Any, config: SharedFeishuMeetingsConfig, *, time_zone: str = "Asia/Shanghai"
) -> SharedMeetingOptions:
    return SharedMeetingOptions(
        tenant_key=config.tenant_key,
        archive_backend=SharedMeetingArchiveBackend(repos.control_file_repo, config),
        summarize=partial(_summarize, repos, config, time_zone=time_zone),
        message=lambda key: tr(f"knowledge.meetings.shared.{key}", "zh"),
        time_zone=time_zone,
    )


async def _summarize(
    repos: Any,
    config: SharedFeishuMeetingsConfig,
    record: dict[str, Any],
    *,
    time_zone: str = "Asia/Shanghai",
) -> str:
    source = TranscriptRecord.model_validate(record)
    if source.app_id != config.app_id or source.status != "ended" or not record.get("admitted"):
        raise ValueError("Invalid shared meeting capture")
    provider_name, _, model_id = config.model_ref.partition("/")
    row = await asyncio.to_thread(repos.provider_repo.get_by_name, provider_name)
    if (
        row is None
        or not row.enabled
        or row.kind not in {"openai", "openai_compatible", "custom", "deepseek"}
        or not row.api_key
        or not row.base_url
        or not row.base_url.startswith("https://")
    ):
        raise ValueError("Shared meetings require a dedicated HTTPS chat-completions provider")
    model = next(
        (
            item
            for item in row.get_models()
            if item.get("id") == model_id and item.get("enabled", True)
        ),
        None,
    )
    if model is None:
        raise ValueError("Shared meeting model is unavailable")
    headers = {"Authorization": f"Bearer {row.api_key}", **provider_headers(row)}
    prompt = (
        (await asyncio.to_thread(expert_prompt, "meeting-organizer"))
        + "\n\n"
        + tr("knowledge.meetings.format_prompt", "zh")
        + "\n\n"
        + tr("knowledge.meetings.shared.summary_rule", "zh")
    )
    text = "\n".join(
        json.dumps(
            {"source": f"S{index}", "speaker": line.sender_name, "text": line.text},
            ensure_ascii=False,
        )
        for index, line in enumerate(
            sorted(source.lines, key=lambda line: (line.timestamp, line.key)), 1
        )
    )
    coverage = ""
    if needs_native_materials(record):
        channel = await asyncio.to_thread(repos.channel_repo.get, config.channel_id)
        if not channel or not channel.enabled or channel.kind != "feishu":
            raise RuntimeError("Meeting channel unavailable")
        cfg = json.loads(channel.config_json)
        if cfg.get("app_id") != config.app_id or cfg.get("shared_meeting_only") is not True:
            raise RuntimeError("Meeting channel scope changed")
        bot = meeting_bot(cfg)
        try:
            attendees = await bot.finished_meeting_attendees(source.meeting_id)
            if not attendees or source.inviter_id not in attendees:
                raise RuntimeError("Meeting attendance not confirmed")
            native = await read_supplement(bot, record, time.time())
        finally:
            await bot._close_http()
        if not native:
            raise RuntimeError("Awaiting native meeting materials")
        prompt += "\n\n" + tr("knowledge.meetings.native.merge_rule", "zh")
        text = native.combine(text, len(source.lines), "zh")
        coverage = native.describe(record, "zh", time_zone)
    overrides = reasoning_request_parameters(
        reasoning_capability(model, base_url=row.base_url), mode="disabled", effort=None
    )
    async with httpx.AsyncClient(timeout=60, follow_redirects=False) as client:

        async def complete(chunk: str) -> str:
            try:
                response = await client.post(
                    row.base_url.rstrip("/") + "/chat/completions",
                    headers=headers,
                    json={
                        "model": model_id,
                        "stream": False,
                        "max_tokens": 6000,
                        **overrides.get("model_fields", {}),
                        **overrides.get("extra_body", {}),
                        "messages": [
                            {"role": "system", "content": prompt},
                            {"role": "user", "content": chunk},
                        ],
                    },
                )
                response.raise_for_status()
                choice = response.json()["choices"][0]
                content = choice["message"]["content"]
                if (
                    choice.get("finish_reason") == "length"
                    or not isinstance(content, str)
                    or not content.strip()
                ):
                    raise ValueError("Invalid shared meeting completion")
                if len(content) > 10000:
                    raise ValueError("Shared meeting completion exceeds the reduction limit")
                return content.strip()
            except (httpx.HTTPError, KeyError, IndexError, TypeError) as error:
                raise RuntimeError("Shared meeting model unavailable") from error

        async with asyncio.timeout(180):
            result = await summarize_transcript(text, complete, "zh")
            return annotate_summary(result, coverage) if coverage else result
