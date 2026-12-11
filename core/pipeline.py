"""Orchestrates parser -> dialect -> planner -> emitter over a G-code file."""

from __future__ import annotations

import logging

from .config import (
    MODE_BOX,
    MODE_NONE,
    MODE_OBJECT,
    OVERFLOW_EPSILON_MM3,
    ProcessSummary,
    TowerConfig,
)
from .dialects.base import FlushDialect
from .emitter import (
    InfillTarget,
    emit_objects_infill,
    emit_tower_layer,
    order_targets_nearest,
    restore_absolute_e_block,
)
from .gcode_parser import (
    ObjectFootprint,
    TowerPlacementError,
    auto_place_tower,
    build_footprint,
    find_marked_objects,
    object_infill_volume_mm3,
    parse_gcode,
)
from .planner import plan_layers
from .report import build_report, report_insert_index

_LOG = logging.getLogger("adaptive_purge_tower")

OVERFLOW_WARNING = (
    "Layer {index}: {mm3:.1f} mm3 of flush exceeds tower capacity; "
    "remainder stays in the purge chute"
)
NO_PLACEMENT_WARNING = (
    "Adaptive Purge Tower: no tower placed - {reason}"
)
OBJECT_CAPACITY_WARNING = (
    "Layer {index}: flush object contributes no wall area on this layer; "
    "{mm3:.1f} mm3 stays in the purge chute"
)


def transform_text(
    text: str,
    config: TowerConfig,
    dialect: FlushDialect,
) -> tuple[str, ProcessSummary]:
    """Return modified G-code text plus a summary of the diversion."""
    document = parse_gcode(text, config)
    marked = find_marked_objects(document, config)
    if marked:
        return _transform_object_mode(document, marked, config, dialect)
    return _transform_box_mode(document, text, config, dialect)


def _transform_box_mode(document, text, config, dialect):
    try:
        origin_x, origin_y = auto_place_tower(config, document.bounds)
    except TowerPlacementError as error:
        warning = NO_PLACEMENT_WARNING.format(reason=str(error))
        _LOG.warning("%s", warning)
        summary = ProcessSummary(
            mode=MODE_NONE, placed=False, layer_count=len(document.layers)
        )
        summary.warnings.append(warning)
        demands = dialect.layer_demands(document, config)
        plans = plan_layers(document, demands, config, interior_areas={})
        build_report(document.lines, plans, summary, config)
        return _join_with_report(document.lines, summary), summary
    demands = dialect.layer_demands(document, config)
    plans = plan_layers(document, demands, config)
    lines = list(document.lines)
    summary = ProcessSummary(
        mode=MODE_BOX,
        tower_x=origin_x,
        tower_y=origin_y,
        width=config.width,
        depth=config.depth,
        swap_layers=sum(1 for plan in plans if plan.is_swap),
        layer_count=len(plans),
    )
    for layer in reversed(document.layers):
        plan = plans[layer.index]
        new_layer_lines = _divert_or_copy(
            document, layer, plan, config, dialect
        )
        insert_at = dialect.insertion_index(new_layer_lines)
        previous_z = _z_at_insertion(document, layer, insert_at)
        tower_lines = emit_tower_layer(
            plan, config, origin_x, origin_y, previous_z
        )
        lines[layer.start_line:layer.end_line] = (
            _wrap_for_state(
                document, layer, insert_at, new_layer_lines, tower_lines
            )
        )
        _accumulate(summary, layer.index, plan)
    build_report(document.lines, plans, summary, config)
    return _join_with_report(lines, summary), summary


