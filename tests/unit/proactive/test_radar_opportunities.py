from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import cast
from zoneinfo import ZoneInfo

import pytest

from octop.infra.proactive.contracts import ProactiveFinding
from octop.infra.proactive.radar_opportunities import (
    BenchmarkComparison,
    BenchmarkSide,
    DailyMetricPoint,
    DailyMetricSeries,
    IncidentMetric,
    InspectionPlan,
    LinkedMetricChain,
    MetricHop,
    RadarOpportunityInputs,
    SourceEvidence,
    TokenUsageLine,
    TokenUsagePeriod,
    TrainingCoverage,
    WeeklyLoss,
    WeeklyReviewRecord,
    evaluate_o1,
    evaluate_o2,
    evaluate_o3,
    evaluate_o4,
    evaluate_o5,
    evaluate_r2,
    evaluate_r3,
    evaluate_r5,
    evaluate_radar_and_opportunities,
)

USER = 42
HUB = "hub"
FRIDAY = datetime(2026, 12, 25, 19, tzinfo=ZoneInfo("Asia/Shanghai"))
WEEK = date(2026, 12, 21)


def source(source_id, name, watermark="2026-12-25T17:00:00+08:00", completeness="verified", **meta):
    return SourceEvidence(
        source_id, name, {"watermark": watermark, "completeness": completeness, **meta}
    )


@pytest.fixture
def snapshot():
    quality = source("quality", "质检台账")
    series = DailyMetricSeries(
        "returns",
        "质退率",
        "%",
        "above",
        [
            DailyMetricPoint(
                WEEK + timedelta(days=offset),
                value,
                source(
                    "quality",
                    "质检台账",
                    f"{WEEK + timedelta(days=offset)}T15:00:00+08:00",
                    completeness,
                ),
            )
            for offset, value, completeness in (
                (0, 1, "verified"),
                (1, 0, "partial"),
                (2, 2, "verified"),
                (3, 4, "verified"),
            )
        ],
    )
    chain = LinkedMetricChain(
        "supply-to-repair",
        "same-cohort",
        "本周",
        "上周",
        (
            MetricHop(
                "backlog",
                "供应商积压",
                16,
                11,
                "台",
                "above",
                source("spms", "SPMS 供应商", "2026-12-25T11:30:00+08:00"),
            ),
            MetricHop(
                "pass",
                "打磨通过率",
                85,
                91,
                "%",
                "below",
                source("production", "生产看板", "2026-12-25T15:00:00+08:00"),
            ),
            MetricHop(
                "parts",
                "配件周转",
                6,
                4,
                "天",
                "above",
                source("parts", "配件台账", "2026-12-25T16:00:00+08:00"),
            ),
        ),
    )
    inspection = InspectionPlan(
        "D01", "清洗设备", "normal", date(2026, 12, 21), False, source("dianjian", "点检台账")
    )
    benchmark = BenchmarkComparison(
        "phone",
        "手机",
        "delivery",
        "交付时间",
        "小时",
        "12 月第 4 周",
        "below",
        2,
        30,
        BenchmarkSide("a", "A 仓", 9, 51, source("warehouse-a", "A 仓台账")),
        BenchmarkSide("b", "B 仓", 15, 30, source("warehouse-b", "B 仓台账")),
        assumed_gap_closure=0.5,
    )
    ledger = source("profit", "财务实绩")
    losses = (
        WeeklyLoss("sku-low", "低额 SKU", WEEK, ledger, -90, "CNY"),
        WeeklyLoss("sku-high", "高额 SKU", WEEK - timedelta(weeks=1), ledger, -1300, "CNY"),
        WeeklyLoss("sku-low", "低额 SKU", WEEK - timedelta(weeks=1), ledger, -30, "CNY"),
        WeeklyLoss("sku-high", "高额 SKU", WEEK, ledger, -400, "CNY"),
    )
    tokens = TokenUsagePeriod(
        "本期",
        "上期",
        "Token",
        source("usage", "模型账单"),
        (
            TokenUsageLine("模型甲", "成员甲", 8_000, 3_000, True),
            TokenUsageLine("模型乙", "成员乙", 2_000, 2_000, False),
        ),
    )
    incident = IncidentMetric(
        "warehouse-a", "camera", "后摄故障", "质退率", "本周", 6, 3, "%", quality
    )
    coverage = TrainingCoverage(
        "warehouse-a", "camera", "本周", None, None, (), source("training", "培训目录")
    )
    delivered = FRIDAY - timedelta(days=1)
    closed = WeeklyReviewRecord(
        USER,
        HUB,
        "fp-closed",
        "供应积压复验",
        "P0",
        "done",
        delivered,
        source("spms", "SPMS", "2026-12-24T16:00:00+08:00"),
    )
    pending = replace(
        closed, fingerprint="fp-pending", title="点检复核", priority="P1", status="open"
    )
    return RadarOpportunityInputs(
        daily_metrics=(series,),
        linked_chains=(chain,),
        inspection_plans=(inspection,),
        benchmarks=(benchmark,),
        weekly_losses=losses,
        token_usage=(tokens,),
        incidents=(incident,),
        training_coverage=(coverage,),
        weekly_records=(closed, pending),
        weekly_watermark=source("delivery", "送达台账"),
    )


