"""Synthetic board result contracts. No network, model, or production records."""

import json

import pytest

from octop.infra.connectors.board_projection import describe_result, project_result


def test_nested_trend_retains_period_and_segment_but_not_raw_values_in_schema():
    points = [
        {
            "dateStart": day,
            "dateEnd": day,
            "label": day,
            "group": {
                "metrics": [
                    {"metric": "qualityReturnRate", "endType": "b", "value": rate, "unit": "%"},
                    {"metric": "qualityReturnRate", "endType": "c", "value": None, "unit": "%"},
                ]
            },
        }
        for day, rate in [("2026-12-10", 4.12), ("2026-12-11", 0)]
    ]
    data = {"data": {"points": points}, "meta": {"notes": "server notes"}}
    path = "data.points.group.metrics"
    schema = describe_result(data)
    assert "2026-12" not in schema and "4.12" not in schema and "meta" not in schema
    table = next(item for item in json.loads(schema) if item["path"] == path)
    assert table["fields"]["dateStart"] == "string"
    assert table["fields"]["value"] == "number"
    assert "kpis" not in table
    names, rows, truncated = project_result(
        data, path, {"dateStart": "日期", "endType": "端别", "value": "质退率", "unit": "单位"}
    )
    assert names == ["日期", "端别", "质退率", "单位"]
    assert rows == [
        ["2026-12-10", "b", 4.12, "%"],
        ["2026-12-10", "c", None, "%"],
        ["2026-12-11", "b", 0, "%"],
        ["2026-12-11", "c", None, "%"],
    ]
    assert not truncated


def test_named_kpis_keep_units_and_source_values_when_reordered():
    cards = [
        {"label": "维修完成量", "value": 343, "unit": "件"},
        {"label": "维修成功率", "value": 91.35, "unit": "%"},
    ]
    schema = describe_result({"data": {"cards": cards}})
    assert "343" not in schema and "91.35" not in schema
    assert json.loads(schema)[0]["kpis"] == {"维修完成量": "件", "维修成功率": "%"}
    cards.reverse()
    assert project_result(
        {"data": {"cards": cards}}, "data.cards", {"维修完成量": "完成量", "维修成功率": "成功率"}
    ) == (["完成量 (件)", "成功率 (%)"], [[343, 91.35]], False)
    cards.append(cards[0])
    with pytest.raises(ValueError):
        project_result(cards, "", {"维修成功率": "rate"})


def test_structured_overview_and_nested_breakdown_are_separate_tables():
    data = {"设备总数": 15, "设备状态分布": {"normal": 12, "abnormal": 3}, "今日点检记录数": 0}
    assert project_result(data, "", {}) == (["设备总数", "今日点检记录数"], [[15, 0]], False)
    assert project_result(data, "设备状态分布", {"normal": "正常", "abnormal": "异常"}) == (
        ["正常", "异常"],
        [[12, 3]],
        False,
    )
    with pytest.raises(ValueError):
        project_result(data, "", {"设备状态分布": "distribution"})


def test_sensitive_subtrees_and_scalar_values_are_excluded():
    data = {
        "normal": 0,
        "access_token": "token data",
        "token": "token data",
        "apiKey": "private",
        "email": "private",
        "userName": "private",
        "users": {"private": 3},
        "设备编号": "private",
        "person": "test@example.invalid",
        "comment": "13811112222",
        "credentials": {"value": "private"},
        "nested": '{"password":"secret"}',
    }
    schema = describe_result(data)
    result = project_result(data, "", {})
    for text in [
        "private",
        "token",
        "apiKey",
        "email",
        "userName",
        "设备编号",
        "example",
        "1381",
        "secret",
    ]:
        assert text not in schema and text not in str(result)
    with pytest.raises(ValueError):
        project_result(data, "credentials", {"value": "leak"})
    with pytest.raises(ValueError):
        project_result(data, "", {"token": "leak"})


@pytest.mark.parametrize(
    ("limit", "size", "clipped"),
    [(None, 137, False), (100, 100, True), (8, 8, True), (137, 137, False), (15_000, 137, False)],
)
def test_top_n_is_the_only_row_limit(limit, size, clipped):
    rows = [{"negativeProfitCount": n} for n in range(137)]
    headers, output, truncated = project_result(
        {"data": rows}, "data", {"negativeProfitCount": "count"}, limit
    )
    assert headers == ["count"]
    assert output == [[n] for n in range(size)]
    assert truncated is clipped


@pytest.mark.parametrize("limit", [0, -1, 1.5, True])
def test_invalid_limits_do_not_silently_change_query(limit):
    with pytest.raises(ValueError):
        project_result([{"count": 1}], "", {"count": "orders"}, limit)


def test_all_nested_rows_and_columns_survive_without_an_explicit_limit():
    points = [
        {
            "date": f"period-{n}",
            "group": {
                "metrics": [
                    {**{f"field{i}": n * i for i in range(12)}, "value": -1.25 * n, "unit": "元"}
                ]
            },
        }
        for n in range(153)
    ]
    path = "points.group.metrics"
    data = {"points": points}
    fields = {f"field{i}": f"指标{i}" for i in range(12)}
    fields.update({"date": "日期", "value": "金额", "unit": "单位"})
    headers, output, clipped = project_result(data, path, fields)
    assert not clipped and headers == list(fields.values())
    assert len(output) == 153
    assert output[-1] == [152 * i for i in range(12)] + ["period-152", -190, "元"]
    headers, output, clipped = project_result(data, path, {})
    assert not clipped and len(headers) == 15 and len(output) == 153
    assert output[-1][headers.index("field10")] == 1520


def test_large_kpi_table_preserves_late_values_units_and_duplicate_detection():
    cards = [{"label": f"指标总数{i}", "value": i + 0.125, "unit": "件"} for i in range(1234)]
    schema = describe_result(cards)
    assert len(schema) <= 4000
    assert json.loads(schema)[0]["fields"]["value"] == "number"
    assert project_result(cards, "", {"指标总数1233": "总数"}) == (
        ["总数 (件)"],
        [[1233.125]],
        False,
    )
    cards.append(cards[0])
    with pytest.raises(ValueError):
        project_result(cards, "", {"指标总数0": "重复"}, 1)
    assert "指标总数0" not in json.loads(describe_result(cards))[0]["kpis"]


def test_schema_is_bounded_and_inference_cannot_expose_undeclared_fields():
    rows = [{f"field{i}": i for i in range(50)} | {"negativeProfitCount": n} for n in range(123)]
    schema = describe_result({"data": rows})
    assert "negativeProfitCount" in schema
    wide = {"设备点检记录" * 6 + str(i): i for i in range(250)}
    description = describe_result(wide)
    assert len(description) <= 4000 and json.loads(description)
    with pytest.raises(ValueError, match="Specify columns"):
        project_result(wide, "", {})


def test_sparse_matrices_reject_excessive_padding_instead_of_truncating():
    data = [{f"field{i}": i} for i in range(600)]
    with pytest.raises(ValueError, match="Sparse"):
        project_result(data, "", {f"field{i}": str(i) for i in range(600)})
    fields, rows, clipped = project_result(data, "", {"field599": "tail"})
    assert not clipped and len(rows) == 600 and rows[-1] == [599] and fields == ["tail"]


def test_empty_rows_and_unmatched_fields_never_fabricate_a_value():
    for result in ([], {}, {"data": []}, [{"count": 7}]):
        with pytest.raises(ValueError):
            project_result(result, "data", {"value": "value"})
