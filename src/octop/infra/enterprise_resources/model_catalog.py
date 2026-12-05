"""Lossless upstream IDs, capability classification and company AUTO selection."""

from __future__ import annotations

import json
import re
from typing import Any

from octop_harness.context_usage import content_tokens, conversation_tokens_from_messages

AUTO_MODEL = "auto"
_ID = re.compile(r"[\w./:-]{1,160}\Z")
_NON_CHAT = {"embedding", "rerank", "image", "video", "stt", "tts"}
_VISION_FAMILIES = (
    "qwen3.5-plus",
    "qwen3.5-flash",
    "qwen3.6-plus",
    "qwen3.6-flash",
    "qwen3.7-plus",
    "qwen3.7-flash",
    "qwen3.8-max",
    "qwen3.8-flash",
)
_COMPLEX = re.compile(
    r"架构|重构|根因|排查|调试|复杂|深入|详细|推导|证明|权衡|多步骤|多专家|系统设计|"
    r"implement|debug|refactor|architect|root cause|step.by.step|prove|trade.off",
    re.I,
)
_CONTINUE = re.compile(
    r"^(继续|接着|继续做|好[的]?|可以|为什么|然后呢|再展开|具体点|go on|continue|yes|why|elaborate|tell me more)[。.!！?？\s]*$",
    re.I,
)
_SIMPLE = re.compile(
    r"^(你好|谢谢|早上好|晚上好|hi|hello|thanks)[。.!！\s]*$|^(?=.*\d)[\d\s+*/=?.。-]+$", re.I
)


def complexity_hint(messages: list[Any]) -> str | None:
    text = task_text(messages)
    if re.search(r"不需要|不要|无需|\bnot\b|\bno need\b", text, re.I):
        return None
    if _COMPLEX.search(text) or len(text) > 1600:
        return "complex"
    if len(text) < 160 and _SIMPLE.search(text):
        return "simple"
    return None


def model_task(model: dict[str, Any]) -> str:
    declared = str(model.get("task") or "").lower()
    if declared in _NON_CHAT | {"chat"}:
        return declared
    name = str(model.get("id") or "").lower().rsplit("/", 1)[-1]
    endpoints = model.get("supported_endpoint_types") or []
    if "rerank" in name:
        return "rerank"
    if "embedding" in name or model.get("embedding") is True:
        return "embedding"
    if "-tts" in name or name.startswith("tts-"):
        return "tts"
    if "-asr" in name or name.startswith("whisper"):
        return "stt"
    if re.search(r"-(?:t2v|i2v|r2v)(?:-|$)", name) or "video-generation" in endpoints:
        return "video"
    if re.search(r"-(?:t2i|i2i)(?:-|$)", name) or "image-generation" in endpoints:
        return "image"
    return "chat"


