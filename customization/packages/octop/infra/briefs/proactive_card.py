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
from urllib.parse import urlsplit

from octop.infra.briefs.card import (
    _HASH_MACHINE_SUFFIX,
    BRIEF_MARKER,
    COLOR_ANOMALY,
    COLOR_FINDINGS,
    COLOR_HEALTH,
    COLOR_INFO,
    COLOR_MEMORY,
    COLOR_MUTED,
    COLOR_SUCCESS,
    COLOR_WARNING,
    COLOR_WEEKLY,
    clean_expert_display_name,
    clean_generated_brief,
    feishu_color_box,
    iter_card_nodes,
    plain_brief_line,
    safe_brief_markdown,
    sanitize_visible_text,
)
from octop.infra.briefs.personal_feishu import sanitize_personal_text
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
PROACTIVE_ACTION_MEMORY_KEEP = "proactive_memory_keep"
PROACTIVE_ACTION_MEMORY_DISABLE = "proactive_memory_disable"
ONBOARDING_CONFIRM = "proactive_onboarding_confirm"

PROACTIVE_CARD_ACTIONS = frozenset(
    {
        PROACTIVE_ACTION_EXPAND,
        PROACTIVE_ACTION_DONE,
        PROACTIVE_ACTION_MUTE_CATEGORY,
        PROACTIVE_ACTION_MUTE_SOURCE,
        PROACTIVE_ACTION_ACCEPT_SOURCE,
        PROACTIVE_ACTION_MEMORY_KEEP,
        PROACTIVE_ACTION_MEMORY_DISABLE,
        ONBOARDING_CONFIRM,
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

_RISK_SCENARIOS = frozenset({"R1", "R4", "R7", "C2", "C4", "C6"})
_UNFINISHED_SCENARIOS = frozenset({"C7"})
_NEW_MCP_SCENARIOS = frozenset({"R6", "E3"})
_ACCEPT_SOURCE_SCENARIOS = frozenset({"E3"})
_MEMORY_CHECK_SCENARIOS = frozenset({"E5"})
_PRE_MEETING_SCENARIOS = frozenset({"C5"})
_WEEKLY_REVIEW_SCENARIOS = frozenset({"O5", "E4"})
_MAX_SOURCE_NAME_LEN = 48
_MAX_TITLE_LEN = 120
_MAX_SUMMARY_LEN = 800

_SCENARIO_LABELS: dict[str, str] = {
    "R1": "核心指标异动预警",
    "R4": "数据断更预警",
    "R6": "外部新 MCP 首日体检",
    "R7": "业务源授权失效提醒",
    "C1": "会拍行动项未落地",
    "C2": "数据口径变化提醒",
    "C3": "待跟进闭环提醒",
    "C4": "项目/需求停滞预警",
    "C5": "会前智能备忘",
    "C6": "整改/工单超期未关",
    "C7": "上午这件事停在这里",
    "E1": "效率优化建议",
    "E2": "协作机会发现",
    "E3": "新工具首日体检",
    "E4": "周五周报素材预写",
    "E5": "周日记忆体检",
    "O5": "周度经营复盘",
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
    r"Traceback \(most recent call last\):[\s\S]*?(?=\n\s*\n|\Z)",
    re.MULTILINE,
)
_STACK_FRAME_LINE = re.compile(r'^\s*File "[^"]+", line \d+(?:, in .+)?$')
_INLINE_STACK_FRAME = re.compile(r'File "[^"]+", line \d+(?:, in [A-Za-z0-9_.<>-]+)?')
_UUID_TOKEN = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.I,
)
_IDENT_TOKEN = re.compile(r"[A-Za-z0-9_]+")
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")
_HEX_LETTERS = frozenset("abcdefABCDEF")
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
    raw_action_tokens: dict[str, str]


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
        "memory_items",
        "panel_url",
        "dashboard_url",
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
    raw_source = _str_field(finding, "source_name")
    source_name = _clip(
        clean_expert_display_name(sanitize_proactive_text(raw_source)),
        _MAX_SOURCE_NAME_LEN,
    )
    title = _clip(sanitize_proactive_text(_str_field(finding, "title")), _MAX_TITLE_LEN)
    summary = _clip(sanitize_proactive_text(_str_field(finding, "summary")), _MAX_SUMMARY_LEN)
    draft_markdown = sanitize_proactive_text(
        _str_field(finding, "draft_markdown"), preserve_markdown=True
    )
    evidence_meta = _extract_evidence_meta(_read_attr(finding, "evidence_meta"))
    status = _str_field(finding, "status").lower() or "active"
    raw_tokens = _read_attr(finding, "action_tokens")
    if not isinstance(raw_tokens, Mapping):
        raw_tokens = _read_attr(finding, "action_ids")
    action_tokens = (
        {str(k): str(v).strip() for k, v in raw_tokens.items() if isinstance(v, str) and v.strip()}
        if isinstance(raw_tokens, Mapping)
        else {}
    )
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
        raw_action_tokens=action_tokens,
    )


