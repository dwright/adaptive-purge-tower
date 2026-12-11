"""Waste accounting report and extra-object sizing recommendation."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

from .config import OVERFLOW_EPSILON_MM3, ProcessSummary, TowerConfig
from .planner import LayerPlan

REPORT_TITLE = "; ===== Adaptive Purge Tower report ====="
REPORT_FOOTER = "; ===== end report ====="
FILAMENT_DENSITY_RE = re.compile(r";\s*filament_density\s*[:=]\s*([\d.,]+)")
HEADER_END_MARKER = "; HEADER_BLOCK_END"
COMMENT_PREFIX = "; "
HEIGHT_STEP_MM = 5.0
TOP_OVERFLOW_SHOWN = 5
DOMINANT_LAYER_SHARE = 0.5
COVERAGE_TARGETS_PCT = (50.0, 80.0, 95.0, 100.0)
BEST_VALUE_MIN_PCT = 80.0
AREA_SEARCH_STEPS = 60
MM3_PER_CM3 = 1000.0
NO_OBJECT_TEXT = "no additional object needed - all flush is absorbed"


@dataclass
class RecommendationOption:
    """One 'add another (flush) object' tradeoff for the report."""

    coverage_pct: float
    side_mm: float
    height_mm: float
    interior_area_mm2: float
    removed_mm3: float
    overall_removed_pct: float
    best_value: bool = False


def parse_filament_density(lines: list[str]) -> float | None:
    """First ``; filament_density`` value (g/cm3) from the header."""
    for line in lines:
        match = FILAMENT_DENSITY_RE.match(line.strip())
        if match:
            first = match.group(1).split(",")[0]
            try:
                return float(first)
            except ValueError:
                return None
    return None


def _covered_mm3(
    interior_area: float, plans: list[LayerPlan], v_factor: float
) -> float:
    return sum(
        min(
            plan.overflow_mm3,
            interior_area * plan.layer_height * v_factor,
        )
        for plan in plans
    )


def _object_side(interior_area: float, config: TowerConfig) -> float:
    """Square footprint side holding ``interior_area`` plus its walls."""
    return (
        math.sqrt(interior_area)
        + 2.0 * config.wall_count * config.line_width
    )


def recommendation_options(
    plans: list[LayerPlan], config: TowerConfig
) -> list[RecommendationOption]:
    """Sizing options covering 50/80/95/100% of the remaining overflow.

    Coverage of an object with ``interior_area`` on a layer is
    ``min(overflow_i, area*lh_i*max_pct/100)``; the object is assumed to
    span every layer up to the highest layer that has overflow.
    """
    overflow_layers = [
        plan for plan in plans
        if plan.overflow_mm3 >= OVERFLOW_EPSILON_MM3
    ]
    total_overflow = sum(plan.overflow_mm3 for plan in overflow_layers)
    total_demand = sum(plan.demand_mm3 for plan in plans)
    total_diverted = sum(plan.diverted_mm3 for plan in plans)
    if not overflow_layers or total_overflow <= 0.0:
        return []
    v_factor = config.max_infill_pct / 100.0
    full_area = max(
        plan.overflow_mm3 / (plan.layer_height * v_factor)
        for plan in overflow_layers
        if plan.layer_height > 0.0
    )
    height = max(plan.z_height for plan in overflow_layers)
    height = math.ceil(height / HEIGHT_STEP_MM) * HEIGHT_STEP_MM
    options: list[RecommendationOption] = []
    for coverage in COVERAGE_TARGETS_PCT:
        if coverage >= 100.0:
            area = full_area
        else:
            target = total_overflow * coverage / 100.0
            low, high = 0.0, full_area
            for _ in range(AREA_SEARCH_STEPS):
                mid = (low + high) / 2.0
                if _covered_mm3(mid, plans, v_factor) >= target:
                    high = mid
                else:
                    low = mid
            area = high
        removed = _covered_mm3(area, plans, v_factor)
        overall = (
            (total_diverted + removed) / total_demand * 100.0
            if total_demand > 0.0
            else 0.0
        )
        options.append(
            RecommendationOption(
                coverage_pct=coverage,
                side_mm=_object_side(area, config),
                height_mm=height,
                interior_area_mm2=area,
                removed_mm3=removed,
                overall_removed_pct=overall,
            )
        )
    deduped: dict[int, RecommendationOption] = {}
    for option in options:
        deduped[round(option.side_mm)] = option
    options = sorted(deduped.values(), key=lambda opt: opt.coverage_pct)
    viable = [
        option for option in options
        if option.coverage_pct >= BEST_VALUE_MIN_PCT
    ]
    if viable:
        best = min(viable, key=lambda opt: opt.side_mm)
        best.best_value = True
    return options


def _dominant_layer(
    plans: list[LayerPlan], total_overflow: float
) -> LayerPlan | None:
    """Top overflow layer when it alone holds most of the waste."""
    overflow_layers = [
        plan for plan in plans
        if plan.overflow_mm3 >= OVERFLOW_EPSILON_MM3
    ]
    if not overflow_layers or total_overflow <= 0.0:
        return None
    top = max(overflow_layers, key=lambda plan: plan.overflow_mm3)
    if top.overflow_mm3 / total_overflow > DOMINANT_LAYER_SHARE:
        return top
    return None


def _overflow_detail_lines(
    plans: list[LayerPlan], total_overflow: float
) -> list[str]:
    overflow_layers = sorted(
        (
            plan for plan in plans
            if plan.overflow_mm3 >= OVERFLOW_EPSILON_MM3
        ),
        key=lambda plan: plan.overflow_mm3,
        reverse=True,
    )
    lines = [
        f"{COMMENT_PREFIX}overflow layers:       {len(overflow_layers)}"
    ]
    for plan in overflow_layers[:TOP_OVERFLOW_SHOWN]:
        capacity = plan.demand_mm3 - plan.overflow_mm3
        lines.append(
            f"{COMMENT_PREFIX}  Z={plan.z_height:.2f}: "
            f"demand {plan.demand_mm3:.1f} mm3, "
            f"capacity {capacity:.1f} mm3, "
            f"short {plan.overflow_mm3:.1f} mm3"
        )
    dominant = _dominant_layer(plans, total_overflow)
    if dominant is not None:
        share = dominant.overflow_mm3 / total_overflow * 100.0
        lines.append(
            f"{COMMENT_PREFIX}note: {share:.0f}% of the remaining "
            f"waste is on Z={dominant.z_height:.2f}; extra capacity "
            "sized for that layer only helps there"
        )
    return lines


def _recommendation_lines(
    options: list[RecommendationOption],
    total_overflow: float,
    marker: str,
    dominant: LayerPlan | None,
) -> list[str]:
    if not options:
        return [f"{COMMENT_PREFIX}recommendation:      {NO_OBJECT_TEXT}"]
    driver = ""
    if dominant is not None:
        driver = (
            f"; sizes driven by the shortfall on "
            f"Z={dominant.z_height:.2f}"
        )
    lines = [
        f"{COMMENT_PREFIX}recommendation (remaining chute waste "
        f"{total_overflow:.0f} mm3{driver}; object name must contain "
        f"'{marker}'):"
    ]
    for option in options:
        tag = " [best value]" if option.best_value else ""
        lines.append(
            f"{COMMENT_PREFIX}  +1 object {option.side_mm:.0f} x "
            f"{option.side_mm:.0f} x {option.height_mm:.0f} mm -> "
            f"removes ~{option.coverage_pct:.0f}% of remaining "
            f"(overall {option.overall_removed_pct:.1f}% removed){tag}"
        )
    return lines


def _recommendation_summary(options: list[RecommendationOption]) -> str:
    if not options:
        return NO_OBJECT_TEXT
    best = next(
        (option for option in options if option.best_value),
        options[-1],
    )
    return (
        f"+1 object {best.side_mm:.0f} x {best.side_mm:.0f} x "
        f"{best.height_mm:.0f} mm removes ~{best.coverage_pct:.0f}% of "
        f"remaining chute waste; more options in the G-code report"
    )


def build_report(
    lines: list[str],
    plans: list[LayerPlan],
    summary: ProcessSummary,
    config: TowerConfig,
) -> ProcessSummary:
    """Fill summary accounting fields and produce ``; `` report lines."""
    total_demand = sum(plan.demand_mm3 for plan in plans)
    total_diverted = sum(plan.diverted_mm3 for plan in plans)
    total_overflow = sum(
        plan.overflow_mm3
        for plan in plans
        if plan.overflow_mm3 >= OVERFLOW_EPSILON_MM3
    )
    swap_layers = sum(1 for plan in plans if plan.is_swap)
    overflow_layers = sum(
        1 for plan in plans if plan.overflow_mm3 >= OVERFLOW_EPSILON_MM3
    )
    pct_removed = (
        total_diverted / total_demand * 100.0 if total_demand > 0.0 else 0.0
    )
    density_g_cm3 = parse_filament_density(lines)
    demand_text = f"{total_demand:.1f} mm3"
    diverted_text = f"{total_diverted:.1f} mm3"
    if density_g_cm3 is not None:
        demand_text += (
            f" (~{total_demand / MM3_PER_CM3 * density_g_cm3:.1f}"
            " g filament)"
        )
        diverted_text += (
            f" (~{total_diverted / MM3_PER_CM3 * density_g_cm3:.1f}"
            " g filament)"
        )
    options = recommendation_options(plans, config)
    report = [
        REPORT_TITLE,
        f"{COMMENT_PREFIX}flush demand:        {demand_text}",
        f"{COMMENT_PREFIX}diverted:            {diverted_text}",
        f"{COMMENT_PREFIX}remaining in chute:  {total_overflow:.1f} mm3",
        f"{COMMENT_PREFIX}chute waste removed: {pct_removed:.1f}%",
        f"{COMMENT_PREFIX}swap layers:         {swap_layers} "
        f"({overflow_layers} with chute overflow)",
    ]
    report.extend(_overflow_detail_lines(plans, total_overflow))
    if summary.per_object_mm3:
        for name, mm3 in summary.per_object_mm3.items():
            capacity = summary.per_object_capacity_mm3.get(name, 0.0)
            avg_pct = (
                mm3 / capacity * 100.0 if capacity > 0.0 else 0.0
            )
            report.append(
                f"{COMMENT_PREFIX}{name}: {mm3:.1f} mm3 absorbed "
                f"(avg {avg_pct:.0f}% of capacity)"
            )
    report.extend(
        _recommendation_lines(
            options,
            total_overflow,
            config.flush_object_marker,
            _dominant_layer(plans, total_overflow),
        )
    )
    report.append(REPORT_FOOTER)
    summary.total_demand_mm3 = total_demand
    summary.swap_layers = swap_layers
    summary.overflow_layers = overflow_layers
    summary.recommendation_options = options
    summary.recommendation = _recommendation_summary(options)
    summary.report_lines = report
    return summary


def report_insert_index(lines: list[str]) -> int:
    """Where to splice the report: after the header block, else line 1."""
    for index, line in enumerate(lines):
        if line.strip() == HEADER_END_MARKER:
            return index + 1
    return 1 if lines else 0
