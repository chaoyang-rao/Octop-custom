"""Resolve bounded arithmetic references against the exact sanitized board snapshot."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

from octop.i18n import tr

# The model chooses operands, never the reported result. Indices are one-based.
GUIDE = """
For every numeric observation use a reference in place of the number, using
1-based table, row and column indices in data (after filtering). Examples:
{{cell:1:3:2}} for table 1 row 3 column 2, {{sum:1:2}} for column 2,
{{count:1}} for row count, {{percent:1:2:3}} for 100 * sum(col 2)/sum(col 3).
Never append a percent sign to a reference. Use only additive, disjoint quantities
for sums; do not sum totals with detail rows. No cross-table arithmetic. No totals
or ratios on sampled/incomplete input. References will be rendered by the app.
Never write a computed number directly. State missing evidence explicitly.
"""
_TOKEN = re.compile(r"\{\{(cell|count|sum|percent):([1-9]\d{0,6}(?::[1-9]\d{0,6}){0,2})\}\}")
_NON_ADDITIVE = re.compile(
    r"率|均|比例|单价|百分|%|占比|ratio|rate|average|avg|percent|(?:^|_)id$", re.I
)
_NUMBER = re.compile(r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")


def _decimal(value: object) -> Decimal:
    token = str(value).strip()
    if len(token) > 40 or not _NUMBER.fullmatch(token):
        raise ValueError
    return Decimal(token.replace(",", ""))


def _render(value: Decimal) -> str:
    s = format(value, "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


def resolve_board_proof(
    answer: str, data: list[dict[str, Any]], locale: str
) -> tuple[str, list[str]]:
    notes: list[str] = []
    totals: dict[tuple[int, int], Decimal] = {}
    unverified = False

    def resolve(match: re.Match[str]) -> str:
        nonlocal unverified
        op = match[1]
        idx, *args = [int(v) - 1 for v in match[2].split(":")]
        try:
            if len(notes) >= 24 or len(args) != {"cell": 2, "count": 0, "sum": 1, "percent": 2}[op]:
                raise ValueError
            table = data[idx]
            rows = table["rows"]
            columns = table["columns"]
            if op != "cell" and table["warnings"]:
                raise ValueError

            def total(col: int) -> Decimal:
                if _NON_ADDITIVE.search(columns[col]):
                    raise ValueError
                key = (idx, col)
                if key not in totals:
                    totals[key] = sum((_decimal(row[col]) for row in rows), Decimal(0))
                return totals[key]

            with localcontext() as ctx:
                ctx.prec = 64
                if op == "cell":
                    i, j = args
                    v = rows[i][j]
                    s = str(v).strip()
                    result = _render(_decimal(s.removesuffix("%"))) + (
                        "%" if s.endswith("%") else ""
                    )
                    formula = f"{columns[j]} [#{i + 1}]"
                elif op == "count":
                    result = str(len(rows))
                    formula = "COUNT(*)"
                elif op == "sum":
                    result = _render(total(args[0]))
                    formula = f"Σ({columns[args[0]]})"
                else:
                    left, right = args
                    if left == right:
                        raise ValueError
                    n, d = total(left), total(right)
                    if not d:
                        raise ValueError
                    result = _render((100 * n / d).quantize(Decimal("0.01"))) + "%"
                    formula = f"Σ({columns[left]}) {_render(n)} ÷ Σ({columns[right]}) {_render(d)}"
            notes.append(
                tr(
                    "boards.calculation",
                    locale,
                    source=table["source"],
                    scope=table["scope"],
                    stamp=table["fetchedAt"],
                    formula=formula,
                    value=result,
                    rows=len(rows),
                )
            )
            return result
        except (ValueError, IndexError, KeyError, InvalidOperation):
            unverified = True
            return tr("boards.noCalculation", locale)

    raw = _TOKEN.sub("", answer)
    rendered = _TOKEN.sub(resolve, answer)
    if unverified or re.search(r"\d|\{\{", raw):
        notes.insert(0, tr("boards.unchecked", locale))
    return rendered, list(dict.fromkeys(notes))
