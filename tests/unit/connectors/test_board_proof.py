import pytest

from octop.infra.connectors.board_proof import resolve_board_proof


def snapshot():
    return {
        "columns": ["返修", "总量", "平均价"],
        "rows": [[1, 2, 7], [2, 6, 5]],
        "source": "Q",
        "scope": "week",
        "warnings": [],
        "fetchedAt": "2026-12-20",
    }


def test_snapshot_math():
    text, details = resolve_board_proof(
        "{{cell:1:1:1}} / {{count:1}} / {{sum:1:1}} / {{percent:1:1:2}}", [snapshot()], "zh"
    )
    assert text == "1 / 2 / 3 / 37.5%" and len(details) == 4
    assert "3 ÷ Σ(总量) 8" in details[-1] and "week" in details[-1]


@pytest.mark.parametrize(
    "override",
    [
        {"warnings": ["partial"]},
        {"rows": [[1, 0]]},
        {"rows": [[None, 1]]},
        {"rows": [[1, "2%"]]},
        {"rows": [[True, 1]]},
    ],
)
def test_incomplete_ratio(override):
    text, details = resolve_board_proof("{{percent:1:1:2}}", [snapshot() | override], "en")
    assert text == "[insufficient evidence]" and "unverified" in details[0]


def test_unsupported_claims_and_average():
    text, details = resolve_board_proof("999 {{sum:1:3}} {{cell:2:1:1}}", [snapshot()], "zh")
    assert text.count("依据不足") == 2 and "待核对" in details[0]
