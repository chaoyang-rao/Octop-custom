"""Shared presentation for the Feishu daily brief and its dashboard preview."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

from octop.i18n import tr
from octop.infra.utils.locale import Locale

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
_KEY_FIGURE = re.compile(
    r"(?<![0-9.])(?:[+−-]?\d[\d,]*(?:\.\d+)?)\s*(?:[%％]|个百分点|亿元|万元|台|件|单|天|小时)"
)
_SCOPE = re.compile(r"^(?:口径|统计期间|统计范围|期间|Scope|Period|Reporting period)\s*[:：]", re.I)

_HEADING = re.compile(r"^#{1,6}\s+")
_LIST = re.compile(r"^(?:[-*+]\s+|\d+[.)]\s+)")
_METRIC = re.compile(r"^\*\*(.+?)\*\*(?:\s*[：:]\s*(.*))?$")
_LEGACY_SECTION = re.compile(r"^【(异常关注|平稳追踪|异常)】\s*")


def plain_brief_line(text: str) -> str:
    """Remove formatting syntax and retain literal text, numbers and URLs."""
    text = text.strip()
    if re.match(r"^>\s*[+-]?\d", text):
        text = "＞" + text[1:]
    text = _LIST.sub("", _HEADING.sub("", text.removeprefix("> ").strip()))
    text = re.sub(r"!?\[([^\]\n]+)\]\(([^)\n]+)\)", r"\1（\2）", text)
    text = re.sub(r"</?[A-Za-z][\w:-]*(?:\s[^<>]*)?\s*/?>", "", text)
    text = text.replace("**", "").replace("__", "").replace("~~", "").replace("`", "")
    return re.sub(r"(?<!\w)([_*])([^_*\n]+)\1(?!\w)", r"\2", text).strip()


@dataclass
class BriefMetric:
    title: str = ""
    lines: list[str] = field(default_factory=list)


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
    notes: list[str] = []
    kind: SectionKind = "anomaly" if has_anomaly else "stable"
    metric: BriefMetric | None = None
    in_footer = False
    for raw in text.splitlines():
        raw = raw.strip()
        clean = plain_brief_line(raw)
        if not clean or clean == "---" or clean.removeprefix("💬 ").startswith(FOLLOWUP):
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
        heading = _METRIC.fullmatch(_LIST.sub("", raw)) or re.fullmatch(r"^#{3,6}\s+(.+)$", raw)
        if heading:
            metric = BriefMetric(title=plain_brief_line(heading[1]))
            sections[kind].append(metric)
            if heading.lastindex == 2 and heading[2]:
                metric.lines.append(plain_brief_line(heading[2]))
        else:
            if metric is None:
                metric = BriefMetric()
                sections[kind].append(metric)
            metric.lines.append(clean)

    if not notes:
        notes.append(tr("briefs.timeMeta", locale, timezone=timezone_name))
    return BriefPresentation(
        expert_name=expert_name,
        preference=preference,
        sections=[BriefSection(kind, metrics) for kind, metrics in sections.items() if metrics],
        notes=notes,
    )


def _labels(biz_date: str, has_anomaly: bool, locale: Locale) -> tuple[str, str, str]:
    weekday = date.fromisoformat(biz_date).weekday()
    weekdays = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
    if locale == "en":
        weekdays = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    state = tr("briefs.anomaly" if has_anomaly else "briefs.stable", locale)
    icon = "📊" if has_anomaly else "☀️"
    title = f"{icon} {tr('briefs.title', locale)}"
    subtitle = f"{biz_date} {weekdays[weekday]} · {state}"
    followup = f"💬 {tr('briefs.followup', locale)}"
    return title, subtitle, followup


def _plain_text(text: str) -> dict[str, str]:
    return {"tag": "plain_text", "content": text}


def _rich_text(content: str) -> dict[str, Any]:
    return {"tag": "div", "text": {"tag": "lark_md", "content": content}}


def _note(*lines: str) -> dict[str, Any]:
    return {"tag": "note", "elements": [_plain_text(line) for line in lines if line]}


def build_brief_card(
    brief: BriefPresentation, *, biz_date: str, has_anomaly: bool, locale: Locale = "zh"
) -> dict[str, Any]:
    """Build a Feishu card bounded by the UTF-8 size of its serialized payload."""
    title, subtitle, followup = _labels(biz_date, has_anomaly, locale)
    truncated = False

    def clip(text: str, limit: int) -> str:
        nonlocal truncated
        if len(text) <= limit:
            return text
        truncated = True
        return text[:limit].rstrip() + "…"

    expert_name = clip(" ".join(brief.expert_name.split()), 120)
    notes = [clip(" ".join(line.split()), 350) for line in brief.notes[:6]]
    truncated |= len(brief.notes) > 6
    if brief.sections:
        footer: list[dict[str, Any]] = [{"tag": "hr"}]
    else:
        footer = []
    if any(notes):
        footer.append(_note(*notes))
    footer.append(_note(followup))
    more = _note(tr("briefs.truncated", locale))

    elements = list(footer) + [more]
    card = {
        "config": {"wide_screen_mode": True, "enable_forward": False},
        "header": {
            "template": "orange" if has_anomaly else "blue",
            "title": _plain_text(f"{title} · {expert_name}"),
            "subtitle": _plain_text(subtitle),
        },
        "elements": elements,
    }

    def insert(block: list[dict[str, Any]]) -> bool:
        nonlocal truncated
        # Reserve the watermark and truncation notice even when the body is full.
        offset = len(elements) - len(footer) - 1
        elements[offset:offset] = block
        if len(json.dumps(card, ensure_ascii=False).encode("utf-8")) <= CARD_MAX_BYTES:
            return True
        del elements[offset : offset + len(block)]
        truncated = True
        return False

    if brief.preference:
        insert([_note(clip(" ".join(brief.preference.split()), 250))])
    for index, section in enumerate(brief.sections):
        label = tr(f"briefs.sections.{section.kind}", locale)
        heading = _rich_text(f"{_STATUS_ICONS[section.kind]} **{label}**")
        prefix = ([{"tag": "hr"}] if index else []) + [heading]
        for metric in section.metrics:
            lines: list[str] = []
            scope: list[str] = []
            for line in metric.lines:
                if _SCOPE.match(line):
                    if len(scope) == 2:
                        truncated = True
                        continue
                    scope.append(clip(" ".join(line.split()), 350))
                elif len(lines) < 4:
                    safe = clip(line, 900).translate(_MARKDOWN_ESCAPES)
                    lines.append(_KEY_FIGURE.sub(r"**\g<0>**", safe, count=2))
                else:
                    truncated = True
            if metric.title:
                safe_title = clip(" ".join(metric.title.split()), 160).translate(_MARKDOWN_ESCAPES)
                lines.insert(0, f"**{safe_title}**")
            group = prefix + ([_rich_text("\n".join(lines))] if lines else [])
            group.extend(_note(line) for line in scope if line)
            if not insert(group):
                return card
            prefix = []
    if not truncated:
        elements.pop()
    return card


def render_brief_fallback(
    brief: BriefPresentation, *, biz_date: str, has_anomaly: bool, locale: Locale = "zh"
) -> str:
    title, subtitle, followup = _labels(biz_date, has_anomaly, locale)
    blocks = [f"{title} · {brief.expert_name}\n{subtitle}"]
    if brief.preference:
        blocks.append(brief.preference)
    for section in brief.sections:
        lines = [f"【{tr(f'briefs.sections.{section.kind}', locale)}】"]
        for metric in section.metrics:
            if metric.title:
                lines.append(f"• {metric.title}")
            lines.extend(metric.lines)
        blocks.append("\n".join(lines))
    blocks.extend(["\n".join(brief.notes), followup])
    return "\n\n".join(blocks)