def _clip(text: str, limit: int) -> str:
    if limit <= 1:
        return text[:limit]
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _is_hex_hash_segment(seg: str, *, standalone: bool) -> bool:
    if not seg or not all(ch in _HEX_CHARS for ch in seg):
        return False
    has_hex_letter = any(ch in _HEX_LETTERS for ch in seg)
    if standalone:
        return (16 <= len(seg) <= 64 and has_hex_letter) or (32 <= len(seg) <= 64)
    return (8 <= len(seg) <= 64 and has_hex_letter) or (32 <= len(seg) <= 64)


def _strip_internal_hash_token(match: re.Match[str]) -> str:
    """Clean internal hex-hash segments per identifier without cross-word lookahead."""
    token = match.group(0)
    if "_" not in token:
        return "" if _is_hex_hash_segment(token, standalone=True) else token
    parts = token.split("_")
    if not any(_is_hex_hash_segment(part, standalone=False) for part in parts):
        return token
    kept = [part for part in parts if part and not _is_hex_hash_segment(part, standalone=False)]
    if len(kept) <= 1 and all(part.isascii() for part in kept):
        return ""
    return "_".join(kept)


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
        line = _INLINE_STACK_FRAME.sub("", line)
        line = _INTERNAL_ID_KV.sub("", line)
        line = _UUID_TOKEN.sub("", line)
        line = _IDENT_TOKEN.sub(_strip_internal_hash_token, line)
        line = _HASH_MACHINE_SUFFIX.sub("", line)
        if not preserve_markdown:
            line = plain_brief_line(line)
        else:
            line = re.sub(r"^#{1,6}\s+(.+)$", r"**\1**", line.strip())
            line = line.strip()
        if not line or _BARE_NUMBER_LINE.match(line):
            continue
        lines.append(" ".join(line.split()) if not preserve_markdown else line)
    return sanitize_visible_text("\n".join(lines).strip(), preserve_markdown=preserve_markdown)


def _card_config() -> dict[str, Any]:
    return {
        "wide_screen_mode": True,
        "update_multi": True,
        "enable_forward": False,
    }


def _plain_text(text: str) -> dict[str, str]:
    return {"tag": "plain_text", "content": sanitize_visible_text(text, preserve_markdown=True)}


def _rich_text(content: str) -> dict[str, Any]:
    return {
        "tag": "div",
        "text": {
            "tag": "lark_md",
            "content": sanitize_visible_text(content, preserve_markdown=True),
        },
    }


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


def _resolve_action_token(
    view: _FindingView,
    action: str,
    action_tokens: Mapping[str, str] | None,
) -> str | None:
    """Return an explicitly issued server action token, or None when unissued."""
    source = action_tokens if action_tokens is not None else view.raw_action_tokens
    raw = source.get(action)
    if not isinstance(raw, str):
        return None
    token = raw.strip()
    return token or None


def _build_buttons(
    specs: Sequence[tuple[str, str, str]],
    *,
    view: _FindingView,
    action_tokens: Mapping[str, str] | None,
    card_version: int,
) -> list[dict[str, Any]]:
    if not view.finding_id:
        return []
    buttons: list[dict[str, Any]] = []
    for label, act, btype in specs[:MAX_PROACTIVE_BUTTONS]:
        token = _resolve_action_token(view, act, action_tokens)
        if token is None:
            continue
        buttons.append(
            {
                "tag": "button",
                "text": _plain_text(label),
                "type": btype,
                "value": proactive_action_value(
                    action=act,
                    action_id=token,
                    finding_id=view.finding_id,
                    card_version=card_version,
                ),
            }
        )
    return buttons