def _transform_object_mode(document, marked, config, dialect):
    """marked maps ``(object_id, copy_index)`` -> (object name, kind)."""
    flush_ids = {key: name for key, (name, _kind) in marked.items()}
    cap_pcts = {
        key: (
            config.max_infill_pct if kind == "flush"
            else config.max_model_infill_pct
        )
        for key, (_name, kind) in marked.items()
    }
    footprints: dict[int, dict[tuple[int, int], ObjectFootprint]] = {}
    object_areas: dict[int, dict[tuple[int, int], float]] = {}
    for layer in document.layers:
        per_layer: dict[tuple[int, int], ObjectFootprint] = {}
        for key in flush_ids:
            footprint = build_footprint(document, layer, key, config)
            if footprint is not None:
                per_layer[key] = footprint
        footprints[layer.index] = per_layer
        object_areas[layer.index] = {
            key: footprint.interior_area()
            for key, footprint in per_layer.items()
        }
    layer_heights = {
        layer.index: layer.layer_height or config.layer_height
        for layer in document.layers
    }
    object_capacities: dict[int, dict[tuple[int, int], float]] = {}
    for layer in document.layers:
        layer_height = layer_heights[layer.index]
        object_capacities[layer.index] = {
            key: max(
                0.0,
                area * layer_height * (cap_pcts[key] / 100.0)
                - object_infill_volume_mm3(document, layer, key, config),
            )
            for key, area in object_areas[layer.index].items()
        }
    demands = dialect.layer_demands(document, config)
    plans = plan_layers(
        document, demands, config,
        object_areas=object_areas, object_names=flush_ids,
        object_capacities=object_capacities,
    )
    lines = list(document.lines)
    object_names = sorted(set(flush_ids.values()))
    summary = ProcessSummary(
        mode=MODE_OBJECT,
        object_name=", ".join(object_names),
        swap_layers=sum(1 for plan in plans if plan.is_swap),
        layer_count=len(plans),
    )
    for layer in reversed(document.layers):
        plan = plans[layer.index]
        layer_footprints = footprints.get(layer.index, {})
        new_layer_lines = _divert_or_copy(
            document, layer, plan, config, dialect
        )
        allocations = plan.allocations or []
        targets = [
            InfillTarget(
                object_key=allocation.object_key,
                object_name=allocation.object_name,
                footprint=layer_footprints[allocation.object_key],
                diverted_mm3=allocation.diverted_mm3,
                density_pct=allocation.density_pct,
            )
            for allocation in allocations
            if allocation.object_key in layer_footprints
            and allocation.diverted_mm3 > 0.0
        ]
        if plan.is_swap and targets:
            insert_at = dialect.insertion_index(new_layer_lines)
            previous_z = _z_at_insertion(document, layer, insert_at)
            anchor = document.state_at(
                min(layer.start_line + insert_at,
                    len(document.states) - 1)
            )
            ordered = order_targets_nearest(targets, anchor.x, anchor.y)
            infill_lines = emit_objects_infill(
                plan, config, ordered, previous_z
            )
            lines[layer.start_line:layer.end_line] = (
                _wrap_for_state(
                    document, layer, insert_at, new_layer_lines,
                    infill_lines,
                )
            )
        else:
            lines[layer.start_line:layer.end_line] = new_layer_lines
        _accumulate(summary, layer.index, plan)
        for allocation in allocations:
            kind = marked.get(allocation.object_key, ("", "?"))[1]
            label = (
                f"{allocation.object_name} "
                f"id:{allocation.object_key[0]} "
                f"copy:{allocation.object_key[1]} [{kind}]"
            )
            summary.per_object_mm3[label] = (
                summary.per_object_mm3.get(label, 0.0)
                + allocation.diverted_mm3
            )
            summary.per_object_capacity_mm3[label] = (
                summary.per_object_capacity_mm3.get(label, 0.0)
                + allocation.capacity_mm3
            )
        if plan.is_swap and not targets and plan.demand_mm3 > 0.0:
            summary.warnings.append(
                OBJECT_CAPACITY_WARNING.format(
                    index=layer.index, mm3=plan.demand_mm3
                )
            )
    build_report(document.lines, plans, summary, config)
    return _join_with_report(lines, summary), summary


def _join_with_report(lines, summary) -> str:
    lines = list(lines)
    lines[report_insert_index(lines):report_insert_index(lines)] = (
        summary.report_lines
    )
    return "\n".join(lines) + "\n"


def _divert_or_copy(document, layer, plan, config, dialect):
    if plan.is_swap and plan.diverted_mm3 > 0.0:
        new_layer_lines, actual_mm3 = dialect.divert_flush(
            document, layer, plan.diverted_mm3, config
        )
        leftover = plan.demand_mm3 - actual_mm3
        plan.overflow_mm3 = (
            leftover if leftover >= OVERFLOW_EPSILON_MM3 else 0.0
        )
        plan.diverted_mm3 = actual_mm3
        return new_layer_lines
    return list(document.lines[layer.start_line:layer.end_line])


def _z_at_insertion(document, layer, insert_at) -> float | None:
    """Nozzle Z in effect at the point the tower block is inserted."""
    anchor_index = min(
        layer.start_line + insert_at, len(document.states) - 1
    )
    return document.state_at(anchor_index).z


def _wrap_for_state(document, layer, insert_at, new_layer_lines, block):
    anchor_index = min(
        layer.start_line + insert_at, len(document.states) - 1
    )
    if document.state_at(anchor_index).absolute:
        resume_e = document.state_at(anchor_index).abs_e
        block = restore_absolute_e_block(block, resume_e)
    return (
        new_layer_lines[:insert_at]
        + block
        + new_layer_lines[insert_at:]
    )


def _accumulate(summary, layer_index, plan) -> None:
    summary.total_diverted_mm3 += plan.diverted_mm3
    if plan.overflow_mm3 > 0.0:
        summary.total_overflow_mm3 += plan.overflow_mm3
        summary.warnings.append(
            OVERFLOW_WARNING.format(index=layer_index, mm3=plan.overflow_mm3)
        )