def test_unified_findings_keep_the_full_contract_and_stable_period_keys(snapshot):
    findings = evaluate_radar_and_opportunities(USER, HUB, snapshot, now=FRIDAY)
    assert [(f["scenario_code"], f["priority"]) for f in findings] == [
        ("R3", "P0"),
        ("R2", "P1"),
        ("R5", "P1"),
        ("O3", "P2"),
        ("O1", "P3"),
        ("O2", "P3"),
        ("O4", "P3"),
        ("O5", "P3"),
    ]
    assert len({f["fingerprint"] for f in findings}) == 8
    assert findings == evaluate_radar_and_opportunities(
        USER, HUB, snapshot, now=int(FRIDAY.timestamp())
    )
    later = evaluate_radar_and_opportunities(USER, HUB, snapshot, now=FRIDAY + timedelta(hours=1))
    for first, second in zip(findings, later, strict=True):
        assert first.keys() == ProactiveFinding.__annotations__.keys()
        assert first["status"] == "active"
        assert first["finding_id"] == second["finding_id"]
        assert first["fingerprint"] == second["fingerprint"]
        assert first["user_id"] == USER and first["hub_agent_id"] == HUB
        assert first["category"] == (
            "risk" if first["scenario_code"].startswith("R") else "opportunity"
        )
        assert first["evidence_meta"]["source_refs"]
        assert first["evidence_meta"]["watermark"]
        assert "水位" in first["draft_markdown"]


def test_r2_skips_incomplete_and_missing_days_and_reports_real_slope(snapshot):
    [finding] = evaluate_r2(USER, HUB, snapshot, now=FRIDAY)
    draft = finding["draft_markdown"]
    assert "3 个完整业务日" in draft
    assert "1%" in draft and "4%" in draft
    assert "累计变化 3个百分点" in draft
    assert "1.5个百分点/完整业务日" in draft
    assert "是否加速恶化（后段斜率与前段比较）：是" in draft
    assert "2026-12-21T15:00" in draft and "2026-12-24T15:00" in draft
    assert "2026-12-22" not in draft


@pytest.mark.parametrize(
    "bad",
    [
        "partial",
        "complete",
        "missing_value",
        "flat",
        "wrong_direction",
        "unit",
        "watermark",
        "numeric_unit",
    ],
)
def test_r2_requires_three_worsening_verified_daily_values(snapshot, bad):
    series = snapshot.daily_metrics[0]
    last = series.points[-1]
    if bad in ("partial", "complete"):
        last = replace(last, source=source("quality", "质检台账", completeness=bad))
    elif bad == "missing_value":
        last = replace(last, value=None)
    elif bad == "flat":
        last = replace(last, value=2)
    elif bad == "wrong_direction":
        series = replace(series, direction="below")
    elif bad == "watermark":
        last = replace(last, source=source("quality", "质检台账", None))
    else:
        series = replace(series, unit="" if bad == "unit" else "17")
    assert (
        evaluate_r2(
            USER,
            HUB,
            replace(snapshot, daily_metrics=(replace(series, points=(*series.points[:-1], last)),)),
            now=FRIDAY,
        )
        == []
    )