def _safe_link_url(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\t", " ")):
        return None
    parsed = urlsplit(cleaned)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return cleaned
    return None


def _sanitize_memory_refs(refs: Any) -> list[str]:
    if not isinstance(refs, Sequence) or isinstance(refs, (str, bytes)):
        return []
    out: list[str] = []
    for item in refs:
        if isinstance(item, Mapping):
            label = str(
                item.get("summary")
                or item.get("title")
                or item.get("name")
                or item.get("label")
                or ""
            )
        else:
            label = str(item)
        # Strip tracebacks/hashes/markdown first, then redact plaintext emails/phones/tokens/URLs
        # so markdown-stripping never removes the redaction masks (e.g. a***@example.com).
        cleaned = sanitize_personal_text(sanitize_proactive_text(label), max_len=160)
        if cleaned:
            out.append(_clip(cleaned, 40))
    return out


def _build_memory_footnote_line(view: _FindingView) -> str | None:
    refs = _sanitize_memory_refs(view.evidence_meta.get("memory_refs"))
    if not refs:
        return None
    preview = "；".join(refs[:2])
    return _clip(f"🧠 本条参考了 {len(refs)} 条记忆：{preview}", 90)


def _build_footer_notes(view: _FindingView) -> list[dict[str, Any]]:
    notes = [_note(_build_footnote_line(view))]
    mem_line = _build_memory_footnote_line(view)
    if mem_line:
        notes.append(_note(mem_line))
    return notes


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
    if view.scenario_code in _MEMORY_CHECK_SCENARIOS:
        return {
            "template": "indigo",
            "title": _plain_text(_clip(f"🧠 {clean_title}", 64)),
            "subtitle": _plain_text(_clip(f"{source} · {scenario_label}", 64)),
        }
    if view.scenario_code in _PRE_MEETING_SCENARIOS:
        return {
            "template": "wathet",
            "title": _plain_text(_clip(f"🗓️ {clean_title}", 64)),
            "subtitle": _plain_text(_clip(f"会前 30 分钟智能备忘 · {source}", 64)),
        }
    if view.scenario_code in _WEEKLY_REVIEW_SCENARIOS:
        is_o5 = view.scenario_code == "O5"
        return {
            "template": "purple" if is_o5 else "blue",
            "title": _plain_text(_clip(f"{'📊' if is_o5 else '📋'} {clean_title}", 64)),
            "subtitle": _plain_text(_clip(f"{source} · {scenario_label}", 64)),
        }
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


def _memory_check_lines(view: _FindingView) -> list[str]:
    raw_items = view.evidence_meta.get("memory_items")
    lines: list[str] = []
    if isinstance(raw_items, Sequence) and not isinstance(raw_items, (str, bytes)):
        for idx, item in enumerate(raw_items[:5], start=1):
            if not isinstance(item, Mapping):
                continue
            ftype = (
                sanitize_personal_text(
                    sanitize_proactive_text(str(item.get("fact_type") or "记忆")), max_len=32
                )
                or "记忆"
            )
            summary = _clip(
                sanitize_personal_text(
                    sanitize_proactive_text(str(item.get("summary") or "")), max_len=160
                ),
                80,
            )
            written = sanitize_personal_text(
                sanitize_proactive_text(str(item.get("written_date") or "")), max_len=32
            )
            reason = _clip(
                sanitize_personal_text(
                    sanitize_proactive_text(str(item.get("reason") or "")), max_len=80
                ),
                48,
            )
            if not summary:
                continue
            meta_bits = [bit for bit in (f"写入 {written}" if written else "", reason) if bit]
            suffix = f"（{' · '.join(meta_bits)}）" if meta_bits else ""
            lines.append(
                f"{idx}. **【{safe_brief_markdown(ftype)}】**{safe_brief_markdown(summary)}{safe_brief_markdown(suffix)}"
            )
    if lines:
        return lines
    if view.draft_markdown:
        return [
            sanitize_personal_text(sanitize_proactive_text(line), max_len=160)
            for line in view.draft_markdown.splitlines()[:6]
            if line.strip()
        ]
    return []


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
    action_tokens: Mapping[str, str] | None,
    card_version: int,
) -> list[dict[str, Any]]:
    if view.scenario_code in _MEMORY_CHECK_SCENARIOS:
        specs = [
            ("✅ 仍有效", PROACTIVE_ACTION_MEMORY_KEEP, "primary"),
            ("🗑️ 已过时停用", PROACTIVE_ACTION_MEMORY_DISABLE, "default"),
            ("📄 展开详情", PROACTIVE_ACTION_EXPAND, "default"),
        ]
        buttons = _build_buttons(
            specs,
            view=view,
            action_tokens=action_tokens,
            card_version=card_version,
        )
        panel_url = _safe_link_url(
            view.evidence_meta.get("panel_url") or view.evidence_meta.get("dashboard_url")
        )
        if panel_url and len(buttons) < MAX_PROACTIVE_BUTTONS:
            buttons.append(
                {
                    "tag": "button",
                    "text": _plain_text("🧭 查看记忆面板"),
                    "type": "default",
                    "url": panel_url,
                }
            )
        return buttons
    if view.scenario_code in _ACCEPT_SOURCE_SCENARIOS:
        specs = [
            ("✅ 纳入主动发现", PROACTIVE_ACTION_ACCEPT_SOURCE, "primary"),
            ("🚫 排除此业务源", PROACTIVE_ACTION_MUTE_SOURCE, "default"),
            ("📄 展开体检详情", PROACTIVE_ACTION_EXPAND, "default"),
        ]
    elif view.scenario_code in _NEW_MCP_SCENARIOS:
        specs = [
            ("📄 展开体检详情", PROACTIVE_ACTION_EXPAND, "primary"),
            ("✅ 已搞定", PROACTIVE_ACTION_DONE, "default"),
            ("🔕 不再提醒此类", PROACTIVE_ACTION_MUTE_CATEGORY, "default"),
            ("🚫 排除此业务源", PROACTIVE_ACTION_MUTE_SOURCE, "default"),
        ]
    elif view.scenario_code in _PRE_MEETING_SCENARIOS:
        specs = [
            ("📄 展开备忘", PROACTIVE_ACTION_EXPAND, "primary"),
            ("✅ 已搞定", PROACTIVE_ACTION_DONE, "default"),
            ("🔕 不再提醒此类", PROACTIVE_ACTION_MUTE_CATEGORY, "default"),
            ("🚫 排除此业务源", PROACTIVE_ACTION_MUTE_SOURCE, "default"),
        ]
    elif view.scenario_code in _WEEKLY_REVIEW_SCENARIOS:
        specs = [
            ("📄 展开完整草稿", PROACTIVE_ACTION_EXPAND, "primary"),
            ("✅ 已搞定", PROACTIVE_ACTION_DONE, "default"),
            ("🔕 不再提醒此类", PROACTIVE_ACTION_MUTE_CATEGORY, "default"),
            ("🚫 排除此业务源", PROACTIVE_ACTION_MUTE_SOURCE, "default"),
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
    return _build_buttons(
        specs,
        view=view,
        action_tokens=action_tokens,
        card_version=card_version,
    )


def _expanded_buttons(
    view: _FindingView,
    *,
    action_tokens: Mapping[str, str] | None,
    card_version: int,
) -> list[dict[str, Any]]:
    if view.scenario_code in _MEMORY_CHECK_SCENARIOS:
        specs = [
            ("✅ 仍有效", PROACTIVE_ACTION_MEMORY_KEEP, "primary"),
            ("🗑️ 已过时停用", PROACTIVE_ACTION_MEMORY_DISABLE, "default"),
            ("✅ 已搞定", PROACTIVE_ACTION_DONE, "default"),
        ]
        buttons = _build_buttons(
            specs,
            view=view,
            action_tokens=action_tokens,
            card_version=card_version,
        )
        panel_url = _safe_link_url(
            view.evidence_meta.get("panel_url") or view.evidence_meta.get("dashboard_url")
        )
        if panel_url and len(buttons) < MAX_PROACTIVE_BUTTONS:
            buttons.append(
                {
                    "tag": "button",
                    "text": _plain_text("🧭 查看记忆面板"),
                    "type": "default",
                    "url": panel_url,
                }
            )
        return buttons
    if view.scenario_code in _ACCEPT_SOURCE_SCENARIOS:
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
    return _build_buttons(
        specs,
        view=view,
        action_tokens=action_tokens,
        card_version=card_version,
    )


def _card_byte_len(card: dict[str, Any]) -> int:
    return len(json.dumps(card, ensure_ascii=False).encode("utf-8"))


def _finding_box_color(view: _FindingView) -> str:
    if view.scenario_code in _MEMORY_CHECK_SCENARIOS:
        return COLOR_MEMORY
    if view.scenario_code in _PRE_MEETING_SCENARIOS:
        return COLOR_INFO
    if view.scenario_code == "O5":
        return COLOR_WEEKLY
    if view.scenario_code in _WEEKLY_REVIEW_SCENARIOS:
        return COLOR_INFO
    if view.scenario_code in _UNFINISHED_SCENARIOS:
        return COLOR_FINDINGS
    if view.scenario_code in _NEW_MCP_SCENARIOS:
        return COLOR_HEALTH
    if view.priority == "P0" or view.scenario_code in _RISK_SCENARIOS:
        return COLOR_ANOMALY
    return COLOR_WARNING


def _wrap_body(elements: list[dict[str, Any]], color: str) -> list[dict[str, Any]]:
    body = [elem for elem in elements if elem.get("tag") not in {"hr", "note", "action"}]
    rest = [elem for elem in elements if elem.get("tag") in {"hr", "note", "action"}]
    if not body:
        return elements
    return [feishu_color_box(body, color), *rest]


def _card_divs(card: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        elem
        for elem in iter_card_nodes(card.get("elements", []))
        if elem.get("tag") == "div" and isinstance(elem.get("text"), dict)
    ]


def _trim_div_to_fit(card: dict[str, Any], div: dict[str, Any], *, max_bytes: int) -> None:
    if not isinstance(div.get("text"), dict):
        return
    original = str(div["text"].get("content") or "")
    lo, hi = 0, len(original)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = original[:mid].rstrip() + _TRUNCATION_NOTICE
        div["text"]["content"] = candidate
        if _card_byte_len(card) <= max_bytes:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    div["text"]["content"] = best or _TRUNCATION_NOTICE.strip()


def _enforce_card_byte_limit(
    card: dict[str, Any],
    *,
    trimmable_div: dict[str, Any] | None = None,
    max_bytes: int = PROACTIVE_CARD_MAX_BYTES,
) -> dict[str, Any]:
    """Ensure the serialized UTF-8 Feishu card strictly stays within ``max_bytes``."""
    if _card_byte_len(card) <= max_bytes:
        return card
    if trimmable_div is not None:
        _trim_div_to_fit(card, trimmable_div, max_bytes=max_bytes)
    if _card_byte_len(card) > max_bytes:
        divs = [elem for elem in _card_divs(card) if elem is not trimmable_div]
        divs.sort(key=lambda d: len(str(d.get("text", {}).get("content") or "")), reverse=True)
        for div in divs:
            if _card_byte_len(card) <= max_bytes:
                break
            _trim_div_to_fit(card, div, max_bytes=max_bytes)
    while _card_byte_len(card) > max_bytes and len(card.get("elements", [])) > 2:
        removed = False
        elements = card["elements"]
        for idx in range(len(elements) - 2, 0, -1):
            if elements[idx].get("tag") not in {"action", "note"}:
                elements.pop(idx)
                removed = True
                break
        if not removed:
            break
    if _card_byte_len(card) > max_bytes:
        for elem in iter_card_nodes(card.get("elements", [])):
            if elem.get("tag") == "note":
                for part in elem.get("elements", []):
                    if isinstance(part, dict) and isinstance(part.get("content"), str):
                        part["content"] = _clip(part["content"], 48)
        header = card.get("header")
        if isinstance(header, dict):
            for field_name in ("title", "subtitle"):
                obj = header.get(field_name)
                if isinstance(obj, dict) and isinstance(obj.get("content"), str):
                    obj["content"] = _clip(obj["content"], 32)
    if _card_byte_len(card) > max_bytes:
        raise ValueError(f"proactive card exceeds {max_bytes} UTF-8 bytes after truncation")
    return card


def _format_ref_list(refs: Any, *, max_items: int = 3) -> list[str]:
    if not isinstance(refs, Sequence) or isinstance(refs, (str, bytes)):
        return []
    out: list[str] = []
    for item in refs:
        if isinstance(item, Mapping):
            label = str(
                item.get("summary")
                or item.get("title")
                or item.get("name")
                or item.get("label")
                or ""
            )
        else:
            label = str(item)
        cleaned = sanitize_personal_text(sanitize_proactive_text(label), max_len=160)
        if cleaned:
            out.append(_clip(cleaned, 80))
        if len(out) >= max_items:
            break
    return out


def build_proactive_card(
    finding: Mapping[str, Any] | Any,
    *,
    action_tokens: Mapping[str, str] | None = None,
    action_ids: Mapping[str, str] | None = None,
    card_version: int = PROACTIVE_CARD_VERSION,
) -> dict[str, Any]:
    """Build an initial Feishu JSON 1.0 proactive advisor card."""
    view = _normalize_finding(finding)
    resolved_tokens = action_tokens if action_tokens is not None else action_ids
    summary = view.summary
    elements: list[dict[str, Any]] = []
    trimmable_div: dict[str, Any] | None = None

    if view.scenario_code in _MEMORY_CHECK_SCENARIOS:
        if summary:
            elements.append(
                _rich_text(safe_brief_markdown(sanitize_personal_text(summary, max_len=280)))
            )
        mem_lines = _memory_check_lines(view)
        body_text = "\n".join(mem_lines) or "当前无可展示的待核实或过期记忆。"
        trimmable_div = _rich_text(f"**待体检记忆（Top 5）**\n{body_text}")
        elements.append(trimmable_div)
    elif view.scenario_code in _PRE_MEETING_SCENARIOS:
        if summary:
            elements.append(_rich_text(safe_brief_markdown(_clip(summary, 280))))
        if view.draft_markdown:
            preview_lines = view.draft_markdown.splitlines()[:6]
            clipped = _clip("\n".join(preview_lines), 360)
            trimmable_div = _rich_text(f"**会前要点速览**\n{clipped}")
            elements.append(trimmable_div)
        elif not elements:
            trimmable_div = _rich_text("已关联历史会议与相关业务指标，请展开查看会前备忘。")
            elements.append(trimmable_div)
    elif view.scenario_code in _WEEKLY_REVIEW_SCENARIOS:
        if summary:
            elements.append(_rich_text(safe_brief_markdown(_clip(summary, 260))))
        if view.draft_markdown:
            preview_lines = view.draft_markdown.splitlines()[:5]
            clipped = _clip("\n".join(preview_lines), 320)
            preview_title = "周度复盘预览" if view.scenario_code == "O5" else "周报素材预览"
            trimmable_div = _rich_text(f"**{preview_title}**\n{clipped}")
            elements.append(trimmable_div)
        elif not elements:
            trimmable_div = _rich_text("已整理本周重点素材，请点击展开查看完整草稿。")
            elements.append(trimmable_div)
    elif view.scenario_code in _UNFINISHED_SCENARIOS:
        lead = "**上午这件事停在这里**"
        body = f"{lead}\n{safe_brief_markdown(_clip(summary, 280))}" if summary else lead
        elements.append(_rich_text(body))
        if view.draft_markdown:
            preview_lines = view.draft_markdown.splitlines()[:4]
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
    elements.extend(_build_footer_notes(view))
    buttons = _initial_buttons(
        view,
        action_tokens=resolved_tokens,
        card_version=card_version,
    )
    if buttons:
        elements.append({"tag": "action", "actions": buttons})

    card: dict[str, Any] = {
        "config": _card_config(),
        "header": _header_for_finding(view),
        "elements": _wrap_body(elements, _finding_box_color(view)),
    }
    return _enforce_card_byte_limit(card, trimmable_div=trimmable_div)


def build_proactive_action_result_card(
    finding: Mapping[str, Any] | Any,
    *,
    action: str,
    action_tokens: Mapping[str, str] | None = None,
    action_ids: Mapping[str, str] | None = None,
    card_version: int = PROACTIVE_CARD_VERSION,
) -> dict[str, Any]:
    """Build the in-place updated Feishu card after a user clicks a proactive button."""
    if action not in PROACTIVE_CARD_ACTIONS:
        raise ValueError(f"unsupported proactive action: {action!r}")
    view = _normalize_finding(finding)
    resolved_tokens = action_tokens if action_tokens is not None else action_ids
    clean_title = _clip(view.title or "该提醒", 80)
    source = view.source_name or "该业务源"
    footer_notes = _build_footer_notes(view)

    if action == PROACTIVE_ACTION_EXPAND:
        elements: list[dict[str, Any]] = []
        if view.summary:
            summary_text = (
                sanitize_personal_text(view.summary, max_len=400)
                if view.scenario_code in _MEMORY_CHECK_SCENARIOS
                else view.summary
            )
            elements.append(_rich_text(safe_brief_markdown(_clip(summary_text, 400))))
        if view.scenario_code in _MEMORY_CHECK_SCENARIOS and view.draft_markdown:
            draft_text = "\n".join(
                sanitize_personal_text(line, max_len=300)
                for line in view.draft_markdown.splitlines()
                if line.strip()
            )
        else:
            draft_text = view.draft_markdown
        draft_div = _rich_text(draft_text or "暂无补充草稿详情。")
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
        elements.extend(footer_notes)
        buttons = _expanded_buttons(
            view,
            action_tokens=resolved_tokens,
            card_version=card_version,
        )
        if buttons:
            elements.append({"tag": "action", "actions": buttons})
        card: dict[str, Any] = {
            "config": _card_config(),
            "header": _header_for_finding(view),
            "elements": _wrap_body(elements, _finding_box_color(view)),
        }
        return _enforce_card_byte_limit(card, trimmable_div=draft_div)

    result_color = COLOR_SUCCESS
    if action == PROACTIVE_ACTION_DONE:
        header = {
            "template": "green",
            "title": _plain_text("✅ 已标记搞定，不再追问"),
        }
        body = f"**{safe_brief_markdown(clean_title)}**（{safe_brief_markdown(source)}）"
    elif action == PROACTIVE_ACTION_MUTE_CATEGORY:
        result_color = COLOR_MUTED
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
        result_color = COLOR_MUTED
        header = {
            "template": "grey",
            "title": _plain_text("🚫 已排除该业务源的主动提醒"),
        }
        body = (
            f"已排除业务源：**{safe_brief_markdown(source)}**\n"
            "如需恢复，可随时在幕僚面板中一键解除排除。"
        )
    elif action == PROACTIVE_ACTION_MEMORY_KEEP:
        header = {
            "template": "green",
            "title": _plain_text("✅ 已确认记忆仍有效，核验时间已刷新"),
        }
        body = (
            f"**{safe_brief_markdown(clean_title)}**（{safe_brief_markdown(source)}）\n"
            "已刷新最后核验时间，相关记忆将继续参与正常召回。"
        )
    elif action == PROACTIVE_ACTION_MEMORY_DISABLE:
        result_color = COLOR_MUTED
        header = {
            "template": "grey",
            "title": _plain_text("🗑️ 已停用过期记忆，不再参与召回"),
        }
        body = (
            f"**{safe_brief_markdown(clean_title)}**（{safe_brief_markdown(source)}）\n"
            "相关过期记忆已停用，可在记忆面板随时查看历史记录。"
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
            "elements": _wrap_body([_rich_text(body), *footer_notes], result_color),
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
        title = view.title
        summary = view.summary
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
    for elem in iter_card_nodes(card["elements"]):
        if elem.get("tag") == "div":
            parts.append(plain_brief_line(elem["text"]["content"]))
        elif elem.get("tag") == "note":
            parts.append(" ".join(p["content"] for p in elem.get("elements", [])))
    return "\n".join(filter(None, parts))


def render_onboarding_card(
    *,
    locale: str,
    delivery_key: str = "",
    action_id: str = "",
    ready: bool = False,
) -> dict[str, Any]:
    from octop.i18n import tr

    title = tr(
        "proactiveOnboarding.cardReady" if ready else "proactiveOnboarding.cardWelcome", locale
    )
    text = tr("proactiveOnboarding.cardSources", locale)
    elements = _wrap_body([_rich_text(text)], COLOR_SUCCESS if ready else COLOR_INFO)
    if not ready:
        elements.append(
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "type": "primary",
                        "text": _plain_text(tr("proactiveOnboarding.cardConfirm", locale)),
                        "value": proactive_action_value(
                            action=ONBOARDING_CONFIRM, action_id=action_id, finding_id=delivery_key
                        ),
                    }
                ],
            }
        )
    return _enforce_card_byte_limit(
        {
            "config": _card_config(),
            "header": {"template": "green" if ready else "blue", "title": _plain_text(title)},
            "elements": elements,
        }
    )
