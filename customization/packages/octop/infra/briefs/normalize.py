"""Deterministic normalization, tool-blueprint extraction, redaction, and preference rendering."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

from octop.infra.db.repos.user_briefs import UserExpertPreferenceRow, UserQueryDigestRow

_BUILTIN_TOOLS = frozenset(
    {
        "execute",
        "ls",
        "read_file",
        "write_file",
        "edit_file",
        "glob",
        "grep",
        "tool",
        "tool_search",
        "search_tools",
        "load_tools",
        "current_time",
        "write_todos",
        "conversation_history",
        "send_file_to_user",
        "memory_save",
        "memory_search",
        "memory_recall",
        "expert_tasks",
        "acp_runner",
        "agent_list",
        "ask_agent",
        "cron_create",
        "cron_list",
        "cron_delete",
        "browser_use",
        "web_fetch",
        "searchfree_search",
    }
)

_START_DATE_KEYS = frozenset(
    {"start", "startdate", "start_date", "from", "createdfrom", "datestart", "begindate"}
)
_END_DATE_KEYS = frozenset(
    {
        "end",
        "enddate",
        "end_date",
        "to",
        "createdto",
        "dateend",
        "date",
        "business_date",
        "target_date",
    }
)
_PERIOD_KEYS = frozenset({"period", "month", "week", "year_month", "yearmonth"})

_ISO_DATE_RE = re.compile(r"^\d{4}[-/]\d{1,2}(?:[-/]\d{1,2})?$")
_YEAR_WEEK_RE = re.compile(r"^\d{4}-?W\d{1,2}$", re.IGNORECASE)

# Single explicit date token (Chinese & ISO).
_DATE_ATOM = (
    r"(?:(?:20\d{2}\s*年\s*)?(?:\d{1,2}|[一二三四五六七八九十]{1,2})\s*月(?:\s*\d{1,2}\s*[日号]|份)?"
    r"|20\d{2}[-/.]\d{1,2}(?:[-/.]\d{1,2})?"
    r"|\b\d{1,2}[-/]\d{1,2}\b"
    r"|第\s*\d{1,2}(?:\s*[-~—至到]\s*\d{1,2})?\s*周"
    r"|20\d{2}\s*年"
    r"|\b20\d{2}-?W\d{1,2}\b)"
)

# Strip date ranges (e.g., "12月18日到12月24日", "2026-12-01~2026-12-07") first,
# then single explicit dates — avoids stripping "到"/"至"/"-" inside normal words like "到货时效" or "B-端".
_EXPLICIT_DATE_RANGE_RE = re.compile(
    rf"{_DATE_ATOM}\s*(?:至|到|~|—|–|-)\s*{_DATE_ATOM}",
    re.IGNORECASE,
)
_EXPLICIT_DATE_RE = re.compile(_DATE_ATOM, re.IGNORECASE)

# Relative time tokens stripped for template canonicalization.
_RELATIVE_TIME_RE = re.compile(
    r"大前天|前天|昨天|昨日|今天|今日|明天|明日|昨日至今|截至目前|截至今日|截止目前|截止今日"
    r"|上上周|上周|本周|这周|这一周|上一周|近\s*\d+\s*[天日周月]|最近\s*\d+\s*[天日周月]"
    r"|最近一周|近一周|最近一个月|近一个月|近一月|最近一月|上个月|上月|本月|这个月|当月"
    r"|上半年|下半年|今年|去年|本轮|上一轮|当日|当天|最近|最新|近期|刚才|现在"
    r"|\b(?:today|yesterday|this\s+week|last\s+week|past\s+\d+\s+days?|last\s+\d+\s+days?|"
    r"this\s+month|last\s+month|recent|latest)\b",
    re.IGNORECASE,
)

# Empty brackets left behind after removing parenthesized dates like "(2026-12-01~12-07)".
_EMPTY_PARENS_RE = re.compile(r"[（(]\s*(?:至|到|~|—|–|-)?\s*[)）]")

# Conversational fillers removed when generating canonical template key.
_FILLER_RE = re.compile(
    r"请问|麻烦|请你|请|帮我|给我|替我|能不能|可以|重新|再|顺便|简单|大概|就是|那个|这个|"
    r"查一下|查下|看一下|看下|帮我看下|帮我查下|统计一下|统计下|分析一下|分析下|汇总一下|汇总下|"
    r"总结一下|总结下|对比分析一下|对比一下|告诉我|一下|怎么样|咋样|如何|是多少|是多久|有没有|"
    r"吗|呢|呀|啊|吧|了|的|谢谢|多谢|嗯|呃|"
    r"\b(?:please|can\s+you|could\s+you|help\s+me|check|show\s+me|tell\s+me|what\s+is|how\s+is)\b",
    re.IGNORECASE,
)

_PUNCT_SPACE_RE = re.compile(r"[\s,，。！？!?、;；:：\"'“”‘’()（）\[\]【】{}<>《》·•…\-_—~|/\\]+")

_LOW_SIGNAL_EXACT = frozenset(
    {
        "好的",
        "好",
        "收到",
        "明白",
        "谢谢",
        "ok",
        "yes",
        "no",
        "继续",
        "文件呢",
        "显示不出来",
        "查到了吗",
        "查到了吗？",
        "好了吗",
        "什么意思",
        "为什么",
        "怎么了",
        "重试",
        "再试一次",
    }
)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{12,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer [REDACTED]"),
    (
        re.compile(
            r"(?i)(?<![A-Za-z0-9])([A-Za-z0-9_]*(?:password|passwd|secret|api_key|apikey|token))"
            r"\s*([=:])\s*([A-Za-z0-9._~+/=-]{4,}|[^\s,，。！？!?；;：:、()（）\[\]【】\"'`]+)"
        ),
        r"\1\2[REDACTED]",
    ),
    (re.compile(r"\b1[3-9]\d{9}\b"), "[REDACTED_PHONE]"),
    (re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"), "[REDACTED_EMAIL]"),
)

_FOCUS_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("质退", "质退率"),
    ("自退", "质退率"),
    ("售后", "售后质量"),
    ("交付时效", "交付时效"),
    ("供应商", "供应商绩效"),
    ("积压", "在制积压"),
    ("超时", "超时率"),
    ("通过率", "初检/维修通过率"),
    ("初检", "初检效率"),
    ("负利润", "负利润/毛利"),
    ("富利润", "负利润/毛利"),
    ("负毛利", "负利润/毛利"),
    ("亏损", "负利润/毛利"),
    ("点检", "设备点检"),
    ("词元", "词元/算力用量"),
    ("配件", "配件出库/时效"),
    ("品类", "品类运营"),
    ("需求", "需求进展"),
    ("项目", "项目管理"),
    ("培训", "培训管理"),
    ("杭州", "杭州仓/区域"),
    ("深圳", "深圳仓/区域"),
    ("东莞", "东莞仓/区域"),
    ("B端", "B端"),
    ("C端", "C端"),
)


@dataclass(frozen=True)
class NormalizedQuestion:
    template_key: str
    template_title: str
    canonical_prompt: str
    question_summary: str


def redact_text(text: str) -> str:
    """Strip common credential/PII tokens from persisted summaries."""
    cleaned = text
    for pattern, repl in _SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned


def extract_message_payload(message_json: str) -> dict[str, Any] | None:
    try:
        loaded = json.loads(message_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(loaded, dict):
        return None
    data = loaded.get("data")
    return data if isinstance(data, dict) else loaded


def extract_human_question(message_json: str) -> str | None:
    """Return clean user question text, or None for internal/orchestration/low-signal messages."""
    payload = extract_message_payload(message_json)
    if payload is None:
        return None
    extra = payload.get("additional_kwargs")
    if isinstance(extra, dict):
        if extra.get("octop_internal_event"):
            return None
        display = extra.get("octop_display_text")
        if isinstance(display, str) and display.strip():
            raw_text = display
        else:
            raw_text = _flatten_content(payload.get("content"))
    else:
        raw_text = _flatten_content(payload.get("content"))

    text = raw_text.split("\n\n<memory-context>", 1)[0].strip()
    if not text:
        return None
    # Skip slash commands and JSON task/orchestration briefs.
    if text.startswith("/"):
        return None
    if text.startswith("{") and any(
        marker in text[:160]
        for marker in ('"brief"', '"task_brief"', '"task_excerpt"', '"coordination_context"')
    ):
        return None
    if text.startswith("【定时任务") or text.startswith("[Scheduled"):
        return None
    # Skip internal peer-delegation briefs written in plain text.
    if text.startswith("你是「") and "本次任务" in text[:120]:
        return None
    if (text.startswith(("http://", "https://"))) and " " not in text and "\n" not in text:
        return None

    collapsed = " ".join(text.split())
    if collapsed.lower() in _LOW_SIGNAL_EXACT:
        return None
    # Remove punctuation to check effective length.
    effective = _PUNCT_SPACE_RE.sub("", collapsed)
    if len(effective) < 6:
        return None
    return collapsed


def extract_ai_answer(message_json: str) -> tuple[str, list[dict[str, Any]]] | None:
    """Return (text, tool_calls) for an AI message, skipping team progress placeholders."""
    payload = extract_message_payload(message_json)
    if payload is None:
        return None
    extra = payload.get("additional_kwargs")
    if isinstance(extra, dict) and extra.get("team_progress") is True:
        return None
    text = _flatten_content(payload.get("content")).strip()
    raw_calls = payload.get("tool_calls")
    tool_calls = (
        [tc for tc in raw_calls if isinstance(tc, dict)] if isinstance(raw_calls, list) else []
    )
    return text, tool_calls


def _flatten_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in (None, "text"):
                val = item.get("text")
                if isinstance(val, str):
                    parts.append(val)
        return "\n".join(parts)
    return ""


def normalize_question_template(question: str) -> NormalizedQuestion | None:
    """Strip dates & relative time tokens and produce a stable template key & title."""
    cleaned = redact_text(" ".join((question or "").split()))
    if not cleaned:
        return None

    # Take first line / main clause for title & matching when user pastes long context.
    first_line = cleaned.split("\n", 1)[0].strip()
    base = first_line[:240]

    # Step 1: strip explicit date ranges first, then single dates & relative time words.
    de_dated = _EXPLICIT_DATE_RANGE_RE.sub(" ", base)
    de_dated = _EXPLICIT_DATE_RE.sub(" ", de_dated)
    de_dated = _RELATIVE_TIME_RE.sub(" ", de_dated)
    de_dated = _EMPTY_PARENS_RE.sub(" ", de_dated)
    de_dated = re.sub(r"\s+", " ", de_dated).strip(" ,，。！？!?、;；:：")

    # Step 2: strip conversational fillers to build canonical intent signature.
    core = _FILLER_RE.sub(" ", de_dated)
    signature = _PUNCT_SPACE_RE.sub("", core).lower()
    # Require >= 4 substantive (non-filler) characters so retries like "重新再打开一下" are skipped.
    if len(signature) < 4:
        return None

    digest_hex = hashlib.sha1(signature.encode("utf-8")).hexdigest()[:12]
    template_key = f"tpl_{digest_hex}"

    # Collapse spaces left between CJK characters after stripping time words.
    readable = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", de_dated or base)
    # Trim leading polite verbs for crisp display titles.
    readable_title = re.sub(
        r"^(?:请问|麻烦|请你|请|帮我|给我|嗯|呃|那|就是|你)+[\s,，、]*",
        "",
        readable,
    ).strip(" ,，。！？!?、;；:：")
    if len(readable_title) < 4:
        readable_title = readable
    template_title = (
        readable_title[:47].rstrip() + "…" if len(readable_title) > 48 else readable_title
    )
    canonical_prompt = readable[:200]
    question_summary = cleaned[:200]

    return NormalizedQuestion(
        template_key=template_key,
        template_title=template_title,
        canonical_prompt=canonical_prompt,
        question_summary=question_summary,
    )


def summarize_conclusion(answer_text: str, *, max_len: int = 240) -> str:
    """Extract 1-2 concise conclusion sentences from an assistant reply, redacted."""
    if not answer_text or not answer_text.strip():
        return ""
    # Drop fenced code blocks and markdown tables.
    no_code = re.sub(r"```[\s\S]*?```", " ", answer_text)
    lines = [
        re.sub(r"^[#>*\-\s]+", "", line).replace("**", "").replace("`", "").strip()
        for line in no_code.splitlines()
    ]
    non_empty = [
        line
        for line in lines
        if line and not line.startswith("|") and not set(line) <= {"-", ":", "|", " "}
    ]
    if not non_empty:
        return ""

    # Prefer explicit conclusion lines if present.
    preferred = [
        line
        for line in non_empty
        if any(
            k in line[:20] for k in ("结论", "核心结论", "总结", "概览", "Summary", "Conclusion")
        )
    ]
    candidate_lines = preferred[:2] if preferred else non_empty[:2]
    joined = " ".join(candidate_lines)
    # Keep at most 2 sentences without splitting decimal numbers or URLs.
    sentences = [s.strip() for s in re.split(r"(?<=[。！？!?])\s*|(?<=\.)\s+", joined) if s.strip()]
    summary = " ".join(sentences[:2]) if sentences else joined
    summary = redact_text(" ".join(summary.split()))
    if len(summary) > max_len:
        summary = summary[: max_len - 1].rstrip() + "…"
    return summary


def _dedate_args(args: Any) -> dict[str, Any]:
    """Replace date/period parameter values with symbolic placeholders."""
    if isinstance(args, str):
        raw = args.strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        args = parsed
    if not isinstance(args, dict):
        return {}
    result: dict[str, Any] = {}
    for key, val in args.items():
        k_lower = str(key).lower()
        if k_lower in _START_DATE_KEYS:
            result[str(key)] = "{{window_start}}"
        elif k_lower in _END_DATE_KEYS:
            result[str(key)] = "{{window_end}}"
        elif k_lower in _PERIOD_KEYS:
            result[str(key)] = "{{latest_period}}"
        elif isinstance(val, str) and (
            _ISO_DATE_RE.match(val.strip()) or _YEAR_WEEK_RE.match(val.strip())
        ):
            result[str(key)] = "{{dynamic_date}}"
        elif isinstance(val, (str, int, float, bool)) or val is None:
            result[str(key)] = val
        elif isinstance(val, list) and len(val) <= 8:
            result[str(key)] = [v for v in val if isinstance(v, (str, int, float, bool))]
    return result


def extract_tool_blueprint(
    ai_tool_calls: list[dict[str, Any]],
    trajectory_tool_events: list[dict[str, Any]],
    *,
    max_tools: int = 6,
) -> list[dict[str, Any]]:
    """Build a deduplicated, de-dated MCP/domain tool call blueprint for a turn."""
    errored_call_ids: set[str] = set()
    traj_tools: list[tuple[str, dict[str, Any]]] = []

    for evt in trajectory_tool_events:
        raw_payload = evt.get("payload")
        payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else evt
        name = str(payload.get("name") or "").strip()
        call_id = str(payload.get("call_id") or "").strip()
        if evt.get("is_error"):
            if call_id:
                errored_call_ids.add(call_id)
            continue
        if not name or name in _BUILTIN_TOOLS:
            continue
        traj_tools.append((name, _dedate_args(payload.get("args"))))

    ordered: list[tuple[str, dict[str, Any]]] = []
    seen_ai_names: set[str] = set()
    for tc in ai_tool_calls:
        name = str(tc.get("name") or "").strip()
        call_id = str(tc.get("id") or "").strip()
        if not name or name in _BUILTIN_TOOLS or (call_id and call_id in errored_call_ids):
            continue
        seen_ai_names.add(name)
        ordered.append((name, _dedate_args(tc.get("args"))))

    # Supplement with trajectory tool events that were not already captured with args.
    for name, args in traj_tools:
        if name not in seen_ai_names or args:
            ordered.append((name, args))

    blueprint: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for name, args in ordered:
        sig = f"{name}:{json.dumps(args, sort_keys=True, ensure_ascii=False)}"
        if sig in seen_keys:
            continue
        seen_keys.add(sig)
        blueprint.append({"tool": name, "args_template": args})
        if len(blueprint) >= max_tools:
            break
    return blueprint


def infer_preferences_from_digests(digests: list[UserQueryDigestRow]) -> dict[str, Any]:
    """Infer lightweight expression & perspective preferences from recent digests."""
    if not digests:
        return {}

    granularity_counts: Counter[str] = Counter()
    focus_counts: Counter[str] = Counter()
    concise_votes = 0
    table_votes = 0

    for item in digests:
        text = item.question_summary
        if any(k in text for k in ("周", "上周", "本周", "周报", "周维度")):
            granularity_counts["周"] += 1
        if any(k in text for k in ("日", "昨天", "昨日", "今天", "今日", "每天")):
            granularity_counts["日"] += 1
        if any(k in text for k in ("月", "上月", "本月", "月报")):
            granularity_counts["月"] += 1
        if any(k in text for k in ("简单", "大概", "结论", "总结", "概览", "要点")):
            concise_votes += 1
        if any(k in text for k in ("对比", "排名", "表格", "排行", "趋势")):
            table_votes += 1
        for needle, label in _FOCUS_KEYWORDS:
            if needle in text:
                focus_counts[label] += 1

    prefs: dict[str, Any] = {}
    if concise_votes >= 1:
        prefs["style"] = "结论优先，先给核心判断再附关键数据"
    if table_votes >= 2:
        prefs["output_format"] = "对比要点/精简表格"
    if granularity_counts:
        prefs["preferred_granularity"] = granularity_counts.most_common(1)[0][0]
    if focus_counts:
        prefs["focus_topics"] = [topic for topic, _ in focus_counts.most_common(5)]
    return prefs


def render_preference_context(
    pref: UserExpertPreferenceRow,
    *,
    locale: str = "zh",
) -> str:
    """Format a compact 3-5 line preference block for per-turn system context injection."""
    data = pref.preferences
    if not data:
        return ""

    lines: list[str] = []
    style = str(data.get("style") or "").strip()
    output_format = str(data.get("output_format") or "").strip()
    granularity = str(data.get("preferred_granularity") or "").strip()
    focus = data.get("focus_topics")
    custom_note = str(data.get("notes") or "").strip()

    if locale == "en":
        if style:
            lines.append(f"- Expression style: {style}")
        if output_format:
            lines.append(f"- Preferred format: {output_format}")
        if granularity:
            lines.append(f"- Default granularity: {granularity}")
        if isinstance(focus, list) and focus:
            topics = ", ".join(str(x) for x in focus[:5] if str(x).strip())
            if topics:
                lines.append(f"- Recurring focus areas: {topics}")
        if custom_note:
            lines.append(f"- User note: {custom_note[:160]}")
        if not lines:
            return ""
        header = "[Current User Preferences for This Expert (strictly scoped to this user)]"
        return "\n".join([header, *lines[:4]])

    if style:
        lines.append(f"- 表达风格：{style}")
    if output_format:
        lines.append(f"- 偏好呈现：{output_format}")
    if granularity:
        lines.append(f"- 常用周期粒度：{granularity}")
    if isinstance(focus, list) and focus:
        topics = "、".join(str(x) for x in focus[:5] if str(x).strip())
        if topics:
            lines.append(f"- 高频关注维度：{topics}")
    if custom_note:
        lines.append(f"- 补充口径偏好：{custom_note[:160]}")
    if not lines:
        return ""
    header = "【当前用户在本专家下的提问与表达偏好（仅对当前用户生效）】"
    return "\n".join([header, *lines[:4]])
