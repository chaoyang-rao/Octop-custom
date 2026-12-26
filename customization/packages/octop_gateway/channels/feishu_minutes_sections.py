"""Shared recognition of the optional strategy section in Feishu meeting minutes."""

from __future__ import annotations

import re

MINUTES_FOOTER = re.compile(
    r"^\[(会议日程|妙记回放|Meeting schedule|Minutes replay)\]\((https?://[^\s)]+)\)[ \t]*$", re.M
)
_STRATEGY = re.compile(
    r"(?:(?:四|4)[、.\uff0e][ \t]*)?(?:(?:会议)?策略(?:板块|建议|方案)?|(?:Meeting )?Strateg(?:y|ies))"
    r"(?:[ \t]*[\uff08(]?\s*(?:\d+|N)\s*(?:项|items?)[\uff09)]?)?[:\uff1a]?",
    re.I,
)
_EMPTY = re.compile(
    r"(?:(?:本次会议|会议|本次)?(?:暂无|尚无|无|未提及|没有|未形成|未讨论|未明确|不涉及|未涉及)"
    r"(?:明确|具体|相关|新|可执行|单独)?的?(?:会议)?(?:策略(?:内容|建议|方案)?|内容)?"
    r"|待确认|待定|不适用|none|n/a|no (?:explicit |confirmed )?strateg(?:y|ies)(?: discussed)?|pending confirmation"
    r"|会议日程|妙记回放|Meeting schedule|Minutes replay|[\uff08(]?0\s*(?:项|items?)[\uff09)]?)"
    r"(?:\s*[\uff08(]0\s*(?:项|items?)[\uff09)])?[。.]?",
    re.I,
)


def is_strategy_heading(label: str) -> bool:
    """Match a section heading, never a passing mention in the minutes."""
    return bool(_STRATEGY.fullmatch(label.strip().strip("*").strip()))


def has_strategy_content(body: str) -> bool:
    """Ignore empty placeholders, citations, replay links and list formatting."""
    for line in MINUTES_FOOTER.sub("", body).splitlines():
        value = re.sub(r"^###\s*\d+\s*[|\uff5c]\s*|^\d+[.)、]\s*", "", line.strip())
        value = re.sub(r"\[S\d+[^]\n]*\]", "", value).strip(" \t*-_•")
        if value and value not in {"来源\uff1a", "来源:", "Source:", "0项", "。", "."} and not _EMPTY.fullmatch(value):
            return True
    return False
