"""P3-B rules over authorized, read-only business evidence.

Callers supply normalized observations, including the original per-source
``_time_meta``. Weekly rules run on local Friday. Morning and evening delivery
windows belong to the caller, which can invoke the individual rules directly.
"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from hashlib import sha256
from statistics import mean
from typing import Literal, cast
from zoneinfo import ZoneInfo

from octop.infra.briefs.personal_feishu import sanitize_personal_text
from octop.infra.proactive.contracts import (
    UNKNOWN_EXTERNAL_MCP,
    Priority,
    ProactiveFinding,
    Scenario,
)

type RadarScenario = Literal["R2", "R3", "R5", "O1", "O2", "O3", "O4", "O5"]
type Direction = Literal["above", "below"]
type ScanTime = datetime | int | None


@dataclass(frozen=True)
class SourceEvidence:
    source_id: str
    source_name: str
    time_meta: Mapping[str, object] | None
    watermark_status: str = ""
    source_refs: Sequence[str] = ()


@dataclass(frozen=True)
class DailyMetricPoint:
    business_date: date
    value: float | None
    source: SourceEvidence


@dataclass(frozen=True)
class DailyMetricSeries:
    metric_id: str
    metric_name: str
    unit: str | None
    direction: Direction
    points: Sequence[DailyMetricPoint]


@dataclass(frozen=True)
class MetricHop:
    metric_id: str
    metric_name: str
    value: float | None
    baseline: float | None
    unit: str | None
    direction: Direction
    source: SourceEvidence


@dataclass(frozen=True)
class LinkedMetricChain:
    chain_id: str
    entity_id: str
    period: str
    comparison_period: str
    # The adapter aligns entity and periods. An expected but absent hop stays in its slot.
    hops: Sequence[MetricHop | None]


@dataclass(frozen=True)
class InspectionPlan:
    device_id: str
    device_name: str
    device_status: str
    due_date: date  # The plan is due by the end of this local business date.
    executed: bool | None
    source: SourceEvidence


@dataclass(frozen=True)
class BenchmarkSide:
    entity_id: str
    entity_name: str
    value: float | None
    sample_size: int | None
    source: SourceEvidence


@dataclass(frozen=True)
class BenchmarkComparison:
    category_id: str
    category_name: str
    metric_id: str
    metric_name: str
    unit: str | None
    period: str
    better_direction: Direction
    gap_threshold: float
    min_sample_size: int
    benchmark: BenchmarkSide
    lagging: BenchmarkSide
    assumed_gap_closure: float = 1.0


@dataclass(frozen=True)
class WeeklyLoss:
    entity_id: str
    entity_name: str
    week_start: date  # Monday, in the server timezone.
    source: SourceEvidence
    gross_profit: float | None = None
    currency: str | None = None
    returns: float | None = None
    return_unit: str | None = None
    return_threshold: float | None = None


@dataclass(frozen=True)
class TokenUsageLine:
    model: str
    member: str
    current_tokens: int | None
    previous_tokens: int | None
    is_estimated: bool


@dataclass(frozen=True)
class TokenUsagePeriod:
    period: str
    comparison_period: str
    unit: str | None
    source: SourceEvidence
    lines: Sequence[TokenUsageLine]
    quota_tokens: int | None = None


@dataclass(frozen=True)
class IncidentMetric:
    scope_id: str
    item_id: str
    item_name: str
    metric_name: str
    period: str
    value: float | None
    threshold: float | None
    unit: str | None
    source: SourceEvidence


@dataclass(frozen=True)
class TrainingCoverage:
    scope_id: str
    item_id: str
    period: str
    coverage_percent: float | None
    minimum_percent: float | None
    # An empty sequence is a confirmed catalog gap. None means the catalog was unavailable.
    course_names: Sequence[str] | None
    source: SourceEvidence


@dataclass(frozen=True)
class WeeklyReviewRecord:
    user_id: int
    hub_agent_id: str
    fingerprint: str
    title: str
    priority: Priority
    status: Literal["done", "open"]
    delivered_at: datetime
    source: SourceEvidence


@dataclass(frozen=True)
class RadarOpportunityInputs:
    daily_metrics: Sequence[DailyMetricSeries] = ()
    linked_chains: Sequence[LinkedMetricChain] = ()
    inspection_plans: Sequence[InspectionPlan] = ()
    benchmarks: Sequence[BenchmarkComparison] = ()
    weekly_losses: Sequence[WeeklyLoss] = ()
    token_usage: Sequence[TokenUsagePeriod] = ()
    incidents: Sequence[IncidentMetric] = ()
    training_coverage: Sequence[TrainingCoverage] = ()
    weekly_records: Sequence[WeeklyReviewRecord] = ()
    weekly_watermark: SourceEvidence | None = None
    inspection_top_n: int = 5
    timezone: str = "Asia/Shanghai"


def _label(value: str | None) -> str:
    return sanitize_personal_text(value or "", max_len=180).replace("|", "｜")


def _unit(value: str | None) -> str:
    name = _label(value)
    return name if any(c.isalpha() or c in "%‰°¥$€£￥" for c in name) else ""


def _delta_unit(unit: str) -> str:
    return {"%": "个百分点", "‰": "千分点"}.get(unit, unit)


def _currency(value: str | None) -> str:
    unit = _label(value)
    if unit in (
        "¥",
        "￥",
        "$",
        "€",
        "£",
        "人民币",
        "美元",
        "欧元",
        "英镑",
        "日元",
        "港元",
        "元",
        "万元",
    ):
        return unit
    if len(unit) == 3 and unit.isascii() and unit.isalpha():
        return unit.upper()
    return ""


def _finite(value: float | None) -> bool:
    try:
        return (
            isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value)
        )
    except OverflowError:
        return False


def _count(value: int | None) -> bool:
    return type(value) is int and value >= 0 and _finite(value)


def _change(value: float, baseline: float, direction: Direction) -> float:
    if direction == "above":
        return value - baseline
    if direction == "below":
        return baseline - value
    return math.nan


def _week(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _clock(inputs: RadarOpportunityInputs, now: ScanTime) -> datetime:
    zone = ZoneInfo(inputs.timezone)
    if now is None:
        return datetime.now(zone)
    if isinstance(now, int):
        return datetime.fromtimestamp(now, zone)
    return now.astimezone(zone) if now.tzinfo else now.replace(tzinfo=zone)


@dataclass(frozen=True)
class _Evidence:
    source: SourceEvidence
    cutoff: datetime
    verified: bool

    @property
    def line(self) -> str:
        verification = "" if self.verified else "（待核验）"
        return f"{_label(self.source.source_name)}，水位 {self.cutoff.isoformat()}{verification}"


def _evidence(source: SourceEvidence, now: datetime) -> _Evidence | None:
    meta = source.time_meta or {}
    watermark = next(
        (
            meta[key]
            for key in (
                "watermark",
                "as_of",
                "data_as_of",
                "cutoff",
                "until",
                "data_cutoff",
                "cutoff_at",
            )
            if meta.get(key)
        ),
        None,
    )
    if (
        not isinstance(watermark, str)
        or not source.source_id.strip()
        or not _label(source.source_name)
    ):
        return None
    try:
        parsed = datetime.fromisoformat(watermark.strip())
        cutoff = (
            parsed.astimezone(now.tzinfo) if parsed.tzinfo else parsed.replace(tzinfo=now.tzinfo)
        )
    except ValueError:
        return None
    statuses = (source.watermark_status, meta.get("watermark_status"), meta.get("status"))
    completeness = meta.get("completeness")
    if (
        cutoff > now
        or meta.get("stale") is True
        or completeness in ("missing", "stale", "缺失", "断更")
        or any(
            status in ("stale", "missing", "invalid", "discontinued", "断更") for status in statuses
        )
    ):
        return None
    verified = (
        completeness == "verified"
        and meta.get("complete") is not False
        and meta.get("verified") is not False
        and all(status in (None, "", "verified") for status in statuses)
    )
    return _Evidence(source, cutoff, verified)


def _fingerprint(*parts: str | int) -> str:
    return sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def _finding(
    user_id: int,
    hub_agent_id: str,
    now: datetime,
    code: RadarScenario,
    priority: Priority,
    key: tuple[str, ...],
    evidence: Sequence[_Evidence],
    title: str,
    summary: str,
    draft: str,
) -> ProactiveFinding:
    lead = evidence[0]
    verified = all(item.verified for item in evidence)
    has_external = any(
        UNKNOWN_EXTERNAL_MCP
        in (
            item.source.watermark_status,
            (item.source.time_meta or {}).get("watermark_status"),
        )
        for item in evidence
    )
    fingerprint = _fingerprint(code, *key)
    timestamp = int(now.timestamp())
    # The integration slice extends the shared P3-A Scenario literal and category map.
    return {
        "finding_id": _fingerprint(user_id, hub_agent_id, fingerprint)[:26],
        "user_id": user_id,
        "hub_agent_id": hub_agent_id,
        "scenario_code": cast(Scenario, code),
        "category": "risk" if code.startswith("R") else "opportunity",
        "priority": priority,
        "source_id": lead.source.source_id,
        "source_name": _label(lead.source.source_name),
        "title": title,
        "summary": summary,
        "draft_markdown": draft,
        "evidence_meta": {
            "watermark": lead.cutoff.isoformat(),
            "collected_at": now.isoformat(timespec="seconds"),
            "completeness": "verified" if verified else "unverified",
            "watermark_status": UNKNOWN_EXTERNAL_MCP
            if has_external
            else ("verified" if verified else "unverified"),
            "source_refs": list(
                dict.fromkeys(
                    ref
                    for item in evidence
                    for ref in (item.source.source_id, *map(_label, item.source.source_refs))
                    if ref
                )
            ),
            "memory_refs": [],
        },
        "fingerprint": fingerprint,
        "status": "active",
        "helpful_at": None,
        "created_at": timestamp,
        "updated_at": timestamp,
    }


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    return "\n".join(
        "| " + " | ".join(row) + " |" for row in (headers, ["---"] * len(headers), *rows)
    )


def evaluate_r2(
    user_id: int, hub_agent_id: str, inputs: RadarOpportunityInputs, *, now: ScanTime = None
) -> list[ProactiveFinding]:
    current = _clock(inputs, now)
    findings = []
    for series in inputs.daily_metrics:
        name, unit = _label(series.metric_name), _unit(series.unit)
        if not (series.metric_id.strip() and name and unit):
            continue
        points: dict[date, tuple[float, _Evidence]] = {}
        for point in series.points:
            evidence = _evidence(point.source, current)
            if (
                evidence is None
                or not evidence.verified
                or point.business_date > evidence.cutoff.date()
                or point.value is None
                or not _finite(point.value)
            ):
                continue
            if point.business_date in points:
                # The adapter must provide one verified observation per metric and business day.
                break
            points[point.business_date] = (point.value, evidence)
        else:
            dates = sorted(points)[-5:]
            if len(dates) < 3 or len({points[day][1].source.source_id for day in dates}) != 1:
                continue
            changes = [
                _change(points[day][0], points[previous][0], series.direction)
                for previous, day in zip(dates, dates[1:], strict=False)
            ]
            streak = 0
            for change in reversed(changes):
                if not _finite(change) or change <= 0:
                    break
                streak += 1
            if streak < 2:
                continue
            dates, changes = dates[-streak - 1 :], changes[-streak:]
            start, end = dates[0], dates[-1]
            start_value, start_evidence = points[start]
            end_value, end_evidence = points[end]
            total = _change(end_value, start_value, series.direction)
            if not _finite(total):
                continue
            half = streak // 2
            acceleration = "是" if mean(changes[-half:]) > mean(changes[:half]) else "否"
            delta_unit = _delta_unit(unit)
            direction = "上升" if series.direction == "above" else "下降"
            summary = (
                f"{name}连续 {len(dates)} 个完整业务日{direction}，{start} 的 {start_value:g}{unit}"
                f"至 {end} 的 {end_value:g}{unit}，累计变化 {total:g}{delta_unit}。{end_evidence.line}。"
            )
            draft = (
                f"{summary}\n\n日均恶化 {total / streak:g}{delta_unit}/完整业务日。"
                f"是否加速恶化（后段斜率与前段比较）：{acceleration}。\n\n"
                f"起点：{start_evidence.line}。\n终点：{end_evidence.line}。"
            )
            findings.append(
                _finding(
                    user_id,
                    hub_agent_id,
                    current,
                    "R2",
                    "P1",
                    (end_evidence.source.source_id, series.metric_id, str(_week(end))),
                    [end_evidence, start_evidence],
                    f"{name}连续恶化",
                    summary,
                    draft,
                )
            )
    return findings


def evaluate_r3(
    user_id: int, hub_agent_id: str, inputs: RadarOpportunityInputs, *, now: ScanTime = None
) -> list[ProactiveFinding]:
    current = _clock(inputs, now)
    findings = []
    for chain in inputs.linked_chains:
        period, baseline = _label(chain.period), _label(chain.comparison_period)
        if not (
            chain.chain_id.strip()
            and chain.entity_id.strip()
            and period
            and baseline
            and period != baseline
            and 2 <= len(chain.hops) <= 3
        ):
            continue
        evidence = []
        rows = []
        seen_sources = set()
        for hop in chain.hops:
            if hop is None or hop.source.source_id in seen_sources:
                break
            source = _evidence(hop.source, current)
            name, unit = _label(hop.metric_name), _unit(hop.unit)
            value, previous = hop.value, hop.baseline
            if (
                source is None
                or not (hop.metric_id.strip() and name and unit)
                or value is None
                or previous is None
                or not _finite(value)
                or not _finite(previous)
            ):
                break
            change = _change(value, previous, hop.direction)
            if not _finite(change) or change <= 0:
                break
            seen_sources.add(hop.source.source_id)
            evidence.append(source)
            rows.append((name, f"{value:g}{unit}", f"{previous:g}{unit}", source.line))
        else:
            summary = (
                f"{period}同向并发，需核实上下游关联。"
                + "；".join(
                    f"{name} {value}（{baseline} {previous}，{source}）"
                    for name, value, previous, source in rows
                )
                + "。"
            )
            draft = (
                "### 同向并发，需核实上下游关联\n\n"
                + _table(("环节", period, baseline, "来源与水位"), rows)
                + "\n\n### 对账核查草稿\n\n"
                "- 按同一批次或订单编号对账，核对各系统统计范围和时间窗口。\n"
                "- 抽查各环节记录及处理时点，记录可以关联和尚待核实的项。"
            )
            findings.append(
                _finding(
                    user_id,
                    hub_agent_id,
                    current,
                    "R3",
                    "P0" if all(item.verified for item in evidence) else "P1",
                    (chain.entity_id, chain.chain_id, chain.period),
                    evidence,
                    "跨系统风险同向并发",
                    summary,
                    draft,
                )
            )
    return findings


def evaluate_r5(
    user_id: int, hub_agent_id: str, inputs: RadarOpportunityInputs, *, now: ScanTime = None
) -> list[ProactiveFinding]:
    current = _clock(inputs, now)
    overdue = []
    for plan in inputs.inspection_plans:
        if not (
            plan.source.source_id == "dianjian"
            and plan.device_id.strip()
            and _label(plan.device_name)
            and plan.device_status == "normal"
            and plan.executed is False
        ):
            continue
        evidence = _evidence(plan.source, current)
        if evidence is not None and evidence.verified and plan.due_date < evidence.cutoff.date():
            overdue.append(((evidence.cutoff.date() - plan.due_date).days, plan, evidence))
    if not overdue or inputs.inspection_top_n < 1:
        return []
    overdue.sort(key=lambda row: (-row[0], row[1].device_id, row[1].due_date, row[2].cutoff))
    by_device: dict[str, tuple[int, InspectionPlan, _Evidence]] = {}
    for days, plan, evidence in overdue:
        by_device.setdefault(plan.device_id, (days, plan, evidence))
    top = list(by_device.values())[: inputs.inspection_top_n]
    sources = [source for _, _, source in top]
    latest = max((item[2] for item in by_device.values()), key=lambda source: source.cutoff)
    rows = [
        (
            _label(plan.device_name),
            _label(plan.device_id),
            str(plan.due_date),
            f"{days} 天",
            source.line,
        )
        for days, plan, source in top
    ]
    summary = (
        f"{len(by_device)} 台状态正常的设备在计划到期日后仍有未执行记录，"
        f"最长逾期 {top[0][0]} 天。{latest.line}。"
    )
    draft = summary + "\n\n" + _table(("设备", "编号", "到期日", "逾期", "来源与水位"), rows)
    return [
        _finding(
            user_id,
            hub_agent_id,
            current,
            "R5",
            "P1",
            ("dianjian", str(_week(latest.cutoff.date()))),
            [latest, *sources],
            "设备正常状态下的逾期点检",
            summary,
            draft,
        )
    ]


def evaluate_o1(
    user_id: int, hub_agent_id: str, inputs: RadarOpportunityInputs, *, now: ScanTime = None
) -> list[ProactiveFinding]:
    current = _clock(inputs, now)
    if current.weekday() != 4:
        return []
    findings = []
    for comparison in inputs.benchmarks:
        benchmark, lagging = comparison.benchmark, comparison.lagging
        first, second = _evidence(benchmark.source, current), _evidence(lagging.source, current)
        category = _label(comparison.category_name)
        metric, period, unit = (
            _label(comparison.metric_name),
            _label(comparison.period),
            _unit(comparison.unit),
        )
        best, lag = _label(benchmark.entity_name), _label(lagging.entity_name)
        minimum, threshold, assumption = (
            comparison.min_sample_size,
            comparison.gap_threshold,
            comparison.assumed_gap_closure,
        )
        if (
            first is None
            or second is None
            or not first.verified
            or not second.verified
            or not all(
                (
                    category,
                    metric,
                    period,
                    unit,
                    best,
                    lag,
                    comparison.category_id.strip(),
                    comparison.metric_id.strip(),
                    benchmark.entity_id.strip(),
                    lagging.entity_id.strip(),
                )
            )
            or benchmark.entity_id == lagging.entity_id
            or benchmark.value is None
            or lagging.value is None
            or not _finite(benchmark.value)
            or not _finite(lagging.value)
            or not _count(minimum)
            or minimum <= 0
            or benchmark.sample_size is None
            or lagging.sample_size is None
            or not _count(benchmark.sample_size)
            or not _count(lagging.sample_size)
            or min(benchmark.sample_size, lagging.sample_size) < minimum
            or not _finite(threshold)
            or threshold < 0
            or not _finite(assumption)
            or not 0 < assumption <= 1
        ):
            continue
        gap = _change(benchmark.value, lagging.value, comparison.better_direction)
        if not _finite(gap) or gap <= threshold:
            continue
        delta_unit = _delta_unit(unit)
        summary = (
            f"{period} {category}{metric}，{best} {benchmark.value:g}{unit}"
            f"（{benchmark.sample_size} 个样本，{first.line}），"
            f"{lag} {lagging.value:g}{unit}（{lagging.sample_size} 个样本，{second.line}）。"
            f"差值 {gap:g}{delta_unit}，超过阈值 {threshold:g}{delta_unit}。"
        )
        draft = (
            summary + "\n\n**测算假设**：样本结构和统计口径保持一致，落后方达到所列差距收窄比例。"
            "以下为指标情景测算。\n\n"
            + _table(
                ("改善情景", "当前水平", "测算改善幅度", "测算水平"),
                [
                    (
                        f"收窄 {assumption:.0%} 的差距",
                        f"{lagging.value:g}{unit}",
                        f"{gap * assumption:g}{delta_unit}",
                        f"{lagging.value * (1 - assumption) + benchmark.value * assumption:g}{unit}",
                    )
                ],
            )
        )
        findings.append(
            _finding(
                user_id,
                hub_agent_id,
                current,
                "O1",
                "P3",
                (
                    comparison.category_id,
                    comparison.metric_id,
                    *sorted((benchmark.entity_id, lagging.entity_id)),
                    comparison.period,
                ),
                [first, second],
                f"{category}{metric}标杆差",
                summary,
                draft,
            )
        )
    return findings


@dataclass(frozen=True)
class _LossRun:
    entity: WeeklyLoss
    weeks: int
    detail: str
    loss: float | None
    currency: str
    evidence: Sequence[_Evidence]


def _loss_run(history: dict[date, tuple[WeeklyLoss, _Evidence]]) -> _LossRun | None:
    latest = max(history)
    rows: list[tuple[WeeklyLoss, _Evidence]] = []
    week = latest
    while week in history:
        rows.append(history[week])
        week -= timedelta(weeks=1)
    entity = rows[0][0]
    currency = _currency(entity.currency)
    negative_weeks = 0
    for row, _ in rows:
        amount = row.gross_profit
        if (
            not currency
            or _currency(row.currency) != currency
            or amount is None
            or not _finite(amount)
            or amount >= 0
        ):
            break
        negative_weeks += 1
    return_weeks = 0
    return_details = []
    unit = _unit(entity.return_unit)
    for row, _ in rows:
        value, threshold = row.returns, row.return_threshold
        if (
            not unit
            or _unit(row.return_unit) != unit
            or value is None
            or threshold is None
            or not _finite(value)
            or not _finite(threshold)
            or not value > threshold >= 0
        ):
            break
        return_weeks += 1
        return_details.append(f"{row.week_start} {value:g}{unit}（阈值 {threshold:g}{unit}）")
    if max(negative_weeks, return_weeks) < 2:
        return None
    details = []
    if negative_weeks >= 2:
        details.append(f"连续 {negative_weeks} 周负毛利（零毛利为基准）")
    if return_weeks >= 2:
        details.append(f"连续 {return_weeks} 周质退超阈，" + "；".join(return_details))
    weeks = max(negative_weeks, return_weeks)
    amounts = [row.gross_profit for row, _ in rows[:weeks] if _currency(row.currency) == currency]
    loss = None
    if currency and len(amounts) == weeks and all(_finite(amount) for amount in amounts):
        total = sum(-amount for amount in amounts if amount is not None and amount < 0)
        if _finite(total):
            loss = total
    return _LossRun(
        entity,
        weeks,
        "；".join(details),
        loss,
        currency if loss is not None else "",
        [evidence for _, evidence in rows[:weeks]],
    )


def evaluate_o2(
    user_id: int, hub_agent_id: str, inputs: RadarOpportunityInputs, *, now: ScanTime = None
) -> list[ProactiveFinding]:
    current = _clock(inputs, now)
    if current.weekday() != 4:
        return []
    groups: dict[tuple[str, str], dict[date, tuple[WeeklyLoss, _Evidence]]] = defaultdict(dict)
    duplicates = set()
    for row in inputs.weekly_losses:
        evidence = _evidence(row.source, current)
        if not (
            evidence
            and evidence.verified
            and row.entity_id.strip()
            and _label(row.entity_name)
            and row.week_start.weekday() == 0
            and row.week_start + timedelta(days=4) <= evidence.cutoff.date()
        ):
            continue
        key = (row.source.source_id, row.entity_id)
        if row.week_start in groups[key]:
            duplicates.add(key)
        groups[key][row.week_start] = (row, evidence)
    by_source: dict[tuple[str, date], list[_LossRun]] = defaultdict(list)
    for key, history in groups.items():
        if key not in duplicates and (run := _loss_run(history)) is not None:
            by_source[key[0], run.entity.week_start].append(run)
    findings = []
    for (source_id, period), runs in sorted(by_source.items()):
        # Rank within each currency. Qualifying return-only rows without a loss amount come last.
        runs.sort(
            key=lambda run: (
                not run.currency,
                run.currency,
                -run.loss if run.loss is not None else math.inf,
                run.entity.entity_id,
            )
        )
        latest = max((run.evidence[0] for run in runs), key=lambda item: item.cutoff)
        summary = f"截至 {period} 当周，{len(runs)} 项连续负毛利或质退超阈。{latest.line}。"
        rows = []
        sources = [latest]
        currency_counts: dict[str, int] = defaultdict(int)
        for run in runs:
            if currency_counts[run.currency] >= 5:
                continue
            currency_counts[run.currency] += 1
            sources.extend(run.evidence)
            rows.append(
                (
                    _label(run.entity.entity_name),
                    f"{run.weeks} 周",
                    run.detail,
                    f"{run.loss:g} {run.currency}" if run.loss is not None else "缺少可比毛利数据",
                    f"{run.evidence[0].line}；起点 {run.evidence[-1].line}",
                )
            )
        draft = (
            summary
            + "\n\n"
            + _table(("SKU / 故障项", "连续周数", "触发依据", "累计亏损额", "来源与水位"), rows)
        )
        findings.append(
            _finding(
                user_id,
                hub_agent_id,
                current,
                "O2",
                "P3",
                (source_id, str(period)),
                sources,
                "结构性止损点",
                summary,
                draft,
            )
        )
    return findings


def evaluate_o3(
    user_id: int, hub_agent_id: str, inputs: RadarOpportunityInputs, *, now: ScanTime = None
) -> list[ProactiveFinding]:
    current = _clock(inputs, now)
    findings = []
    for usage in inputs.token_usage:
        evidence = _evidence(usage.source, current)
        period, comparison = _label(usage.period), _label(usage.comparison_period)
        if (
            evidence is None
            or not evidence.verified
            or not period
            or not comparison
            or period == comparison
            or _unit(usage.unit).casefold() not in ("token", "tokens")
            or not usage.lines
        ):
            continue
        rows = []
        active_tokens = 0
        previous_tokens = 0
        previous_complete = True
        seen = set()
        for line in sorted(usage.lines, key=lambda line: (line.model, line.member)):
            model, member = _label(line.model), _label(line.member)
            count, previous = line.current_tokens, line.previous_tokens
            if (
                not model
                or not member
                or (line.model, line.member) in seen
                or type(line.is_estimated) is not bool
                or count is None
                or not _count(count)
                or (previous is not None and not _count(previous))
            ):
                break
            seen.add((line.model, line.member))
            active_tokens += count
            if previous is None:
                previous_complete = False
            else:
                previous_tokens += previous
            rows.append(
                (
                    model,
                    member,
                    f"{count:,} Token",
                    f"{previous:,} Token" if previous is not None else "缺数",
                    f"{count - previous:+,} Token" if previous is not None else "缺数",
                    "估算口径" if line.is_estimated else "实测账单",
                )
            )
        else:
            quota = usage.quota_tokens
            growth_trigger = (
                previous_complete
                and previous_tokens > 0
                and active_tokens >= max(10_000, 2 * previous_tokens)
            )
            quota_trigger = (
                quota is not None and _count(quota) and quota > 0 and 5 * active_tokens >= 4 * quota
            )
            if not (growth_trigger or quota_trigger):
                continue
            basis = " / ".join(sorted({row[-1] for row in rows}))
            summary = f"{period}用量 {active_tokens:,} Token（{basis}）。"
            if previous_complete:
                summary += f"{comparison}用量 {previous_tokens:,} Token。"
                if previous_tokens > 0:
                    summary += f"为对照期的 {active_tokens / previous_tokens:g} 倍。"
            else:
                summary += f"{comparison}分项有缺数，环比待核。"
            if quota_trigger and quota is not None:
                summary += f"周期额度 {quota:,} Token，已消耗 {active_tokens / quota:.1%}。"
            summary += f"{evidence.line}。"
            draft = (
                summary
                + "\n\n"
                + _table(("模型", "成员", period, comparison, "增量", "口径"), rows)
                + "\n\n核查草稿：复核高增量分项的调用量、任务类型和账单口径。"
            )
            findings.append(
                _finding(
                    user_id,
                    hub_agent_id,
                    current,
                    "O3",
                    "P2",
                    (usage.source.source_id, usage.period),
                    [evidence],
                    "词元用量与额度复核",
                    summary,
                    draft,
                )
            )
    return findings


def evaluate_o4(
    user_id: int, hub_agent_id: str, inputs: RadarOpportunityInputs, *, now: ScanTime = None
) -> list[ProactiveFinding]:
    current = _clock(inputs, now)
    if current.weekday() != 4:
        return []
    coverage_by_item: dict[tuple[str, str], list[TrainingCoverage]] = defaultdict(list)
    for coverage in inputs.training_coverage:
        coverage_by_item[coverage.scope_id, coverage.item_id].append(coverage)
    findings = []
    for incident in inputs.incidents:
        evidence = _evidence(incident.source, current)
        metric, name, period, unit = (
            _label(incident.metric_name),
            _label(incident.item_name),
            _label(incident.period),
            _unit(incident.unit),
        )
        value, threshold = incident.value, incident.threshold
        if (
            evidence is None
            or not evidence.verified
            or not all(
                (incident.scope_id.strip(), incident.item_id.strip(), metric, name, period, unit)
            )
            or value is None
            or threshold is None
            or not _finite(value)
            or not _finite(threshold)
            or not value > threshold >= 0
        ):
            continue
        matches = []
        for coverage in coverage_by_item[incident.scope_id, incident.item_id]:
            training = _evidence(coverage.source, current)
            if not (
                training
                and training.verified
                and _label(coverage.period)
                and coverage.course_names is not None
            ):
                continue
            courses = tuple(dict.fromkeys(_label(course) for course in coverage.course_names))
            if "" in courses:
                continue
            rate, minimum = coverage.coverage_percent, coverage.minimum_percent
            if rate is not None and (not _finite(rate) or not 0 <= rate <= 100):
                continue
            low = (
                rate is not None
                and minimum is not None
                and _finite(minimum)
                and rate < minimum <= 100
            )
            if (courses and not low) or (not courses and rate not in (0, None)):
                continue
            if low and rate is not None and minimum is not None:
                coverage_text = f"{rate:g}%（最低覆盖率 {minimum:g}%）"
            elif rate is not None:
                coverage_text = f"{rate:g}%"
            else:
                coverage_text = "覆盖率缺数（目录核对为 0 门对应课程）"
            matches.append((training, _label(coverage.period), coverage_text, courses))
        if not matches:
            continue
        matches.sort(
            key=lambda item: (item[0].source.source_id, item[0].cutoff, item[1], item[2], item[3])
        )
        summary = (
            f"{period} {name}{metric} {value:g}{unit}，超过阈值 {threshold:g}{unit}（{evidence.line}）。"
            f"同项培训覆盖："
            + "；".join(
                f"{window} {coverage}，{('、'.join(courses) if courses else '暂无对应课程')}（{source.line}）"
                for source, window, coverage, courses in matches
            )
            + "。"
        )
        draft = (
            summary
            + "\n\n"
            + _table(
                (
                    "高发项",
                    "实测 / 阈值",
                    "培训统计期",
                    "现有覆盖率",
                    "实有课程或主题",
                    "培训来源与水位",
                ),
                [
                    (
                        name,
                        f"{value:g}{unit} / {threshold:g}{unit}",
                        window,
                        coverage,
                        "、".join(courses) if courses else "暂无对应课程",
                        source.line,
                    )
                    for source, window, coverage, courses in matches
                ],
            )
        )
        findings.append(
            _finding(
                user_id,
                hub_agent_id,
                current,
                "O4",
                "P3",
                (incident.source.source_id, incident.scope_id, incident.item_id, incident.period),
                [evidence, *(source for source, *_ in matches)],
                f"{name}培训覆盖缺口",
                summary,
                draft,
            )
        )
    return findings


def evaluate_o5(
    user_id: int, hub_agent_id: str, inputs: RadarOpportunityInputs, *, now: ScanTime = None
) -> list[ProactiveFinding]:
    current = _clock(inputs, now)
    if current.weekday() != 4 or inputs.weekly_watermark is None:
        return []
    snapshot = _evidence(inputs.weekly_watermark, current)
    start = _week(current.date())
    if snapshot is None or not snapshot.verified or snapshot.cutoff.date() != current.date():
        return []
    records: dict[str, tuple[WeeklyReviewRecord, _Evidence]] = {}
    for record in inputs.weekly_records:
        if (
            record.user_id != user_id
            or record.hub_agent_id != hub_agent_id
            or record.priority not in ("P0", "P1")
            or record.status not in ("done", "open")
            or not record.delivered_at.tzinfo
            or record.delivered_at > snapshot.cutoff
            or record.delivered_at.astimezone(current.tzinfo).date() < start
            or not record.fingerprint.strip()
            or not _label(record.title)
        ):
            continue
        source = _evidence(record.source, current)
        if source is None or source.cutoff > snapshot.cutoff:
            continue
        prior = records.get(record.fingerprint)
        if prior is None or (record.delivered_at, source.cutoff, record.status, record.title) > (
            prior[0].delivered_at,
            prior[1].cutoff,
            prior[0].status,
            prior[0].title,
        ):
            records[record.fingerprint] = (record, source)
    if not records:
        return []
    core = []
    closed: list[str] = []
    open_items: list[str] = []
    sources = [snapshot]
    for fingerprint, (record, source) in sorted(
        records.items(), key=lambda item: (item[1][0].priority, item[0])
    ):
        label = f"- {_label(record.title)}（{record.priority}，指纹 `{_label(fingerprint)}`）"
        core.append(
            f"{label}，推送 {record.delivered_at.astimezone(current.tzinfo).isoformat()}，{source.line}。"
        )
        (closed if record.status == "done" else open_items).append(label)
        sources.append(source)
    summary = (
        f"{start} 至 {snapshot.cutoff.date()} 已推送 {len(records)} 项 P0/P1 异常，"
        f"已闭环 {len(closed)} 项，仍未决 {len(open_items)} 项。{snapshot.line}。"
    )
    pending_question = (
        "仍未决项的责任人、核查节点和补证日期是什么？"
        if open_items
        else "已闭环项的复验时间与口径是什么？"
    )
    draft = "\n\n".join(
        (
            "### 本周核心异常\n" + summary + "\n" + "\n".join(core),
            "### 已闭环进展\n" + ("\n".join(closed) or "台账记录为 0 项。"),
            "### 仍未决风险\n" + ("\n".join(open_items) or "台账记录为 0 项。"),
            "### 下周建议追问的 3 个核心问题\n"
            f"1. {pending_question}\n"
            "2. 本周已推送异常在下一对照期的指标和水位如何变化？\n"
            "3. 哪些来源的记录需要补齐，才能核对本周异常的处理结果？",
        )
    )
    return [
        _finding(
            user_id,
            hub_agent_id,
            current,
            "O5",
            "P3",
            (str(start),),
            sources,
            "周度经营复盘草稿",
            summary,
            draft,
        )
    ]


def evaluate_radar_and_opportunities(
    user_id: int, hub_agent_id: str, inputs: RadarOpportunityInputs, *, now: ScanTime = None
) -> list[ProactiveFinding]:
    """Evaluate one fixed snapshot for the caller's user and hub agent."""
    current = _clock(inputs, now)
    findings: dict[str, ProactiveFinding] = {}
    for evaluate in (
        evaluate_r2,
        evaluate_r3,
        evaluate_r5,
        evaluate_o1,
        evaluate_o2,
        evaluate_o3,
        evaluate_o4,
        evaluate_o5,
    ):
        for finding in evaluate(user_id, hub_agent_id, inputs, now=current):
            key = finding["fingerprint"]
            if key not in findings or (finding["priority"], finding["draft_markdown"]) < (
                findings[key]["priority"],
                findings[key]["draft_markdown"],
            ):
                findings[key] = finding
    return sorted(
        findings.values(),
        key=lambda finding: (finding["priority"], finding["scenario_code"], finding["fingerprint"]),
    )