def test_r2_supports_descending_metrics_and_caps_run_at_five(snapshot):
    series = snapshot.daily_metrics[0]
    points = tuple(
        DailyMetricPoint(WEEK + timedelta(days=offset), 80 - offset, snapshot.incidents[0].source)
        for offset in range(-2, 4)
    )
    [finding] = evaluate_r2(
        USER,
        HUB,
        RadarOpportunityInputs(daily_metrics=(replace(series, direction="below", points=points),)),
        now=FRIDAY,
    )
    assert "5 个完整业务日下降" in finding["summary"]
    assert "累计变化 4个百分点" in finding["summary"]
    assert "是否加速恶化（后段斜率与前段比较）：否" in finding["draft_markdown"]


def test_r3_includes_independent_sources_values_and_cutoffs_without_claiming_causation(snapshot):
    [finding] = evaluate_r3(USER, HUB, snapshot, now=FRIDAY)
    assert finding["priority"] == "P0"
    assert finding["evidence_meta"]["source_refs"] == ["spms", "production", "parts"]
    draft = finding["draft_markdown"]
    for hop in snapshot.linked_chains[0].hops:
        assert hop.source.source_name in draft
        assert hop.source.time_meta["watermark"] in draft
        assert f"{hop.value:g}{hop.unit}" in draft and f"{hop.baseline:g}{hop.unit}" in draft
    assert "同向并发" in draft and "需核实上下游关联" in draft
    assert not any(term in draft + finding["summary"] for term in ("因此", "导致", "造成", "引发"))


@pytest.mark.parametrize("status", ["unverified", "partial", "unknown_external_mcp"])
def test_r3_downgrades_single_unverified_watermark_without_changing_fingerprint(snapshot, status):
    [verified] = evaluate_r3(USER, HUB, snapshot, now=FRIDAY)
    [chain] = snapshot.linked_chains
    first, second, third = chain.hops
    second = replace(second, source=replace(second.source, watermark_status=status))
    [finding] = evaluate_r3(
        USER,
        HUB,
        replace(snapshot, linked_chains=(replace(chain, hops=(first, second, third)),)),
        now=FRIDAY,
    )
    assert finding["priority"] == "P1"
    assert finding["fingerprint"] == verified["fingerprint"]
    assert "待核验" in finding["draft_markdown"]


@pytest.mark.parametrize(
    "bad",
    [
        "missing_hop",
        "missing_slot",
        "missing_watermark",
        "invalid_watermark",
        "future",
        "unit",
        "baseline",
        "no_change",
        "same_source",
    ],
)
def test_r3_rejects_incomplete_or_unrelated_chains(snapshot, bad):
    [chain] = snapshot.linked_chains
    first, second, _ = chain.hops
    if bad == "missing_hop":
        chain = replace(chain, hops=(first,))
    elif bad == "missing_slot":
        chain = replace(chain, hops=(first, second, None))
    else:
        if bad == "missing_watermark":
            second = replace(
                second,
                source=replace(
                    second.source, time_meta={}, watermark_status="unknown_external_mcp"
                ),
            )
        elif bad == "invalid_watermark":
            second = replace(second, source=source("production", "生产看板", "soon"))
        elif bad == "future":
            second = replace(second, source=source("production", "生产看板", "2026-12-26"))
        elif bad == "unit":
            second = replace(second, unit="")
        elif bad == "baseline":
            second = replace(second, baseline=None)
        elif bad == "no_change":
            second = replace(second, value=second.baseline)
        else:
            second = replace(second, source=first.source)
        chain = replace(chain, hops=(first, second))
    assert evaluate_r3(USER, HUB, replace(snapshot, linked_chains=(chain,)), now=FRIDAY) == []


def test_r5_ranks_only_overdue_devices_and_defaults_to_five(snapshot):
    base = snapshot.inspection_plans[0]
    plans = tuple(
        replace(
            base,
            device_id=f"D{n:02}",
            device_name=f"设备-{n}",
            due_date=base.due_date - timedelta(days=n),
        )
        for n in range(1, 8)
    )
    [finding] = evaluate_r5(
        USER, HUB, replace(snapshot, inspection_plans=(*plans, plans[-1])), now=FRIDAY
    )
    draft = finding["draft_markdown"]
    assert "7 台" in draft and "最长逾期 11 天" in draft
    assert draft.index("D07") < draft.index("D03")
    assert "D02" not in draft
    assert str(plans[-1].due_date) in draft and "点检台账" in draft


