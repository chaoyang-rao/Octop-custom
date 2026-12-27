"""Interactive Feishu cards for Phase 3 proactive advisor findings.

Renders three compact JSON 1.0 card layouts (risk/outage/auth alert, unfinished
daytime draft follow-up, and new external MCP day-one health check), in-place
post-action cards, and the Top-3 proactive section embedded in daily briefs.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from octop.infra.briefs.card import (
    BRIEF_MARKER,
    clean_expert_display_name,
    clean_generated_brief,
    plain_brief_line,
    safe_brief_markdown,
)
from octop.infra.utils.locale import Locale

PROACTIVE_CARD_ACTION_KIND = "proactive_card_action"
PROACTIVE_CARD_VERSION = 1
PROACTIVE_CARD_MAX_BYTES = 24_000
MAX_PROACTIVE_BUTTONS = 4
MAX_BRIEF_PROACTIVE_FINDINGS = 3

PROACTIVE_ACTION_EXPAND = "proactive_expand"
PROACTIVE_ACTION_DONE = "proactive_done"
PROACTIVE_ACTION_MUTE_CATEGORY = "proactive_mute_category"
PROACTIVE_ACTION_MUTE_SOURCE = "proactive_mute_source"
PROACTIVE_ACTION_ACCEPT_SOURCE = "proactive_accept_source"

PROACTIVE_CARD_ACTIONS = frozenset(
    {
        PROACTIVE_ACTION_EXPAND,
        PROACTIVE_ACTION_DONE,
        PROACTIVE_ACTION_MUTE_CATEGORY,
        PROACTIVE_ACTION_MUTE_SOURCE,
        PROACTIVE_ACTION_ACCEPT_SOURCE,
    }
)

VALID_PROACTIVE_FINDING_STATUSES = frozenset(
    {
        "active",
        "expanded",
        "done",
        "muted_category",
        "muted_source",
        "dismissed",
    }
)

_RISK_SCENARIOS = frozenset({"R1", "R4", "R7", "C2"})
_UNFINISHED_SCENARIOS = frozenset({"C7"})
_NEW_MCP_SCENARIOS = frozenset({"R6", "E3"})

_SCENARIO_LABELS: dict[str, str] = {
    "R1": "核心指标异动预警",
    "R4": "数据断更预警",
    "R6": "外部新 MCP 首日体检",
    "R7": "业务源授权失效提醒",
    "C2": "数据口径变化提醒",
    "C3": "待跟进闭环提醒",
    "C7": "上午这件事停在这里",
    "E1": "效率优化建议",
    "E2": "协作机会发现",
    "E3": "新工具首日体检",
}

_CATEGORY_LABELS: dict[str, str] = {
    "risk": "风险预警",
    "loop": "闭环跟进",
    "opportunity": "机会发现",
    "efficiency": "效率建议",
}

_PRIORITY_ICONS: dict[str, str] = {
    "P0": "🔴",
    "P1": "🟠",
    "P2": "🟡",
    "P3": "🔵",
}

_COMPLETENESS_LABELS: dict[str, str] = {
    "complete": "数据齐全",
    "partial": "数据尚未齐全",
    "incomplete": "数据尚未齐全",
    "unverified": "完整性待核验",
    "unknown": "完整性待核验",
}

_TRACEBACK_BLOCK = re.compile(
    r"(?:^|\n)Traceback \(most recent call last\):[\s\S]*?(?=\n\s*\n|\Z)",
    re.MULTILINE,
)
_STACK_FRAME_LINE = re.compile(r'^\s*File "[^"]+", line \d+(?:, in .+)?$')
_UUID_TOKEN = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.I,
)
_HEX_HASH = re.compile(
    r"(?<![A-Za-z0-9_])(?:(?=[0-9a-f]{16,64}(?![A-Za-z0-9_]))(?=.*[a-f])[0-9a-f]{16,64}|[0-9a-f]{32,64})(?![A-Za-z0-9_])",
    re.I,
)
_MACHINE_SUFFIX = re.compile(r"(?:\s*·\s*|\s*-\s*)[0-9a-f]{6,12}\b", re.I)
_INTERNAL_ID_KV = re.compile(
    r"\b(?:internal_id|raw_id|row_id|record_pk|sha256|md5)\s*[:=：]\s*[A-Za-z0-9_.-]{3,64}",
    re.I,
)
_BARE_NUMBER_LINE = re.compile(r"^\s*[+-]?\d+(?:,\d{3})*(?:\.\d+)?\s*$")
_HTML_TAG = re.compile(r"</?[A-Za-z][\w:-]*(?:\s[^<>]*)?\s*/?>")
_COMPLETENESS_KV = re.compile(
    r"\bcompleteness\s*[:=：]\s*(unverified|unknown|incomplete|partial|complete)\b",
    re.I,
)
_TIME_META_NOISE = re.compile(r"\b_time_meta\b\s*[:=：]?\s*\{?[^{}\n]*\}?", re.I)
_TRUNCATION_NOTICE = "\n\n…（内容过长已截断，请回复本消息查看完整明细）"


@dataclass(frozen=True)
class _FindingView:
    finding_id: str
    scenario_code: str
    category: str
    priority: str
    source_id: str
    source_name: str
    title: str
    summary: str
    draft_markdown: str
    evidence_meta: dict[str, Any]
    status: str
    raw_action_ids: dict[str, str]
    raw_action_id: str


def _read_attr(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _str_field(obj: Any, key: str, default: str = "") -> str:
    val = _read_attr(obj, key, default)
    if val is None:
        return default
    return str(val).strip()


def _extract_evidence_meta(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if raw is None:
        return {}
    out: dict[str, Any] = {}
    for key in (
        "watermark",
        "collected_at",
        "completeness",
        "watermark_status",
        "source_refs",
        "memory_refs",
        "readonly_ratio",
        "watermark_supported",
        "probe_result",
    ):
        val = getattr(raw, key, None)
        if val is not None:
            out[key] = val
    return out


def _normalize_finding(finding: Mapping[str, Any] | Any) -> _FindingView:
    finding_id = _str_field(finding, "finding_id")
    scenario_code = _str_field(finding, "scenario_code").upper()
    category = _str_field(finding, "category").lower() or "risk"
    priority = _str_field(finding, "priority").upper() or "P1"
    source_id = _str_field(finding, "source_id")
    source_name = clean_expert_display_name(_str_field(finding, "source_name"))
    title = _str_field(finding, "title")
    summary = _str_field(finding, "summary")
    draft_markdown = _str_field(finding, "draft_markdown")
    evidence_meta = _extract_evidence_meta(_read_attr(finding, "evidence_meta"))
    status = _str_field(finding, "status").lower() or "active"
    raw_ids = _read_attr(finding, "action_ids")
    action_ids = (
        {str(k): str(v).strip() for k, v in raw_ids.items() if str(v).strip()}
        if isinstance(raw_ids, Mapping)
        else {}
    )
    raw_action_id = _str_field(finding, "action_id")
    return _FindingView(
        finding_id=finding_id,
        scenario_code=scenario_code,
        category=category,
        priority=priority,
        source_id=source_id,
        source_name=source_name,
        title=title,
        summary=summary,
        draft_markdown=draft_markdown,
        evidence_meta=evidence_meta,
        status=status,
        raw_action_ids=action_ids,
        raw_action_id=raw_action_id,
    )


def _clip(text: str, limit: int) -> str:
    if limit <= 1:
        return text[:limit]
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def sanitize_proactive_text(text: str, *, preserve_markdown: bool = False) -> str:
    """Remove protocol tags, tracebacks, AI narration, internal hashes, and bare numbers."""
    if not text:
        return ""
    cleaned = _TRACEBACK_BLOCK.sub("", text)
    cleaned = BRIEF_MARKER.sub("", cleaned)
    cleaned = _TIME_META_NOISE.sub("", cleaned)
    cleaned = _COMPLETENESS_KV.sub(
        lambda m: _COMPLETENESS_LABELS.get(m.group(1).lower(), "完整性待核验"),
        cleaned,
    )
    cleaned = clean_generated_brief(cleaned)
    lines: list[str] = []
    for raw in cleaned.splitlines():
        if _STACK_FRAME_LINE.match(raw):
            continue
        line = _HTML_TAG.sub("", raw)
        line = _INTERNAL_ID_KV.sub("", line)
        line = _UUID_TOKEN.sub("", line)
        line = _HEX_HASH.sub("", line)
        line = _MACHINE_SUFFIX.sub("", line)
        if not preserve_markdown:
            line = plain_brief_line(line)
        else:
            line = re.sub(r"^#{1,6}\s+(.+)$", r"**\1**", line.strip())
            line = line.strip()
        if not line or _BARE_NUMBER_LINE.match(line):
            continue
        lines.append(" ".join(line.split()) if not preserve_markdown else line)
    return "\n".join(lines).strip()


def _card_config() -> dict[str, Any]:
    return {
        "wide_screen_mode": True,
        "update_multi": True,
        "enable_forward": False,
    }


def _plain_text(text: str) -> dict[str, str]:
    return {"tag": "plain_text", "content": text}


def _rich_text(content: str) -> dict[str, Any]:
    return {"tag": "div", "text": {"tag": "lark_md", "content": content}}


def _note(*lines: str) -> dict[str, Any]:
    return {"tag": "note", "elements": [_plain_text(line) for line in lines if line]}


def proactive_action_value(
    *,
    action: str,
    action_id: str,
    finding_id: str,
    card_version: int = PROACTIVE_CARD_VERSION,
) -> dict[str, Any]:
    """Build the frozen Feishu button callback payload with opaque server IDs only."""
    if action not in PROACTIVE_CARD_ACTIONS:
        raise ValueError(f"unsupported proactive action: {action!r}")
    clean_action_id = str(action_id or "").strip()
    clean_finding_id = str(finding_id or "").strip()
    if not clean_action_id:
        raise ValueError("action_id must be non-empty")
    if not clean_finding_id:
        raise ValueError("finding_id must be non-empty")
    return {
        "kind": PROACTIVE_CARD_ACTION_KIND,
        "action": action,
        "action_id": clean_action_id,
        "finding_id": clean_finding_id,
        "card_version": int(card_version),
    }


def _resolve_action_id(
    view: _FindingView,
    action: str,
    action_ids: Mapping[str, str] | None,
    action_id: str,
) -> str:
    if action_ids and str(action_ids.get(action) or "").strip():
        return str(action_ids[action]).strip()
    if str(action_id or "").strip():
        return str(action_id).strip()
    if view.raw_action_ids.get(action):
        return view.raw_action_ids[action]
    if view.raw_action_id:
        return view.raw_action_id
    fid = view.finding_id or "finding"
    return f"act_{fid}_{action}"


def _button(
    *,
    label: str,
    action: str,
    button_type: str,
    view: _FindingView,
    action_ids: Mapping[str, str] | None,
    action_id: str,
    card_version: int,
) -> dict[str, Any]:
    fid = view.finding_id or "unknown_finding"
    return {
        "tag": "button",
        "text": _plain_text(label),
        "type": button_type,
        "value": proactive_action_value(
            action=action,
            action_id=_resolve_action_id(view, action, action_ids, action_id),
            finding_id=fid,
            card_version=card_version,
        ),
    }


def _build_footnote_line(view: _FindingView) -> str:
    meta = view.evidence_meta
    parts: list[str] = []
    if view.source_name:
        parts.append(f"来源：{view.source_name}")
    watermark_status = str(meta.get("watermark_status") or "").strip()
    if watermark_status == "unknown_external_mcp":
        parts.append("外部新 MCP（口径待核）")
    watermark = sanitize_proactive_text(str(meta.get("watermark") or ""))
    collected_at = sanitize_proactive_text(str(meta.get("collected_at") or ""))
    if watermark:
        parts.append(f"水位线：{watermark}")
    elif collected_at:
        parts.append(f"采集时间：{collected_at}")
    completeness = str(meta.get("completeness") or "").strip().lower()
    if completeness and completeness in _COMPLETENESS_LABELS:
        parts.append(_COMPLETENESS_LABELS[completeness])
    text = " · ".join(parts) if parts else "仅推送给你本人 · 严禁转发"
    return _clip(f"📅 {text}", 90)


def _header_for_finding(view: _FindingView) -> dict[str, Any]:
    clean_title = _clip(sanitize_proactive_text(view.title) or "主动发现提醒", 56)
    scenario_label = _SCENARIO_LABELS.get(
        view.scenario_code,
        _CATEGORY_LABELS.get(view.category, "主动提醒"),
    )
    source = view.source_name or "业务数据源"
    if view.scenario_code in _UNFINISHED_SCENARIOS:
        return {
            "template": "blue",
            "title": _plain_text(f"📝 {clean_title}"),
            "subtitle": _plain_text(f"上午这件事停在这里 · {source}"),
        }
    if view.scenario_code in _NEW_MCP_SCENARIOS:
        title_target = view.source_name or clean_title
        return {
            "template": "turquoise",
            "title": _plain_text(_clip(f"🩺 新业务源首日体检 · {title_target}", 64)),
            "subtitle": _plain_text(_clip(clean_title, 64)),
        }
    template = "red" if view.priority == "P0" else "orange"
    prefix = f"🚨 {view.priority}" if view.priority == "P0" else "⚠️"
    if view.scenario_code in _RISK_SCENARIOS:
        title = _clip(f"{prefix} {clean_title}", 64)
    else:
        title = _clip(f"💡 {clean_title}", 64)
    return {
        "template": template,
        "title": _plain_text(title),
        "subtitle": _plain_text(_clip(f"{source} · {scenario_label}", 64)),
    }


def _mcp_health_summary_lines(view: _FindingView) -> list[str]:
    meta = view.evidence_meta
    lines: list[str] = []
    if meta.get("readonly_ratio") is not None:
        ratio = sanitize_proactive_text(str(meta["readonly_ratio"]))
        if ratio:
            lines.append(f"• **只读工具占比**：{safe_brief_markdown(ratio)}")
    if meta.get("watermark_supported") is not None:
        supported = meta["watermark_supported"]
        label = (
            "支持" if supported is True else ("暂不支持" if supported is False else str(supported))
        )
        lines.append(f"• **水位线支持**：{safe_brief_markdown(sanitize_proactive_text(label))}")
    if meta.get("probe_result"):
        probe = sanitize_proactive_text(str(meta["probe_result"]))
        if probe:
            lines.append(f"• **探针体检结果**：{safe_brief_markdown(_clip(probe, 160))}")
    return lines


def _initial_buttons(
    view: _FindingView,
    *,
    action_ids: Mapping[str, str] | None,
    action_id: str,
    card_version: int,
) -> list[dict[str, Any]]:
    if view.scenario_code in _NEW_MCP_SCENARIOS:
        specs = [
            ("✅ 纳入主动发现", PROACTIVE_ACTION_ACCEPT_SOURCE, "primary"),
            ("🚫 排除此业务源", PROACTIVE_ACTION_MUTE_SOURCE, "default"),
            ("📄 展开体检详情", PROACTIVE_ACTION_EXPAND, "default"),
        ]
    elif view.scenario_code in _UNFINISHED_SCENARIOS:
        specs = [
            ("📄 展开草稿", PROACTIVE_ACTION_EXPAND, "primary"),
            ("✅ 已搞定", PROACTIVE_ACTION_DONE, "default"),
            ("🔕 不再提醒此类", PROACTIVE_ACTION_MUTE_CATEGORY, "default"),
            ("🚫 排除此业务源", PROACTIVE_ACTION_MUTE_SOURCE, "default"),
        ]
    else:
        specs = [
            ("📄 展开详情", PROACTIVE_ACTION_EXPAND, "primary"),
            ("✅ 已搞定", PROACTIVE_ACTION_DONE, "default"),
            ("🔕 不再提醒此类", PROACTIVE_ACTION_MUTE_CATEGORY, "default"),
            ("🚫 排除此业务源", PROACTIVE_ACTION_MUTE_SOURCE, "default"),
        ]
    return [
        _button(
            label=label,
            action=act,
            button_type=btype,
            view=view,
            action_ids=action_ids,
            action_id=action_id,
            card_version=card_version,
        )
        for label, act, btype in specs[:MAX_PROACTIVE_BUTTONS]
    ]


def _expanded_buttons(
    view: _FindingView,
    *,
    action_ids: Mapping[str, str] | None,
    action_id: str,
    card_version: int,
) -> list[dict[str, Any]]:
    if view.scenario_code in _NEW_MCP_SCENARIOS:
        specs = [
            ("✅ 纳入主动发现", PROACTIVE_ACTION_ACCEPT_SOURCE, "primary"),
            ("🚫 排除此业务源", PROACTIVE_ACTION_MUTE_SOURCE, "default"),
            ("✅ 已搞定", PROACTIVE_ACTION_DONE, "default"),
        ]
    else:
        specs = [
            ("✅ 已搞定", PROACTIVE_ACTION_DONE, "primary"),
            ("🔕 不再提醒此类", PROACTIVE_ACTION_MUTE_CATEGORY, "default"),
            ("🚫 排除此业务源", PROACTIVE_ACTION_MUTE_SOURCE, "default"),
        ]
    return [
        _button(
            label=label,
            action=act,
            button_type=btype,
            view=view,
            action_ids=action_ids,
            action_id=action_id,
            card_version=card_version,
        )
        for label, act, btype in specs[:MAX_PROACTIVE_BUTTONS]
    ]


def _card_byte_len(card: dict[str, Any]) -> int:
    return len(json.dumps(card, ensure_ascii=False).encode("utf-8"))


def _enforce_card_byte_limit(
    card: dict[str, Any],
    *,
    trimmable_div: dict[str, Any] | None = None,
    max_bytes: int = PROACTIVE_CARD_MAX_BYTES,
) -> dict[str, Any]:
    """Ensure the serialized UTF-8 Feishu card strictly stays within ``max_bytes``."""
    if _card_byte_len(card) <= max_bytes:
        return card
    if trimmable_div is not None and isinstance(trimmable_div.get("text"), dict):
        original = str(trimmable_div["text"].get("content") or "")
        lo, hi = 0, len(original)
        best = ""
        while lo <= hi:
            mid = (lo + hi) // 2
            candidate = original[:mid].rstrip() + _TRUNCATION_NOTICE
            trimmable_div["text"]["content"] = candidate
            if _card_byte_len(card) <= max_bytes:
                best = candidate
                lo = mid + 1
            else:
                hi = mid - 1
        trimmable_div["text"]["content"] = best or _TRUNCATION_NOTICE.strip()
    while _card_byte_len(card) > max_bytes and len(card.get("elements", [])) > 2:
        # Remove secondary non-action middle elements before touching header/actions.
        removed = False
        elements = card["elements"]
        for idx in range(len(elements) - 2, 0, -1):
            if elements[idx].get("tag") not in {"action", "note"}:
                elements.pop(idx)
                removed = True
                break
        if not removed:
            break
    return card


def _format_ref_list(refs: Any, *, max_items: int = 3) -> list[str]:
    if not isinstance(refs, Sequence) or isinstance(refs, (str, bytes)):
        return []
    out: list[str] = []
    for item in refs:
        if isinstance(item, Mapping):
            label = str(item.get("title") or item.get("name") or item.get("label") or "")
        else:
            label = str(item)
        cleaned = sanitize_proactive_text(label)
        if cleaned:
            out.append(_clip(cleaned, 80))
        if len(out) >= max_items:
            break
    return out


def build_proactive_card(
    finding: Mapping[str, Any] | Any,
    *,
    action_ids: Mapping[str, str] | None = None,
    action_id: str = "",
    card_version: int = PROACTIVE_CARD_VERSION,
) -> dict[str, Any]:
    """Build an initial Feishu JSON 1.0 proactive advisor card."""
    view = _normalize_finding(finding)
    summary = sanitize_proactive_text(view.summary)
    elements: list[dict[str, Any]] = []
    trimmable_div: dict[str, Any] | None = None

    if view.scenario_code in _UNFINISHED_SCENARIOS:
        lead = "**上午这件事停在这里**"
        body = f"{lead}\n{safe_brief_markdown(_clip(summary, 280))}" if summary else lead
        elements.append(_rich_text(body))
        draft_preview = sanitize_proactive_text(view.draft_markdown, preserve_markdown=True)
        if draft_preview:
            preview_lines = draft_preview.splitlines()[:4]
            clipped = _clip("\n".join(preview_lines), 260)
            trimmable_div = _rich_text(f"**草稿预览**\n{clipped}")
            elements.append(trimmable_div)
    elif view.scenario_code in _NEW_MCP_SCENARIOS:
        health_lines = _mcp_health_summary_lines(view)
        if summary:
            health_lines.insert(0, safe_brief_markdown(_clip(summary, 280)))
        content = "\n".join(health_lines) or "已完成只读能力与数据水位线首日体检。"
        trimmable_div = _rich_text(content)
        elements.append(trimmable_div)
    else:
        content = safe_brief_markdown(_clip(summary, 360)) or "发现需优先关注的异常变化。"
        trimmable_div = _rich_text(content)
        elements.append(trimmable_div)

    elements.append({"tag": "hr"})
    elements.append(_note(_build_footnote_line(view)))
    elements.append(
        {
            "tag": "action",
            "actions": _initial_buttons(
                view,
                action_ids=action_ids,
                action_id=action_id,
                card_version=card_version,
            ),
        }
    )

    card: dict[str, Any] = {
        "config": _card_config(),
        "header": _header_for_finding(view),
        "elements": elements,
    }
    return _enforce_card_byte_limit(card, trimmable_div=trimmable_div)


def build_proactive_action_result_card(
    finding: Mapping[str, Any] | Any,
    *,
    action: str,
    action_ids: Mapping[str, str] | None = None,
    action_id: str = "",
    card_version: int = PROACTIVE_CARD_VERSION,
) -> dict[str, Any]:
    """Build the in-place updated Feishu card after a user clicks a proactive button."""
    if action not in PROACTIVE_CARD_ACTIONS:
        raise ValueError(f"unsupported proactive action: {action!r}")
    view = _normalize_finding(finding)
    clean_title = _clip(sanitize_proactive_text(view.title) or "该提醒", 80)
    source = view.source_name or "该业务源"
    footnote = _note(_build_footnote_line(view))

    if action == PROACTIVE_ACTION_EXPAND:
        elements: list[dict[str, Any]] = []
        summary = sanitize_proactive_text(view.summary)
        if summary:
            elements.append(_rich_text(safe_brief_markdown(_clip(summary, 400))))
        draft = sanitize_proactive_text(view.draft_markdown, preserve_markdown=True)
        draft_div = _rich_text(draft or "暂无补充草稿详情。")
        elements.append(draft_div)

        source_refs = _format_ref_list(view.evidence_meta.get("source_refs"))
        memory_refs = _format_ref_list(view.evidence_meta.get("memory_refs"))
        ref_lines: list[str] = []
        if source_refs:
            ref_lines.append(
                "**证据来源**：" + "；".join(safe_brief_markdown(r) for r in source_refs)
            )
        if memory_refs:
            ref_lines.append(
                "**关联记忆**：" + "；".join(safe_brief_markdown(r) for r in memory_refs)
            )
        if ref_lines:
            elements.append(_rich_text("\n".join(ref_lines)))

        elements.append({"tag": "hr"})
        elements.append(footnote)
        elements.append(
            {
                "tag": "action",
                "actions": _expanded_buttons(
                    view,
                    action_ids=action_ids,
                    action_id=action_id,
                    card_version=card_version,
                ),
            }
        )
        card: dict[str, Any] = {
            "config": _card_config(),
            "header": _header_for_finding(view),
            "elements": elements,
        }
        return _enforce_card_byte_limit(card, trimmable_div=draft_div)

    if action == PROACTIVE_ACTION_DONE:
        header = {
            "template": "green",
            "title": _plain_text("✅ 已标记搞定，不再追问"),
        }
        body = f"**{safe_brief_markdown(clean_title)}**（{safe_brief_markdown(source)}）"
    elif action == PROACTIVE_ACTION_MUTE_CATEGORY:
        category_label = _CATEGORY_LABELS.get(view.category, "此类")
        header = {
            "template": "grey",
            "title": _plain_text("🔕 已静音此类提醒，可随时在面板恢复"),
        }
        body = (
            f"已静音类别：**{safe_brief_markdown(category_label)}**\n"
            f"关联发现：{safe_brief_markdown(clean_title)}"
        )
    elif action == PROACTIVE_ACTION_MUTE_SOURCE:
        header = {
            "template": "grey",
            "title": _plain_text("🚫 已排除该业务源的主动提醒"),
        }
        body = (
            f"已排除业务源：**{safe_brief_markdown(source)}**\n"
            "如需恢复，可随时在幕僚面板中一键解除排除。"
        )
    else:  # PROACTIVE_ACTION_ACCEPT_SOURCE
        header = {
            "template": "green",
            "title": _plain_text("✅ 已纳入每日主动发现范围"),
        }
        body = (
            f"已纳入业务源：**{safe_brief_markdown(source)}**\n"
            "后续将按只读策略纳入每日巡检与晨报发现。"
        )

    return _enforce_card_byte_limit(
        {
            "config": _card_config(),
            "header": header,
            "elements": [_rich_text(body), footnote],
        }
    )


def build_brief_proactive_elements(
    proactive_findings: Sequence[Mapping[str, Any]],
    *,
    locale: Locale = "zh",
) -> list[dict[str, Any]]:
    """Render Top-3 single-line proactive findings for embedding inside a daily brief card."""
    lines: list[str] = []
    valid_count = 0
    for item in proactive_findings:
        if not isinstance(item, Mapping) and not hasattr(item, "title"):
            continue
        view = _normalize_finding(item)
        title = sanitize_proactive_text(view.title)
        summary = sanitize_proactive_text(view.summary)
        if not title and not summary:
            continue
        valid_count += 1
        if len(lines) >= MAX_BRIEF_PROACTIVE_FINDINGS:
            continue
        icon = _PRIORITY_ICONS.get(view.priority, "🔵")
        if title and summary and title not in summary:
            conclusion = f"{title}：{summary}"
        else:
            conclusion = summary or title
        conclusion = safe_brief_markdown(_clip(" ".join(conclusion.split()), 72))
        if view.source_name:
            src = safe_brief_markdown(_clip(view.source_name, 20))
            lines.append(f"{icon} **{src}** · {conclusion}")
        else:
            lines.append(f"{icon} {conclusion}")
    if not lines:
        return []

    heading = "💡 **今日幕僚发现**" if locale == "zh" else "💡 **Today's proactive findings**"
    elements: list[dict[str, Any]] = [
        _rich_text(heading),
        _rich_text("\n".join(lines)),
    ]
    overflow = valid_count - len(lines)
    if overflow > 0:
        more_text = (
            f"另有 {overflow} 条幕僚发现，可在面板查看全部"
            if locale == "zh"
            else f"{overflow} more proactive findings available in the dashboard"
        )
        elements.append(_note(more_text))
    return elements


def render_proactive_fallback(finding: Mapping[str, Any] | Any) -> str:
    """Plain-text fallback matching the sanitized proactive card content."""
    card = build_proactive_card(finding)
    header = card["header"]
    parts = [header["title"]["content"]]
    if subtitle := header.get("subtitle", {}).get("content"):
        parts.append(subtitle)
    for elem in card["elements"]:
        if elem.get("tag") == "div":
            parts.append(plain_brief_line(elem["text"]["content"]))
        elif elem.get("tag") == "note":
            parts.append(" ".join(p["content"] for p in elem.get("elements", [])))
    return "\n".join(filter(None, parts))
