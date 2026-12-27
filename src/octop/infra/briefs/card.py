"""Shared presentation for the Feishu daily brief and its dashboard preview."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from itertools import groupby
from typing import Any, Literal

from octop.i18n import tr
from octop.infra.utils.locale import Locale

logger = logging.getLogger(__name__)

SectionKind = Literal["anomaly", "stable"]
SECTION_HEADINGS: dict[str, SectionKind] = {
    "异常项": "anomaly",
    "异常关注": "anomaly",
    "平稳项": "stable",
    "平稳追踪": "stable",
}
WATERMARK_HEADING = "水位线与口径说明"
FOLLOWUP = "直接回复本消息即可继续追问任意指标明细"
CARD_MAX_BYTES = 28_000

_STATUS_ICONS = {"anomaly": "🔴", "stable": "🟢"}
_MARKDOWN_ESCAPES = str.maketrans("*_~[]<>&\\`!#|", "＊＿～［］＜＞＆＼｀！＃｜")
_SCOPE = re.compile(r"^(?:口径|统计期间|统计范围|期间|Scope|Period|Reporting period)\s*[:：]", re.I)
_MACHINE_SUFFIX = re.compile(r"(?:\s*·\s*|\s*-\s*)[0-9a-f]{6,12}$", re.I)
BRIEF_MARKER = re.compile(r"\[(?:ANOMALY\w*|ALL_STABLE\w*)\]", re.I)
_PROCESS = re.compile(
    r"^(?:(?:我|我们|I|we)\s*)?(?:(?:会|将|要|先|正在|接下来|首先|需要|现在)\s*)*"
    r"(?:加载(?:所需|相关|一下)?工具|读取工具|调用工具|准备调用|拉取数据|查询数据|"
    r"正在查询|正在获取|正在拉取|先拉取|加载\s*schema|(?:will\s+)?(?:load|call)\s+(?:the\s+)?tools?\b|schema\b)",
    re.I,
)
_UNIT = re.compile(
    r"\s*(?:个百分点|百万元|亿元|万元|千元|小时|分钟|毫秒|工时|工作日|元|天|秒|"
    r"[%％]|(?:pp|hours?|hrs?|days?|minutes?|seconds?|items?|units?|orders?)\b|"
    r"件|台|单|次|个|家|批|起|条|人|倍|年|月|日|周|万|亿|公里|千米|米|吨|千克)",
    re.I,
)
_NUMBER = re.compile(r"(?<![A-Za-z0-9_.])(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")
_QUANTITY = re.compile(_NUMBER.pattern + _UNIT.pattern, re.I)
_DATE_TIME = re.compile(
    r"(?<![\d.])(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|"
    r"\d{1,2}-\d{1,2}|\d{1,2}:\d{2}(?::\d{2})?)(?![\d.])"
)
_PP_CHANGE = re.compile(
    r"(?:[▼↓▲↑+−-]|上升|下降|上行|下行|提高|回落|减少|增加|下滑|变化(?:了|为)?)"
    r"\s*(\d+(?:\.\d+)?)\s*(?:pp\b|个百分点)",
    re.I,
)
_CRITICAL = re.compile(
    r"超标|超限|预警|告警|断更|断档|缺失|不可用|未上传|未达标|低于.{0,8}(?:阈值|红线)|"
    r"数据.{0,5}(?:延迟|滞后|未更新)|逾期|超期"
)
_NO_ALERT = re.compile(r"^(?:无异常|未发现异常|各项平稳|核心指标平稳|暂无异常)")

_TECHNICAL = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+|_time_meta|"
    r"[a-z]+[A-Z][A-Za-z]+|sales|qualityReturns|netQualityReturns|completeness|crawl_time)"
    r"(?![A-Za-z0-9_])",
)
_COMPLETENESS = re.compile(
    r"\bcompleteness\s*[:=：]\s*(unverified|unknown|incomplete|partial|complete)\b",
    re.I,
)
_FORMULA = re.compile(r"(?:公式|算法|除以|分子|分母|https?://|[=＝÷]|\bformula\b)", re.I)
_FOOTER_WORDS = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")

_HEADING = re.compile(r"^#{1,6}\s+")
_LIST = re.compile(r"^(?:[-*+•]\s+|\d+[.)]\s+)")
_METRIC = re.compile(r"^\*\*(.+?)\*\*(?:\s*[：:]\s*(.*))?$")
_LEGACY_SECTION = re.compile(r"^【(异常关注|平稳追踪|异常)】\s*")


def plain_brief_line(text: str) -> str:
    """Remove formatting syntax and retain literal text, numbers and URLs."""
    text = BRIEF_MARKER.sub("", text).strip()
    if re.match(r"^>\s*[+-]?\d", text):
        text = "＞" + text[1:]
    text = _LIST.sub("", _HEADING.sub("", text.removeprefix("> ").strip()))
    text = re.sub(r"!?\[([^\]\n]+)\]\(([^)\n]+)\)", r"\1（\2）", text)
    text = re.sub(r"</?[A-Za-z][\w:-]*(?:\s[^<>]*)?\s*/?>", "", text)
    text = text.replace("**", "").replace("__", "").replace("~~", "").replace("`", "")
    return re.sub(r"(?<!\w)([_*])([^_*\n]+)\1(?!\w)", r"\2", text).strip()


def clean_generated_brief(text: str) -> str:
    """Drop protocol tags and process narration before parsing Markdown."""
    lines: list[str] = []
    for raw in BRIEF_MARKER.sub("", text).splitlines():
        parts = [
            part
            for part in re.split(r"(?<=[。！？；])\s*", raw)
            if not _PROCESS.match(plain_brief_line(part))
        ]
        line = "".join(parts).strip()
        readable = plain_brief_line(line)
        if (
            readable
            and not re.fullmatch(r"[#*>_~`•+：:\s-]+", readable)
            and not readable.startswith(("偏好已应用：", "偏好已应用:"))
        ):
            lines.append(line)
    return "\n".join(lines)


def has_unitless_metric_number(text: str) -> bool:
    """Require an explicit unit for metric values, while allowing dates and clock times."""
    text = _DATE_TIME.sub(" ", text)
    return any(_UNIT.match(text, match.end()) is None for match in _NUMBER.finditer(text))


def _small_rate_change(text: str) -> bool:
    if _CRITICAL.search(text) or not re.search(r"率|占比|比率|%", text):
        return False
    changes = _PP_CHANGE.findall(text)
    return bool(changes) and all(Decimal(value) <= Decimal("0.05") for value in changes)


def safe_brief_markdown(text: str) -> str:
    return text.translate(_MARKDOWN_ESCAPES)


def clean_expert_display_name(name: str) -> str:
    """Strip machine suffixes and the role label from a business display name."""
    clean = " ".join(plain_brief_line(name).split())
    clean = _MACHINE_SUFFIX.sub("", clean).strip()
    return clean.removesuffix("专家").rstrip() or clean


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _without_source_prefix(text: str, source: str) -> str:
    # Older prose can contain either a single business prefix or a name plus its machine suffix.
    for match in reversed(list(re.finditer(r"\s*[·｜|：:]\s*", text))):
        if clean_expert_display_name(text[: match.start()]) == source and source:
            return text[match.end() :]
    return text


def brief_watermark(lines: Iterable[str], *, source: str, locale: Locale = "zh") -> str:
    """Keep one short, readable cutoff statement and omit technical formulas."""
    clauses: list[str] = []
    for line in lines:
        clean = _without_source_prefix(plain_brief_line(line).removeprefix("📅 "), source)
        clean = _SCOPE.sub("", clean).strip()
        clean = _COMPLETENESS.sub(
            lambda m: tr(f"briefs.completeness.{m[1].lower()}", locale), clean
        )
        for clause in re.split(r"[，,；;。]|[（()）]", clean):
            clause = " ".join(clause.strip(" ：:").split())
            if clause and not _TECHNICAL.search(clause) and not _FORMULA.search(clause):
                if locale == "zh" and (
                    not re.search(r"[\u3400-\u9fff]", clause)
                    or any(word not in {"KPI", "SLA"} for word in _FOOTER_WORDS.findall(clause))
                ):
                    continue
                if clause not in clauses:
                    clauses.append(clause)
    prefix = f"📅 {source}：" if source else "📅 "
    cutoff = "，".join(clauses) or tr("briefs.cutoffPending", locale)
    return _clip(prefix + cutoff, 45)


@dataclass
class BriefMetric:
    title: str = ""
    lines: list[str] = field(default_factory=list)
    source: str = ""


@dataclass(frozen=True)
class BriefSection:
    kind: SectionKind
    metrics: list[BriefMetric]


@dataclass(frozen=True)
class BriefPresentation:
    expert_name: str
    preference: str
    sections: list[BriefSection]
    notes: list[str]
    aggregate: bool = False


def present_brief(
    text: str,
    *,
    expert_name: str,
    has_anomaly: bool,
    timezone_name: str,
    preference: str = "",
    locale: Locale = "zh",
) -> BriefPresentation:
    """Split the requested Markdown layout, retaining prose from older generators."""
    sections: dict[SectionKind, list[BriefMetric]] = {"anomaly": [], "stable": []}
    expert_name = clean_expert_display_name(expert_name)
    notes: list[str] = []
    scopes: list[str] = []
    kind: SectionKind = "anomaly" if has_anomaly else "stable"
    metric: BriefMetric | None = None
    in_footer = False
    for raw in clean_generated_brief(text).splitlines():
        clean = plain_brief_line(raw)
        if (
            not clean
            or clean in {"---", "[ALL_STABLE]", "[ANOMALY]"}
            or clean.removeprefix("💬 ").startswith("直接回复本消息")
        ):
            continue
        if clean.startswith(("每日专家早报", "偏好已应用：")) and raw.startswith(("#", ">")):
            continue
        label = clean.strip("【】 ：:")
        if label in SECTION_HEADINGS:
            kind = SECTION_HEADINGS[label]
            metric = None
            in_footer = False
            continue
        if label in {WATERMARK_HEADING, "口径与水位线", "水位线与口径"}:
            in_footer = True
            continue
        legacy = _LEGACY_SECTION.match(clean)
        if legacy:
            kind = "stable" if legacy[1] == "平稳追踪" else "anomaly"
            raw = _LEGACY_SECTION.sub("", _LIST.sub("", raw))
            clean = plain_brief_line(raw)
            metric = None
            in_footer = False
        if in_footer:
            notes.append(clean)
            continue
        if _SCOPE.match(clean):
            scopes.append(clean)
            continue
        heading = _METRIC.fullmatch(_LIST.sub("", raw)) or re.fullmatch(r"^#{3,6}\s+(.+)$", raw)
        if heading:
            metric = BriefMetric(
                title=_without_source_prefix(plain_brief_line(heading[1]), expert_name)
            )
            sections[kind].append(metric)
            if heading.lastindex == 2 and heading[2]:
                metric.lines.append(plain_brief_line(heading[2]))
        else:
            if metric is None:
                metric = BriefMetric()
                sections[kind].append(metric)
            metric.lines.append(clean)

    visible: dict[SectionKind, list[BriefMetric]] = {"anomaly": [], "stable": []}
    for section_kind, metrics in sections.items():
        for item in metrics:
            title = _clip(item.title, 100)
            lines = [
                clean
                for line in item.lines
                if (clean := _without_source_prefix(line, expert_name))
                and not has_unitless_metric_number(clean)
            ]
            if has_unitless_metric_number(title) or (item.lines and not lines):
                continue
            if not title and (
                not lines or (section_kind == "anomaly" and _NO_ALERT.match(lines[0]))
            ):
                continue
            target = section_kind
            if target == "anomaly" and _small_rate_change(" ".join([title, *lines])):
                target = "stable"
            if target == "stable":
                compact = [_clip("；".join(lines), 130)] if lines else []
            else:
                compact = [_clip(lines[0], 110)] if lines else []
                if details := " ".join(lines[1:]):
                    compact.append(_clip(details, 40))
            compact = [line for line in compact if not has_unitless_metric_number(line)]
            if compact or (title and not item.lines):
                visible[target].append(BriefMetric(title=title, lines=compact))
    return BriefPresentation(
        expert_name=expert_name,
        preference=preference,
        sections=[BriefSection(kind, metrics[:2]) for kind, metrics in visible.items() if metrics],
        notes=[brief_watermark(notes or scopes, source=expert_name, locale=locale)],
    )


def _counts(brief: BriefPresentation) -> tuple[int, int]:
    return (
        sum(len(section.metrics) for section in brief.sections if section.kind == "anomaly"),
        sum(len(section.metrics) for section in brief.sections if section.kind == "stable"),
    )


def _labels(
    brief: BriefPresentation, biz_date: str, has_anomaly: bool, locale: Locale
) -> tuple[str, str, str]:
    weekday = date.fromisoformat(biz_date).weekday()
    weekdays = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
    if locale == "en":
        weekdays = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    anomalies, _ = _counts(brief)
    state = tr("briefs.anomaly" if has_anomaly else "briefs.stable", locale)
    if has_anomaly and anomalies:
        state = tr("briefs.anomalyCount", locale, count=anomalies)
    title = f"📊 {tr('briefs.title', locale)}"
    if not brief.aggregate and brief.expert_name:
        title += f" · {_clip(clean_expert_display_name(brief.expert_name), 100)}"
    subtitle = f"{biz_date} {weekdays[weekday]} · {state}"
    return title, subtitle, f"💬 {tr('briefs.followup', locale)}"


def _plain_text(text: str) -> dict[str, str]:
    return {"tag": "plain_text", "content": text}


def _rich_text(content: str) -> dict[str, Any]:
    return {"tag": "div", "text": {"tag": "lark_md", "content": content}}


def _note(*lines: str) -> dict[str, Any]:
    return {"tag": "note", "elements": [_plain_text(line) for line in lines if line]}


def _overview(brief: BriefPresentation, locale: Locale) -> str:
    sources = list(
        dict.fromkeys(
            metric.source or brief.expert_name
            for section in brief.sections
            for metric in section.metrics
            if metric.source or brief.expert_name
        )
    )
    if not sources:
        return ""
    anomalies, stable = _counts(brief)
    names = ("、" if locale == "zh" else ", ").join(sources).translate(_MARKDOWN_ESCAPES)
    boards = tr("briefs.boards", locale, count=f"**{len(sources)}**", names=names)
    attention = tr("briefs.attention", locale, count=anomalies)
    stable_label = tr("briefs.stableCount", locale, count=stable)
    return f"📌 {boards}｜ **{attention}** · **{stable_label}**"


def _metric_content(metric: BriefMetric, kind: SectionKind) -> str:
    title = safe_brief_markdown(metric.title)
    lines = [safe_brief_markdown(line) for line in metric.lines]
    bullet = f"• **{title}**" if title else "•"
    if not lines:
        return f"• <font color='red'>**{title}**</font>" if kind == "anomaly" else bullet
    if kind == "stable":
        core = _QUANTITY.sub(r"**\g<0>**", lines[0], count=1)
        sep = "：" if title else " "
        return f"{bullet}{sep}{core}"
    core = lines[0]
    detail = lines[1] if len(lines) > 1 else ""
    if not detail:
        # A legacy single line can place the comparison after the core value.
        parts = re.split(r"[，,](?=\s*(?:环比|同比|较|对比))", core, maxsplit=1)
        if len(parts) == 2:
            core, detail = parts[0], _clip(parts[1], 40)
    first_line = f"{bullet}　<font color='red'>**{core}**</font>"
    return f"{first_line}\n{detail}" if detail else first_line


def build_brief_card(
    brief: BriefPresentation,
    *,
    biz_date: str,
    has_anomaly: bool,
    locale: Locale = "zh",
    proactive_findings: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a Feishu card bounded by the UTF-8 size of its serialized payload."""
    has_anomaly = bool(_counts(brief)[0])
    title, subtitle, followup = _labels(brief, biz_date, has_anomaly, locale)
    footer: list[dict[str, Any]] = [{"tag": "hr"}] if brief.sections else []
    # Card 1.0 lays out elements within a note side by side.
    footer.extend(_note(_clip(plain_brief_line(note), 45)) for note in brief.notes[:8])
    footer.append(_note(followup))
    more = _note(tr("briefs.truncated", locale))
    elements = [*footer, more]
    card = {
        "config": {"wide_screen_mode": True, "enable_forward": False},
        "header": {
            "template": "orange" if has_anomaly else "turquoise",
            "title": _plain_text(title),
            "subtitle": _plain_text(subtitle),
        },
        "elements": elements,
    }

    def fits(candidate: dict[str, Any] | None = None) -> bool:
        target = card if candidate is None else candidate
        return len(json.dumps(target, ensure_ascii=False).encode("utf-8")) <= CARD_MAX_BYTES

    def insert(block: list[dict[str, Any]]) -> bool:
        offset = len(elements) - len(footer) - 1
        candidate_elements = [*elements[:offset], *block, *elements[offset:]]
        if not fits({**card, "elements": candidate_elements}):
            return False
        elements[offset:offset] = block
        return True

    overview = _overview(brief, locale)
    if overview and not insert([_rich_text(overview)]):
        return card
    for index, section in enumerate(brief.sections):
        label = tr(f"briefs.sections.{section.kind}", locale)
        prefix = ([{"tag": "hr"}] if index else []) + [
            _rich_text(f"{_STATUS_ICONS[section.kind]} **{label}**")
        ]
        for source, metrics in groupby(section.metrics, key=lambda metric: metric.source):
            heading = f"**▸ {source.translate(_MARKDOWN_ESCAPES)}**\n" if source else ""
            first, *remaining = metrics
            block = _rich_text(heading + _metric_content(first, section.kind))
            if not insert([*prefix, block]):
                return card
            prefix = []
            for metric in remaining:
                previous = block["text"]["content"]
                block["text"]["content"] = previous + "\n" + _metric_content(metric, section.kind)
                if not fits():
                    block["text"]["content"] = previous
                    return card
    elements.pop()
    if proactive_findings is not None:
        try:
            if proactive_findings:
                from octop.infra.briefs.proactive_card import (
                    PROACTIVE_CARD_MAX_BYTES,
                    build_brief_proactive_elements,
                )

                proactive_block = build_brief_proactive_elements(proactive_findings, locale=locale)
                if proactive_block:
                    prefix = [{"tag": "hr"}] if (overview or brief.sections) else []
                    offset = len(elements) - len(footer)
                    candidate = {
                        **card,
                        "elements": [
                            *elements[:offset],
                            *prefix,
                            *proactive_block,
                            *elements[offset:],
                        ],
                    }
                    encoded = json.dumps(candidate, ensure_ascii=False).encode("utf-8")
                    if len(encoded) <= PROACTIVE_CARD_MAX_BYTES:
                        card = candidate
        except Exception:
            logger.warning(
                "Failed to render proactive findings in daily brief; degrading to base brief",
                exc_info=True,
            )
    return card


def render_brief_fallback(
    brief: BriefPresentation,
    *,
    biz_date: str,
    has_anomaly: bool,
    locale: Locale = "zh",
    proactive_findings: Sequence[Mapping[str, Any]] | None = None,
) -> str:
    card = build_brief_card(
        brief,
        biz_date=biz_date,
        has_anomaly=has_anomaly,
        locale=locale,
        proactive_findings=proactive_findings,
    )
    header = card["header"]
    blocks = [f"{header['title']['content']}\n{header['subtitle']['content']}"]
    for element in card["elements"]:
        if element["tag"] == "div":
            blocks.append(
                "\n".join(
                    plain_brief_line(line) for line in element["text"]["content"].splitlines()
                )
            )
        elif element["tag"] == "note":
            blocks.append(
                "\n".join(plain_brief_line(part["content"]) for part in element["elements"])
            )
    return "\n\n".join(filter(None, blocks))