@pytest.mark.parametrize(
    "changes",
    [
        {"device_status": "fault"},
        {"executed": True},
        {"executed": None},
        {"due_date": FRIDAY.date()},
        {"source": source("other", "点检台账")},
        {"source": source("dianjian", "点检台账", None)},
        {"source": source("dianjian", "点检台账", "2026-12-20")},
    ],
)
def test_r5_filters_nonmatching_devices(snapshot, changes):
    plan = replace(snapshot.inspection_plans[0], **changes)
    assert evaluate_r5(USER, HUB, replace(snapshot, inspection_plans=(plan,)), now=FRIDAY) == []


def test_o1_labels_hypothetical_improvement_and_reports_both_samples(snapshot):
    [finding] = evaluate_o1(USER, HUB, snapshot, now=FRIDAY)
    assert "51 个样本" in finding["summary"] and "30 个样本" in finding["summary"]
    assert "差值 6小时" in finding["summary"]
    assert "**测算假设**" in finding["draft_markdown"] and "50%" in finding["draft_markdown"]
    assert "12小时" in finding["draft_markdown"]


@pytest.mark.parametrize(
    "bad", ["small_benchmark", "small_lagging", "gap_equal", "unit", "watermark", "same_entity"]
)
def test_o1_rejects_incomparable_or_weak_benchmarks(snapshot, bad):
    [comparison] = snapshot.benchmarks
    if bad == "small_benchmark":
        comparison = replace(comparison, benchmark=replace(comparison.benchmark, sample_size=29))
    elif bad == "small_lagging":
        comparison = replace(comparison, lagging=replace(comparison.lagging, sample_size=29))
    elif bad == "gap_equal":
        comparison = replace(comparison, gap_threshold=6)
    elif bad == "unit":
        comparison = replace(comparison, unit="")
    elif bad == "watermark":
        comparison = replace(
            comparison,
            lagging=replace(comparison.lagging, source=source("lagging", "仓库台账", None)),
        )
    else:
        comparison = replace(
            comparison,
            lagging=replace(comparison.lagging, entity_id=comparison.benchmark.entity_id),
        )
    assert evaluate_o1(USER, HUB, replace(snapshot, benchmarks=(comparison,)), now=FRIDAY) == []


def test_o2_ranks_cumulative_losses_and_includes_return_only_without_guessing_money(snapshot):
    sample = snapshot.weekly_losses[0]
    returns = [
        replace(
            sample,
            entity_id="returns",
            entity_name="质退项",
            week_start=WEEK - timedelta(weeks=n),
            gross_profit=None,
            currency="",
            returns=5,
            return_unit="单",
            return_threshold=4,
        )
        for n in (0, 1)
    ]
    [finding] = evaluate_o2(
        USER, HUB, replace(snapshot, weekly_losses=(*snapshot.weekly_losses, *returns)), now=FRIDAY
    )
    draft = finding["draft_markdown"]
    assert draft.index("1700 CNY") < draft.index("120 CNY") < draft.index("质退项")
    assert "连续 2 周质退超阈" in draft and "5单（阈值 4单）" in draft
    assert "缺少可比毛利数据" in draft and "| 0 CNY |" not in draft
    assert "财务实绩" in draft


@pytest.mark.parametrize(
    "bad",
    [
        "gap",
        "partial",
        "zero",
        "currency",
        "wrong_unit",
        "missing",
        "alternating",
        "threshold_equal",
    ],
)
def test_o2_rejects_unverified_or_nonconsecutive_conditions(snapshot, bad):
    current = snapshot.weekly_losses[0]
    previous = replace(current, week_start=WEEK - timedelta(weeks=1))
    if bad == "gap":
        previous = replace(previous, week_start=WEEK - timedelta(weeks=2))
    elif bad == "partial":
        previous = replace(previous, source=source("profit", "财务实绩", completeness="partial"))
    elif bad == "zero":
        previous = replace(previous, gross_profit=0)
    elif bad == "currency":
        previous = replace(previous, currency="")
    elif bad == "wrong_unit":
        previous = replace(previous, currency="台")
    elif bad == "missing":
        previous = replace(previous, gross_profit=None)
    elif bad == "alternating":
        previous = replace(
            previous, gross_profit=None, returns=5, return_unit="单", return_threshold=4
        )
    else:
        current = replace(
            current, gross_profit=None, returns=4, return_unit="单", return_threshold=4
        )
        previous = replace(
            previous, gross_profit=None, returns=5, return_unit="单", return_threshold=4
        )
    assert (
        evaluate_o2(USER, HUB, replace(snapshot, weekly_losses=(current, previous)), now=FRIDAY)
        == []
    )


