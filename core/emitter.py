"""Perimeter + alternating rectilinear infill G-code generator."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

from .config import TowerConfig
from .geometry import region_bounds, scanline_intervals
from .gcode_parser import ObjectFootprint
from .planner import LayerPlan

FEATURE_COMMENT = "; FEATURE: Adaptive Purge Tower"
END_COMMENT = "; END Adaptive Purge Tower"
OUTER_WALL_TYPE = "; TYPE:Outer wall"
SPARSE_INFILL_TYPE = "; TYPE:Sparse infill"
E_WORD_RE = re.compile(r"E(-?\d*\.?\d+)")
XY_PLACEHOLDER = 0.5
MM_PER_MINUTE = 60.0


def _segment_e(length_mm: float, config: TowerConfig, layer_height: float) -> float:
    return (
        length_mm * config.line_width * layer_height
    ) / config.filament_area_mm2


def _z_needs_descend(
    previous_z: float | None, layer_z: float
) -> bool:
    """Descend unless the nozzle is known to already be at layer Z."""
    return previous_z is None or abs(previous_z - layer_z) > 1e-9


def _z_needs_restore(
    previous_z: float | None, layer_z: float
) -> bool:
    return previous_z is not None and abs(previous_z - layer_z) > 1e-9


def emit_tower_layer(
    plan: LayerPlan,
    config: TowerConfig,
    origin_x: float,
    origin_y: float,
    previous_z: float | None = None,
) -> list[str]:
    """Emit one tower layer (M83-relative extrusion) as G-code lines.

    ``previous_z`` is the nozzle height at the insertion point; when it
    differs from the layer Z (e.g. the toolchange macro lifted the head),
    the block descends before extruding and restores it on exit.
    """
    layer_height = plan.layer_height
    feedrate = config.capped_feedrate_mm_min(layer_height)
    travel_feed = config.travel_speed * MM_PER_MINUTE
    retract_feed = config.retract_speed * MM_PER_MINUTE
    lines = [FEATURE_COMMENT]
    lines.append(f"G1 E-{config.retract_length:.3f} F{retract_feed:.0f}")
    if config.z_hop > 0.0:
        lines.append(f"G1 Z{plan.z_height + config.z_hop:.3f} F{travel_feed:.0f}")
    first_x = origin_x + config.line_width * XY_PLACEHOLDER
    first_y = origin_y + config.line_width * XY_PLACEHOLDER
    lines.append(f"G1 X{first_x:.3f} Y{first_y:.3f} F{travel_feed:.0f}")
    if config.z_hop > 0.0:
        lines.append(f"G1 Z{plan.z_height:.3f} F{travel_feed:.0f}")
    elif _z_needs_descend(previous_z, plan.z_height):
        lines.append(f"G1 Z{plan.z_height:.3f} F{travel_feed:.0f}")
    lines.append(f"G1 E{config.retract_length:.3f} F{retract_feed:.0f}")
    lines.extend(
        _emit_walls(plan, config, origin_x, origin_y, feedrate, travel_feed)
    )
    lines.extend(
        _emit_infill(plan, config, origin_x, origin_y, feedrate, travel_feed)
    )
    lines.append(f"G1 E-{config.retract_length:.3f} F{retract_feed:.0f}")
    if _z_needs_restore(previous_z, plan.z_height):
        lines.append(f"G1 Z{previous_z:.3f} F{travel_feed:.0f}")
    lines.append(END_COMMENT)
    return lines


def _emit_walls(
    plan: LayerPlan,
    config: TowerConfig,
    origin_x: float,
    origin_y: float,
    feedrate: float,
    travel_feed: float,
) -> list[str]:
    lines = [OUTER_WALL_TYPE]
    for wall_index in range(config.wall_count):
        inset = config.line_width * (wall_index + XY_PLACEHOLDER)
        min_x = origin_x + inset
        min_y = origin_y + inset
        max_x = origin_x + config.width - inset
        max_y = origin_y + config.depth - inset
        corners = [
            (min_x, min_y),
            (max_x, min_y),
            (max_x, max_y),
            (min_x, max_y),
            (min_x, min_y),
        ]
        start_x, start_y = corners[0]
        lines.append(f"G1 X{start_x:.3f} Y{start_y:.3f} F{travel_feed:.0f}")
        prev_x, prev_y = start_x, start_y
        for corner_x, corner_y in corners[1:]:
            length = abs(corner_x - prev_x) + abs(corner_y - prev_y)
            delta_e = _segment_e(length, config, plan.layer_height)
            lines.append(
                f"G1 X{corner_x:.3f} Y{corner_y:.3f} "
                f"E{delta_e:.5f} F{feedrate:.0f}"
            )
            prev_x, prev_y = corner_x, corner_y
    return lines


def _emit_infill(
    plan: LayerPlan,
    config: TowerConfig,
    origin_x: float,
    origin_y: float,
    feedrate: float,
    travel_feed: float,
) -> list[str]:
    lines = [SPARSE_INFILL_TYPE]
    density = plan.target_density_pct / 100.0
    spacing = config.line_width / density
    inner_inset = config.wall_count * config.line_width
    min_x = origin_x + inner_inset
    max_x = origin_x + config.width - inner_inset
    min_y = origin_y + inner_inset
    max_y = origin_y + config.depth - inner_inset
    horizontal = plan.layer_index % 2 == 0
    if horizontal:
        axis_min, axis_max = min_y, max_y
        span = max_x - min_x
    else:
        axis_min, axis_max = min_x, max_x
        span = max_y - min_y
    cross_length = axis_max - axis_min
    if span <= 0.0 or cross_length <= 0.0:
        return lines
    reverse = False
    position = axis_min + (spacing * XY_PLACEHOLDER)
    while position <= axis_max:
        if horizontal:
            line_start = (min_x, position) if not reverse else (max_x, position)
            line_end = (max_x, position) if not reverse else (min_x, position)
        else:
            line_start = (position, min_y) if not reverse else (position, max_y)
            line_end = (position, max_y) if not reverse else (position, min_y)
        delta_e = _segment_e(span, config, plan.layer_height)
        lines.append(
            f"G1 X{line_start[0]:.3f} Y{line_start[1]:.3f} F{travel_feed:.0f}"
        )
        lines.append(
            f"G1 X{line_end[0]:.3f} Y{line_end[1]:.3f} "
            f"E{delta_e:.5f} F{feedrate:.0f}"
        )
        reverse = not reverse
        position += spacing
    return lines


@dataclass
class InfillTarget:
    """One object's share of a layer's diverted flush."""

    object_key: tuple[int, int]
    object_name: str
    footprint: ObjectFootprint
    diverted_mm3: float
    density_pct: float


def _footprint_centroid(footprint: ObjectFootprint) -> tuple[float, float]:
    min_x, min_y, max_x, max_y = region_bounds(footprint.loops)
    return (min_x + max_x) / 2.0, (min_y + max_y) / 2.0


def order_targets_nearest(
    targets: list[InfillTarget],
    start_x: float | None,
    start_y: float | None,
) -> list[InfillTarget]:
    """Greedy nearest-neighbour ordering by footprint centroid."""
    remaining = list(targets)
    ordered: list[InfillTarget] = []
    if start_x is None or start_y is None:
        start_x, start_y = _footprint_centroid(remaining[0].footprint)
    position = (start_x, start_y)
    while remaining:
        nearest = min(
            remaining,
            key=lambda target: math.hypot(
                position[0] - _footprint_centroid(target.footprint)[0],
                position[1] - _footprint_centroid(target.footprint)[1],
            ),
        )
        ordered.append(nearest)
        remaining.remove(nearest)
        position = _footprint_centroid(nearest.footprint)
    return ordered


def _object_scanline_segments(
    footprint: ObjectFootprint,
    density_pct: float,
    layer_index: int,
    config: TowerConfig,
) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    density = density_pct / 100.0
    spacing = config.line_width / density
    min_x, min_y, max_x, max_y = region_bounds(footprint.loops)
    horizontal = layer_index % 2 == 0
    axis_min, axis_max = (min_y, max_y) if horizontal else (min_x, max_x)
    position = axis_min + (spacing * XY_PLACEHOLDER)
    reverse = False
    segments: list[tuple[tuple[float, float], tuple[float, float]]] = []
    while position <= axis_max:
        intervals = scanline_intervals(
            footprint.loops, position, horizontal
        )
        if reverse:
            intervals = intervals[::-1]
        for interval_start, interval_end in intervals:
            if interval_end - interval_start <= 0.0:
                continue
            if horizontal:
                segments.append(
                    ((interval_start, position), (interval_end, position))
                )
            else:
                segments.append(
                    ((position, interval_start), (position, interval_end))
                )
        reverse = not reverse
        position += spacing
    return segments


def emit_objects_infill(
    plan: LayerPlan,
    config: TowerConfig,
    targets: list[InfillTarget],
    previous_z: float | None = None,
) -> list[str]:
    """One infill block covering every allocated flush object.

    Each object gets its own retract / travel / descend / extrude /
    retract sequence; the lifted Z from the toolchange macro is restored
    once at the end.
    """
    layer_height = plan.layer_height
    feedrate = config.capped_feedrate_mm_min(layer_height)
    travel_feed = config.travel_speed * MM_PER_MINUTE
    retract_feed = config.retract_speed * MM_PER_MINUTE
    lines = [FEATURE_COMMENT, SPARSE_INFILL_TYPE]
    if config.z_hop > 0.0:
        lines.append(
            f"G1 Z{plan.z_height + config.z_hop:.3f} F{travel_feed:.0f}"
        )
    descended = False
    for target in targets:
        segments = _object_scanline_segments(
            target.footprint, target.density_pct, plan.layer_index, config
        )
        if not segments:
            continue
        nominal_e = sum(
            _segment_e(
                abs(end[0] - start[0]) + abs(end[1] - start[1]),
                config, layer_height,
            )
            for start, end in segments
        )
        e_scale = (
            config.mm3_to_e(target.diverted_mm3) / nominal_e
            if nominal_e > 0.0 else 0.0
        )
        lines.append(f"G1 E-{config.retract_length:.3f} F{retract_feed:.0f}")
        first_x, first_y = segments[0][0]
        lines.append(f"G1 X{first_x:.3f} Y{first_y:.3f} F{travel_feed:.0f}")
        if not descended:
            if config.z_hop > 0.0 or _z_needs_descend(
                previous_z, plan.z_height
            ):
                lines.append(
                    f"G1 Z{plan.z_height:.3f} F{travel_feed:.0f}"
                )
            descended = True
        lines.append(
            f"G1 E{config.retract_length:.3f} F{retract_feed:.0f}"
        )
        last_xy: tuple[float, float] | None = segments[0][0]
        for start, end in segments:
            span = abs(end[0] - start[0]) + abs(end[1] - start[1])
            delta_e = _segment_e(span, config, layer_height) * e_scale
            if start != last_xy:
                lines.append(
                    f"G1 X{start[0]:.3f} Y{start[1]:.3f} "
                    f"F{travel_feed:.0f}"
                )
            lines.append(
                f"G1 X{end[0]:.3f} Y{end[1]:.3f} "
                f"E{delta_e:.5f} F{feedrate:.0f}"
            )
            last_xy = end
    lines.append(f"G1 E-{config.retract_length:.3f} F{retract_feed:.0f}")
    if _z_needs_restore(previous_z, plan.z_height):
        lines.append(f"G1 Z{previous_z:.3f} F{travel_feed:.0f}")
    lines.append(END_COMMENT)
    return lines


def emit_object_infill(
    plan: LayerPlan,
    config: TowerConfig,
    footprint: ObjectFootprint,
    previous_z: float | None = None,
) -> list[str]:
    """Single-object infill; kept for callers/tests with one target."""
    target = InfillTarget(
        object_key=footprint.object_keys[0],
        object_name="",
        footprint=footprint,
        diverted_mm3=plan.diverted_mm3,
        density_pct=plan.target_density_pct,
    )
    return emit_objects_infill(plan, config, [target], previous_z)


def restore_absolute_e_block(
    tower_lines: list[str],
    resume_abs_e: float,
) -> list[str]:
    """Wrap an M83 tower block for insertion into an M82-absolute file."""
    return (
        ["M83"]
        + tower_lines
        + ["M82", f"G92 E{resume_abs_e:.5f}"]
    )


def sum_extrusion_e(lines: list[str]) -> float:
    """Net extrusion (retract/unretract cancel out) in G-code lines."""
    total = 0.0
    for line in lines:
        if line.startswith("G92"):
            continue
        match = E_WORD_RE.search(line)
        if match:
            total += float(match.group(1))
    return total