def normalize_catalog(
    upstream: list[dict[str, Any]], previous: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Keep disabled choices and metadata; never rename a provider's model ID."""
    saved = {str(item["id"]): item for item in previous}
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in upstream:
        model_id = item.get("id")
        if not isinstance(model_id, str) or not _ID.fullmatch(model_id) or model_id == AUTO_MODEL:
            raise ValueError("invalid upstream model id")
        if model_id in seen:
            raise ValueError("duplicate upstream model id")
        seen.add(model_id)
        old = saved.get(model_id, {})
        row = {**old, **item, "enabled": old.get("enabled", True), "retired": False}
        row.pop("synthetic", None)
        row["task"] = task = model_task(item)
        name = model_id.lower().rsplit("/", 1)[-1]
        if task == "chat":
            row.setdefault("input", ["text"])
            row.setdefault("output", ["text"])
            if name.startswith(_VISION_FAMILIES):
                row["vision"] = True
                row["input"] = list(dict.fromkeys([*row["input"], "image", "video"]))
            # These service aliases have documented 1M context. Other unknown
            # capacities stay unknown instead of inventing a percentage.
            if name in {"deepseek-flash", "deepseek-v4-pro"} or name.startswith(_VISION_FAMILIES):
                row.setdefault("context_window", 1_000_000)
        else:
            row["output"] = [
                {"image": "image", "video": "video", "tts": "audio"}.get(
                    task, "vector" if task == "embedding" else "text"
                )
            ]
            if task == "embedding":
                row["embedding"] = True
        result.append(row)
    result.extend(
        {**item, "enabled": False, "retired": True}
        for item in previous
        if item["id"] not in seen and item["id"] != AUTO_MODEL
    )
    if not result:
        raise ValueError("empty upstream model catalogue")
    return sorted(result, key=lambda model: str(model["id"]))


def chat_models(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        m
        for m in models
        if m.get("enabled", True) and model_task(m) == "chat" and m["id"] != AUTO_MODEL
    ]


def task_text(messages: list[Any]) -> str:
    texts = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in {"user", "human"}:
            continue
        content = message.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            texts.append(
                "\n".join(
                    str(p.get("text") or "")
                    for p in content
                    if isinstance(p, dict) and p.get("type") in {"text", "input_text"}
                )
            )
    latest = texts[-1] if texts else ""
    if _CONTINUE.fullmatch(latest.strip()) and len(texts) > 1:
        previous = next(
            (text for text in reversed(texts[:-1]) if not _CONTINUE.fullmatch(text.strip())),
            texts[-2],
        )
        return previous + "\n" + latest
    return latest


def routing_context(messages: list[Any]) -> str:
    recent = [m for m in messages if isinstance(m, dict) and m.get("role") in {"user", "human"}]
    previous = [
        message for message in recent[:-1] if not _CONTINUE.fullmatch(task_text([message]).strip())
    ][-2:]
    return json.dumps(
        {
            "previous_requests": [task_text([message])[:1200] for message in previous],
            "current_request": task_text([recent[-1]])[:1200] if recent else "",
        },
        ensure_ascii=False,
    )


def select_auto_model(
    models: list[dict[str, Any]],
    messages: list[Any],
    default: str,
    *,
    complexity: str | None = None,
    extra_tokens: int = 0,
) -> str:
    candidates = chat_models(models)
    if not candidates:
        raise ValueError("no enabled chat model")
    text = task_text(messages)
    vision = any(
        isinstance(m, dict)
        and m.get("role") == "user"
        and isinstance(m.get("content"), list)
        and any(
            isinstance(p, dict) and p.get("type") in {"image_url", "input_image", "image", "video"}
            for p in m["content"]
        )
        for m in messages
    )
    if vision:
        candidates = [
            m for m in candidates if m.get("vision") is True or "image" in m.get("input", [])
        ]
        if not candidates:
            raise ValueError("no enabled vision model")
    complex_task = complexity == "complex" or (
        complexity is None and (bool(_COMPLEX.search(text)) or len(text) > 1600)
    )
    preferred = (
        ["aliyun/qwen3.8-max", "aliyun/qwen3.7-plus", "aliyun/qwen3.5-plus"]
        if vision
        else ["deepseek-v4-pro", "aliyun/deepseek-v4-pro", "aliyun/qwen3.8-max"]
        if complex_task
        else ["deepseek-flash", "aliyun/qwen3.8-flash", "aliyun/qwen-flash", default]
    )
    # When the complete request is large, only choose a known fitting context.
    size = conversation_tokens_from_messages(messages) + extra_tokens
    size += sum(
        content_tokens(m.get("content")) + 4
        for m in messages
        if isinstance(m, dict) and m.get("role") == "system"
    )
    fitting = [
        m
        for m in candidates
        if int(m.get("max_input_tokens") or m.get("context_window") or 0) * 0.9 >= size
    ]
    if fitting:
        candidates = fitting
    elif size > 32_000:
        raise ValueError("no model with a known sufficient context")
    return str(
        min(
            candidates,
            key=lambda m: (
                preferred.index(m["id"]) if m["id"] in preferred else len(preferred),
                m["id"],
            ),
        )["id"]
    )


def auto_model_entry(models: list[dict[str, Any]], default: str) -> dict[str, Any] | None:
    available = chat_models(models)
    if not available:
        return None
    selected = {
        select_auto_model(available, [{"role": "user", "content": text}], default)
        for text in ["你好", "请深入分析复杂架构并给出权衡"]
    }
    visual = [m for m in available if m.get("vision") is True or "image" in m.get("input", [])]
    if visual:
        selected.add(
            select_auto_model(
                available,
                [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image_url",
                                "image_url": {"url": "https://example.invalid/reference"},
                            }
                        ],
                    }
                ],
                default,
            )
        )
    windows = [
        int(m.get("context_window") or m.get("max_input_tokens") or 0)
        for m in available
        if m["id"] in selected
    ]
    return {
        "id": AUTO_MODEL,
        "name": "AUTO",
        "task": "chat",
        "enabled": True,
        "synthetic": True,
        "input": ["text", "image"] if visual else ["text"],
        "vision": bool(visual),
        **({"context_window": min(windows)} if windows and all(windows) else {}),
    }


def capability_defaults(
    models: list[dict[str, Any]], current: dict[str, str], *, initialize: bool = True
) -> dict[str, str]:
    result = dict(current)
    for kind in ("embedding", "image", "video", "stt", "tts"):
        candidates = [
            str(m["id"]) for m in models if m.get("enabled", True) and model_task(m) == kind
        ]
        if not initialize and not result.get(kind):
            continue
        if result.get(kind) not in candidates:
            result[kind] = candidates[0] if candidates else ""
    return result
