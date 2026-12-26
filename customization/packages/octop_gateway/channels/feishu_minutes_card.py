"""Native Feishu minutes with three core sections and optional strategy."""

from __future__ import annotations

import html
import json
import re
from collections.abc import Iterable, Mapping
from typing import Any

from .feishu_minutes_sections import MINUTES_FOOTER, has_strategy_content, is_strategy_heading

_SECTIONS = (
    ("一、会议背景", "1. Meeting background"),
    ("二、会议结论", "2. Meeting conclusions"),
    ("三、会议待办", "3. Meeting action items"),
    ("四、会议策略", "4. Meeting strategy"),
)
_ITEM = re.compile(r"^###\s+\d+\s*[|｜]\s*(.+)$", re.M)  # noqa: RUF001
_REFERENCE_VALUE = r"S[0-9]+(?:(?:[ \t]*[-\u2013\u2014~\uff5e,\uff0c、;\uff1b][ \t]*S?|[ \t]+S)[0-9]+)*"
_REFERENCE = rf"\[{_REFERENCE_VALUE}\](?!\()"
_SOURCE_ONLY_LINE = re.compile(
    r"^[ \t]*(?:[-*+] +)?(?:\*\*)?(?:来源|Source)(?:\*\*)?[:\uff1a](?:\*\*)?"
    rf"(?:(?:[ \t,\uff0c、;\uff1b]*{_REFERENCE})+|[ \t]*{_REFERENCE_VALUE})[ \t]*(?:\*\*)?[。.]?[ \t]*(?:\n|$)",
    re.M | re.I,
)
_SOURCE_MARKERS = re.compile(rf"[ \t]*{_REFERENCE}(?:[ \t,\uff0c、;\uff1b]*{_REFERENCE})*", re.I)


_OPEN_ID = re.compile(r"ou_[0-9a-f]{32}\Z")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}\Z")
_FIELD_SEPARATOR = r"[;\uff1b,\uff0c|\uff5c][ \t]*"
_INLINE_REFERENCE = re.compile(
    rf"{_FIELD_SEPARATOR}(?:\*\*)?(?:来源|Source)(?:\*\*)?[:\uff1a](?:\*\*)?"
    rf"(?:(?:[ \t,\uff0c、;\uff1b]*{_REFERENCE})+|[ \t]*{_REFERENCE_VALUE})[ \t]*[。.]?(?=$|{_FIELD_SEPARATOR})",
    re.M | re.I,
)
_OWNER = re.compile(
    rf"((?:^[ \t]*(?:[-*+][ \t]*)?|{_FIELD_SEPARATOR})(?:\*\*)?(?:负责人|责任人|Owner)"
    r"(?:\*\*)?[:\uff1a](?:\*\*)?[ \t]*)([^\n]+?)"
    rf"(?=$|{_FIELD_SEPARATOR}(?:\*\*)?(?:截止(?:日期|时间)?|期限|完成时间|状态|来源|事项|备注|"
    r"负责人|责任人|Owner|Due(?: date)?|Deadline|Status|Source|Action)(?:\*\*)?[:\uff1a])",
    re.M | re.I,
)
_OWNER_NOTE = re.compile(
    r"^(?:(?:资料中|原文|会上)?(?:未明确|未指定|未分配|未提及|无明确|暂无)|"
    r"(?:方案|具体安排|人选)?待(?:与|确认|定|明确|分配|补充)|(?:pending confirmation|tbc|n/a)\b)",
    re.I,
)
_OWNER_ACTION = re.compile(
    r"^(.{2,}?)[ \t]*((?:提供|确认|负责|核对|协调|评估|跟进|对齐|梳理|整理|反馈|提交|更新|核实|"
    r"处理|完成|说明|复核|补充|牵头|配合|安排|验证|测试|推进|组织|交付|汇总|输出|对接|检查|参加).*)$"
)


def _person(person: Mapping[str, Any], app_id: str | None = None) -> dict[str, str] | None:
    identifier = person.get("open_id")
    if (
        isinstance(identifier, str)
        and _OPEN_ID.fullmatch(identifier)
        and (app_id is None or person.get("app_id") == app_id)
    ):
        return {"open_id": identifier}
    email = person.get("email")
    if isinstance(email, str) and _EMAIL.fullmatch(email) and (app_id is None or person.get("same_tenant") is True):
        return {"email": email}
    return None


def resolve_minute_people(
    participants: Iterable[dict[str, Any]], directory: Iterable[dict[str, Any]], *, app_id: str
) -> dict[str, dict[str, str]]:
    """Prefer meeting identities, then verified names; never guess an ambiguous alias."""
    result: dict[str, dict[str, str]] = {}
    reserved: set[str] = set()
    for rows in (participants, directory):
        candidates: dict[str, dict[str, dict[str, str]]] = {}
        for row in rows:
            if not isinstance(row, dict) or row.get("verified") is not True:
                continue
            person = _person(row, app_id)
            if person is None:
                continue
            aliases = row.get("aliases")
            names = [row.get("name"), *(aliases if isinstance(aliases, list) else [])]
            for name in names:
                if not isinstance(name, str) or len(name.strip()) < 2:
                    continue
                key = " ".join(name.split()).casefold()
                candidates.setdefault(key, {})[json.dumps(person, sort_keys=True)] = person
        for name, values in candidates.items():
            if name not in reserved and len(values) == 1:
                result[name] = next(iter(values.values()))
        reserved.update(candidates)
    return result