def test_o3_reports_the_token_threshold_and_each_billing_basis(snapshot):
    [finding] = evaluate_o3(USER, HUB, snapshot, now=FRIDAY)
    assert "10,000 Token" in finding["summary"] and "2 倍" in finding["summary"]
    assert (
        "模型甲 | 成员甲 | 8,000 Token | 3,000 Token | +5,000 Token | 估算口径"
        in finding["draft_markdown"]
    )
    assert (
        "模型乙 | 成员乙 | 2,000 Token | 2,000 Token | +0 Token | 实测账单"
        in finding["draft_markdown"]
    )


def test_o3_quota_can_trigger_without_treating_missing_previous_tokens_as_zero(snapshot):
    usage = replace(
        snapshot.token_usage[0],
        quota_tokens=10_000,
        lines=(TokenUsageLine("模型", "成员", 8_000, None, False),),
    )
    [finding] = evaluate_o3(USER, HUB, replace(snapshot, token_usage=(usage,)), now=FRIDAY)
    assert "已消耗 80.0%" in finding["summary"] and "环比待核" in finding["summary"]
    assert "8,000 Token | 缺数 | 缺数" in finding["draft_markdown"]


@pytest.mark.parametrize(
    ("current", "previous", "quota"),
    [
        (9_998, 4_999, None),
        (10_000, 5_001, None),
        (7_999, 7_999, 10_000),
        (10_000, 0, None),
        (10_000, None, None),
        (None, 1, 3),
    ],
)
def test_o3_enforces_growth_and_quota_boundaries(snapshot, current, previous, quota):
    usage = replace(
        snapshot.token_usage[0],
        quota_tokens=quota,
        lines=(TokenUsageLine("模型", "成员", current, previous, False),),
    )
    assert evaluate_o3(USER, HUB, replace(snapshot, token_usage=(usage,)), now=FRIDAY) == []


def test_o4_reports_a_verified_catalog_gap_and_uses_only_real_course_titles(snapshot):
    [gap] = evaluate_o4(USER, HUB, snapshot, now=FRIDAY)
    assert "暂无对应课程" in gap["draft_markdown"]
    assert "覆盖率缺数" in gap["draft_markdown"] and "0%" not in gap["draft_markdown"]
    coverage = replace(
        snapshot.training_coverage[0],
        coverage_percent=30,
        minimum_percent=60,
        course_names=("后摄基础操作",),
    )
    [match] = evaluate_o4(USER, HUB, replace(snapshot, training_coverage=(coverage,)), now=FRIDAY)
    assert "后摄基础操作" in match["draft_markdown"]
    assert "30%（最低覆盖率 60%）" in match["draft_markdown"]
    assert "暂无对应课程" not in match["draft_markdown"]


@pytest.mark.parametrize(
    "changes",
    [
        {"item_id": "camera-other"},
        {"scope_id": "warehouse-other"},
        {"course_names": None},
        {"coverage_percent": float("nan")},
        {"course_names": ("已有课",), "coverage_percent": 60, "minimum_percent": 60},
        {"source": source("training", "培训目录", None)},
    ],
)
def test_o4_requires_real_scope_and_item_intersection(snapshot, changes):
    coverage = replace(snapshot.training_coverage[0], **changes)
    assert (
        evaluate_o4(USER, HUB, replace(snapshot, training_coverage=(coverage,)), now=FRIDAY) == []
    )


