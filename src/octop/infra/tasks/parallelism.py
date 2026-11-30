"""Conservative admission hints for independent, read-only team overviews.

This does not grant tool permissions. Ownership, dependencies, approvals and
per-expert serialization are still enforced by the normal dispatcher.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from octop.infra.db.repos.agents import AgentRow
    from octop.infra.db.repos.tasks import TaskRow

DEFAULT_TASK_LIMIT = 2
OVERVIEW_TASK_LIMIT = 4
_MARKER = re.compile(r"^(?:【业务概览】|\[business overview\])", re.IGNORECASE)
_READ_ONLY = re.compile(
    r"^(?:【业务概览】|\[business overview\])?\s*(?:只读(?:查询)?(?=[，,。；;：:\s]|$)|read[- ]only\b)",
    re.IGNORECASE,
)
_WRITING_GOAL = re.compile(
    r"修改|更改|删除|新增|创建|写入|编辑|保存|导出|部署|重启|执行命令|运行脚本"
    r"|(?:发布|提交|更新)(?:代码|配置|规则|数据|状态|版本|工单|文件|报告|报表|记录|权限)"
    r"|(?:生成|编写).{0,16}(?:文件|报告|报表|excel|pdf|ppt)"
    r"|\b(?:write|edit|delete|modify|create|export|deploy|publish|send|execute)\b",
    re.IGNORECASE,
)
_NEGATED_WRITING = re.compile(
    r"(?:不|不要|不得|禁止|无需|不需要|do not|don't|never)\s*$", re.IGNORECASE
)


def parallel_readonly_overview(
    row: TaskRow, dispatch: dict[str, Any] | None, origin: AgentRow | None
) -> bool:
    if (
        dispatch is None
        or dispatch.get("coding_spec") is not None
        or dispatch.get("parent_task_id")
        or row.run_id is not None
        or origin is None
        or origin.kind != "team"
        or origin.user_id != row.user_id
    ):
        return False
    try:
        prompt = json.loads(row.prompt)
        options = json.loads(row.options_json)
        if json.loads(row.dependency_ids) != [] or not isinstance(prompt, dict):
            return False
        if not isinstance(options, dict) or options.get("attachments"):
            return False
        goal = prompt.get("goal")
        constraints = prompt.get("constraints")
        if not isinstance(goal, str) or not isinstance(constraints, list):
            return False
        if not all(isinstance(value, str) for value in constraints):
            return False
        writing = any(
            _NEGATED_WRITING.search(goal[: match.start()]) is None
            for match in _WRITING_GOAL.finditer(goal)
        )
        return bool(
            not writing
            and any(_MARKER.match(value.strip()) for value in [goal, *constraints])
            and any(_READ_ONLY.match(value.strip()) for value in constraints)
        )
    except (ValueError, TypeError):
        return False