def _owner_parts(value: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    start = 0
    for index, character in enumerate(value):
        if character in "(\uff08":
            depth += 1
        elif character in ")\uff09":
            depth = max(0, depth - 1)
        elif depth == 0 and character in ",\uff0c、/\uff0f;\uff1b":
            parts.extend((value[start:index], character))
            start = index + 1
    parts.append(value[start:])
    return parts


def _owner_key(value: str) -> str:
    name = value.strip().removeprefix("**").removesuffix("**").removeprefix("@")
    return " ".join(name.split()).casefold()


def _owners(value: str, people: Mapping[str, Mapping[str, str]], *, chinese: bool) -> str:
    output = []
    for index, part in enumerate(_owner_parts(value)):
        if index % 2:
            output.append(html.escape(part, quote=False))
            continue
        phrase = part.strip()
        core = phrase.rstrip("。.!?\uff01\uff1f\uff0e").rstrip()
        ending = phrase[len(core) :]
        # Parentheses can belong to a verified display name. Prefer an exact
        # match before treating them as an assignment note.
        key = _owner_key(core)
        if _OWNER_NOTE.match(key):
            output.append(html.escape(part, quote=False))
            continue
        candidate = people.get(key)
        name = core
        note = ""
        if candidate is None:
            match = re.fullmatch(r"[ \t]*@?(.+?)([ \t]*[\uff08(].*[\uff09)])?[ \t]*", core)
            if match:
                name = match[1].strip().removeprefix("**").removesuffix("**")
                note = match[2] or ""
            key = _owner_key(name)
            candidate = people.get(key)
        detail = ""
        if candidate is None and chinese:
            action = _OWNER_ACTION.fullmatch(name)
            if action:
                candidate = people.get(_owner_key(action[1]))
                detail = " " + action[2]
        person = _person(candidate) if isinstance(candidate, Mapping) else None
        if person:
            token = (
                f"<at id={person['open_id']}></at>" if "open_id" in person else f"<at email='{person['email']}'></at>"
            )
            output.append(token + html.escape(detail + note + ending, quote=False))
        else:
            plain = html.escape(part, quote=False)
            if name and "身份待确认" not in phrase:
                plain += "（身份待确认）" if chinese else " (identity pending confirmation)"  # noqa: RUF001
            output.append(plain)
    return "".join(output)


def _markdown(
    text: str,
    *,
    size: str = "normal",
    people: Mapping[str, Mapping[str, str]] | None = None,
    chinese: bool = False,
    color: str | None = None,
) -> dict[str, Any]:
    safe = html.escape(text.strip(), quote=False)
    safe = re.sub(r"\[([^\]]+)\]\((?!https?://)([^)]+)\)", r"\1 (\2)", safe)
    safe = re.sub(r"(?m)^#{1,6}\s+(.+)$", r"**\1**", safe)
    if people is not None:
        safe = _OWNER.sub(lambda m: m[1] + _owners(html.unescape(m[2]), people, chinese=chinese), safe)
    if color is not None:
        safe = f"<font color='{color}'>{safe}</font>"
    return {"tag": "markdown", "content": safe, "text_size": size}


def _bullets(text: str) -> str:
    """Use paragraph boundaries as points without splitting sentences."""
    result = []
    for paragraph in re.split(r"\n\s*\n", text.strip()):
        if not paragraph.strip():
            continue
        if re.match(r"(?:[-*+]\s|\d+[.)]\s)", paragraph):
            result.append(re.sub(r"(?m)^(\s*)(?:\d+[.)]|[*+])\s+", r"\1- ", paragraph))
        else:
            result.append("- " + paragraph.replace("\n", "\n  "))
    return "\n".join(result)


def _box(elements: list[dict[str, Any]], color: str) -> dict[str, Any]:
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "background_style": color,
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "padding": "12px",
                "vertical_spacing": "8px",
                "elements": elements,
            }
        ],
    }


def strip_meeting_source_markers(text: str) -> str:
    """Remove internal numbered transcript references from user-facing minutes."""
    return _SOURCE_MARKERS.sub("", _INLINE_REFERENCE.sub("", _SOURCE_ONLY_LINE.sub("", text)))