def test_o5_counts_only_delivered_in_scope_unique_records_and_writes_four_sections(snapshot):
    closed, pending = snapshot.weekly_records
    ignored = (
        replace(closed, fingerprint="wrong-user", user_id=999),
        replace(closed, fingerprint="wrong-hub", hub_agent_id="another-hub"),
        replace(closed, fingerprint="low-priority", priority="P2"),
        replace(closed, fingerprint="last-week", delivered_at=FRIDAY - timedelta(weeks=1)),
        replace(closed, fingerprint="after-cutoff", delivered_at=FRIDAY),
        replace(closed, fingerprint="no-cutoff", source=replace(closed.source, time_meta={})),
    )
    old = replace(closed, status="open", delivered_at=closed.delivered_at - timedelta(days=1))
    [finding] = evaluate_o5(
        USER, HUB, replace(snapshot, weekly_records=(old, closed, pending, *ignored)), now=FRIDAY
    )
    draft = finding["draft_markdown"]
    assert "已推送 2 项 P0/P1" in draft and "已闭环 1 项，仍未决 1 项" in draft
    assert (
        draft.count("### ") == 4
        and len([line for line in draft.splitlines() if line[:3] in {"1. ", "2. ", "3. "}]) == 3
    )
    assert "fp-closed" in draft and "fp-pending" in draft
    assert not any(record.fingerprint in draft for record in ignored)
    assert "送达台账，水位 2026-12-25T17:00:00+08:00" in draft


@pytest.mark.parametrize(
    "bad", ["empty", "weekly_watermark_missing", "weekly_watermark_early", "only_previous_week"]
)
def test_o5_does_not_create_empty_or_unverified_review(snapshot, bad):
    if bad == "empty":
        snapshot = replace(snapshot, weekly_records=())
    elif bad == "weekly_watermark_missing":
        snapshot = replace(snapshot, weekly_watermark=None)
    elif bad == "weekly_watermark_early":
        snapshot = replace(snapshot, weekly_watermark=source("delivery", "送达台账", "2026-12-24"))
    else:
        record = replace(snapshot.weekly_records[0], delivered_at=FRIDAY - timedelta(weeks=1))
        snapshot = replace(snapshot, weekly_records=(record,))
    assert evaluate_o5(USER, HUB, snapshot, now=FRIDAY) == []


@pytest.mark.parametrize("evaluate", [evaluate_o1, evaluate_o2, evaluate_o4, evaluate_o5])
def test_weekly_rules_use_local_friday(evaluate, snapshot):
    assert evaluate(USER, HUB, snapshot, now=FRIDAY.astimezone(UTC))
    saturday = FRIDAY + timedelta(hours=6)
    assert saturday.astimezone(UTC).weekday() == 4
    assert evaluate(USER, HUB, snapshot, now=saturday.astimezone(UTC)) == []


@pytest.mark.parametrize("unit", [None, "", "100", "元"])
def test_o3_requires_token_units_even_with_a_quota(snapshot, unit):
    usage = replace(snapshot.token_usage[0], unit=unit, quota_tokens=10_000)
    assert evaluate_o3(USER, HUB, replace(snapshot, token_usage=(usage,)), now=FRIDAY) == []


def test_o3_requires_a_watermark_even_with_valid_measured_tokens(snapshot):
    usage = snapshot.token_usage[0]
    assert (
        evaluate_o3(
            USER,
            HUB,
            replace(
                snapshot,
                token_usage=(replace(usage, source=replace(usage.source, time_meta=None)),),
            ),
            now=FRIDAY,
        )
        == []
    )


def test_aggregate_deduplicates_repeated_observations_and_separates_periods(snapshot):
    [chain] = snapshot.linked_chains
    next_period = replace(chain, period="下一统计期", comparison_period=chain.period)
    findings = evaluate_radar_and_opportunities(
        USER, HUB, RadarOpportunityInputs(linked_chains=(chain, chain, next_period)), now=FRIDAY
    )
    assert len(findings) == 2
    assert len({finding["fingerprint"] for finding in findings}) == 2


def test_numeric_booleans_are_not_measurements(snapshot):
    [chain] = snapshot.linked_chains
    first, second, *_ = chain.hops
    first = replace(first, value=cast(float, True))
    assert (
        evaluate_r3(
            USER,
            HUB,
            replace(snapshot, linked_chains=(replace(chain, hops=(first, second)),)),
            now=FRIDAY,
        )
        == []
    )