def build_meeting_minutes_card(
    text: str, *, people: Mapping[str, Mapping[str, str]] | None = None
) -> dict[str, Any] | None:
    """Recognize minutes and mention only identities supplied by the verified resolver.

    Missing structure or platform size limits leave the original post intact.
    HTML in source material is displayed as text, including Feishu @all markup.
    """
    if text.lstrip().startswith(("```", "~~~")):
        return None
    headings = list(re.finditer(r"^##[ \t]+(.+)$", text, re.M))
    if len(headings) < 3:
        return None
    chinese = headings[0][1].startswith(_SECTIONS[0][0])
    sections = headings[:3]
    if not all(h[1].startswith(labels[0 if chinese else 1]) for h, labels in zip(sections, _SECTIONS[:3], strict=True)):
        return None
    preamble = text[: headings[0].start()].strip()
    title = re.search(r"^#\s+(.+)$", preamble, re.M)
    if title is None or len(title[1]) > 200:
        return None
    subtitle = preamble[: title.start()] + preamble[title.end() :]
    status = re.search(r"(?mi)^(?:状态|Status)[:\uff1a]\s*(.+)$", subtitle)
    if status:
        subtitle = subtitle[: status.start()] + subtitle[status.end() :]
    if len(subtitle) > 1000:
        return None
    footer: list[dict[str, Any]] = []

    def link(match: re.Match[str]) -> str:
        if len(footer) >= 2:
            return match[0]
        footer.append(
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "elements": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": match[1]},
                        "type": "default",
                        "behaviors": [{"type": "open_url", "default_url": match[2]}],
                    }
                ],
            }
        )
        return ""

    elements: list[dict[str, Any]] = []
    mentions = {" ".join(name.split()).casefold(): value for name, value in (people or {}).items()}
    bodies: list[str] = []
    notes: list[str] = []
    strategies: list[str] = []
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        body = strip_meeting_source_markers(text[heading.end() : end].strip())
        if index >= 2:
            body = MINUTES_FOOTER.sub(link, body).strip()
        if index < 3:
            bodies.append(body)
        elif is_strategy_heading(heading[1]):
            if has_strategy_content(body) and body not in strategies:
                strategies.append(body)
        else:
            notes.append(f"{heading[0]}\n{body}".strip())
    if strategies:
        bodies.append("\n\n".join(strategies))
    for index, body in enumerate(bodies):
        items = list(_ITEM.finditer(body)) if index else []
        label = _SECTIONS[index][0 if chinese else 1]
        if items:
            count = len(items)
            if count > 40:
                return None
            label += f" {count}项" if chinese else f" ({count} item{'s' if count != 1 else ''})"
        content = [_markdown(f"**{label}**", size="heading-2")]
        if items:
            if body[: items[0].start()].strip():
                content.append(_markdown(body[: items[0].start()]))
            for position, item in enumerate(items):
                stop = items[position + 1].start() if position + 1 < len(items) else len(body)
                detail = [_markdown(f"**{position + 1} | {item[1]}**", size="heading-3")]
                point = body[item.end() : stop]
                detail.append(
                    _markdown(
                        _bullets(point) if index in (1, 3) else point,
                        people=mentions if index == 2 else None,
                        chinese=chinese,
                    )
                )
                content.extend([_box(detail, "minutes-task")] if index == 2 else detail)
        else:
            content.append(_markdown(_bullets(body) if index == 3 else body))
        if index == 2 and notes:
            content.append(_markdown("\n\n".join(notes)))
        elements.append(
            _box(content, ("minutes-background", "minutes-conclusions", "default", "minutes-strategy")[index])
        )
    if footer:
        elements.append({"tag": "column_set", "flex_mode": "none", "columns": footer})
    banner = [_markdown(f"**{title[1]}**", size="heading-0", color="white")]
    if status:
        badge = html.escape(status[1], quote=False)
        banner.append(
            {"tag": "markdown", "content": f"<text_tag color='yellow'>{badge}</text_tag>", "text_size": "notation"}
        )
    if subtitle.strip():
        banner.append(
            _markdown(" · ".join(line.strip() for line in subtitle.splitlines() if line.strip()), color="white")
        )
    elements.insert(0, _box(banner, "minutes-title"))
    card: dict[str, Any] = {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "default",
            "summary": {"content": title[1]},
            "style": {
                "color": {
                    "minutes-title": {"light_mode": "rgba(36,77,150,1)", "dark_mode": "rgba(20,39,72,1)"},
                    "minutes-background": {"light_mode": "rgba(240,244,255,1)", "dark_mode": "rgba(30,41,65,1)"},
                    "minutes-conclusions": {"light_mode": "rgba(255,249,227,1)", "dark_mode": "rgba(58,50,29,1)"},
                    "minutes-task": {"light_mode": "rgba(247,248,250,1)", "dark_mode": "rgba(40,43,50,1)"},
                }
            },
        },
        "body": {"direction": "vertical", "padding": "12px", "vertical_spacing": "12px", "elements": elements},
    }

    if strategies:
        card["config"]["style"]["color"]["minutes-strategy"] = {
            "light_mode": "rgba(235,248,242,1)",
            "dark_mode": "rgba(28,54,47,1)",
        }

    def element_count(value: Any) -> int:
        if isinstance(value, dict):
            return int("tag" in value) + sum(element_count(item) for item in value.values())
        if isinstance(value, list):
            return sum(element_count(item) for item in value)
        return 0

    return card if element_count(card) <= 200 and len(json.dumps(card, ensure_ascii=False).encode()) <= 28000 else None
