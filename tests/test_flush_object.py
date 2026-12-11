"""Tests for the named "(flush)" object tower mode."""

from __future__ import annotations

import math
import re
from pathlib import Path

import pytest

from core.config import TowerConfig, MODE_BOX, MODE_NONE, MODE_OBJECT
from core.dialects.bambu_ams import BambuAMSDialect
from core.emitter import emit_object_infill, sum_extrusion_e
from core.gcode_parser import (
    WALL_FEATURES,
    build_footprint,
    find_flush_objects,
    parse_gcode,
)
from core.geometry import point_in_region
from core.pipeline import transform_text
from core.planner import LayerPlan, plan_layers

_WALL_FEATURE_NAMES = ("Outer wall", "Inner wall", "Overhang wall")


def _clear_object_infill(text: str) -> str:
    """Remove the marked object's own non-wall extrusions so it has
    spare interior capacity (a real object's skin/sparse infill would
    otherwise consume it)."""
    out: list[str] = []
    in_object = False
    feature: str | None = None
    for line in text.split("\n"):
        if line.startswith("; printing object") and "(flush)" in line:
            in_object = True
        elif line.startswith("; stop printing object") and "(flush)" in line:
            in_object = False
        elif line.startswith("; FEATURE:"):
            feature = line.split(":", 1)[1].strip()
        if (
            in_object
            and feature is not None
            and feature not in _WALL_FEATURE_NAMES
            and line.startswith(("G0", "G1"))
            and " E" in line
        ):
            continue
        out.append(line)
    return "\n".join(out)


FIXTURE_PATH = (
    Path(__file__).parent / "fixtures" / "a1_flush_object.gcode"
)
TRAVEL_FEED = "F18000"
SEGMENT_E = 0.5
AREA_TOLERANCE_PCT = 5.0


def _square_lines(
    min_x: float, min_y: float, max_x: float, max_y: float
) -> list[str]:
    corners = [
        (min_x, min_y),
        (max_x, min_y),
        (max_x, max_y),
        (min_x, max_y),
        (min_x, min_y),
    ]
    lines = [f"G1 X{corners[0][0]} Y{corners[0][1]} {TRAVEL_FEED}"]
    for corner_x, corner_y in corners[1:]:
        lines.append(
            f"G1 X{corner_x} Y{corner_y} E{SEGMENT_E} F2000"
        )
    return lines


def _object_gcode(
    wall_groups: list[tuple[str, list[str]]],
    object_name: str = "Cube (flush)",
    extra_layers: int = 0,
) -> str:
    lines = [
        "M83",
        "; CHANGE_LAYER",
        "; Z_HEIGHT:0.2",
        "; LAYER_HEIGHT:0.2",
        "; printing object %s id:0 copy 0" % object_name,
    ]
    for feature_name, wall_lines in wall_groups:
        lines.append(f"; FEATURE: {feature_name}")
        lines.extend(wall_lines)
    lines.append("; stop printing object %s id:0 copy 0" % object_name)
    for _ in range(extra_layers):
        lines.extend(
            ["; CHANGE_LAYER", "; Z_HEIGHT:0.4", "; LAYER_HEIGHT:0.2"]
        )
    return "\n".join(lines) + "\n"


def _footprint_for(text: str):
    config = TowerConfig()
    document = parse_gcode(text, config)
    flush_ids = find_flush_objects(document, config.flush_object_marker)
    assert flush_ids == {(0, 0): "Cube (flush)"}
    return build_footprint(
        document, document.layers[0], (0, 0), config
    )


def test_footprint_cube_two_walls():
    config = TowerConfig()
    gap = config.line_width
    text = _object_gcode([
        ("Inner wall", _square_lines(10.0 + gap, 10.0 + gap, 30.0 - gap, 30.0 - gap)),
        ("Outer wall", _square_lines(10.0, 10.0, 30.0, 30.0)),
    ])
    footprint = _footprint_for(text)
    assert footprint is not None
    assert len(footprint.loops) == 1
    inner_side = (30.0 - gap) - (10.0 + gap) - config.line_width
    expected_area = inner_side * inner_side
    assert math.isclose(
        footprint.interior_area(),
        expected_area,
        rel_tol=AREA_TOLERANCE_PCT / 100.0,
    )
    assert footprint.contains(20.0, 20.0)
    assert not footprint.contains(10.2, 10.2)
    assert not footprint.contains(5.0, 5.0)


def test_footprint_ring_excludes_hole():
    config = TowerConfig()
    gap = config.line_width
    text = _object_gcode([
        ("Outer wall", _square_lines(0.0, 0.0, 40.0, 40.0)),
        ("Inner wall", _square_lines(gap, gap, 40.0 - gap, 40.0 - gap)),
        ("Inner wall", _square_lines(15.0, 15.0, 25.0, 25.0)),
        ("Outer wall", _square_lines(15.0 - gap, 15.0 - gap, 25.0 + gap, 25.0 + gap)),
    ])
    footprint = _footprint_for(text)
    assert footprint is not None
    assert footprint.contains(5.0, 20.0)
    assert not footprint.contains(20.0, 20.0)


def test_footprint_three_wall_cube_uses_innermost():
    config = TowerConfig()
    gap = config.line_width
    text = _object_gcode([
        ("Outer wall", _square_lines(10.0, 10.0, 30.0, 30.0)),
        ("Inner wall", _square_lines(10.0 + gap, 10.0 + gap, 30.0 - gap, 30.0 - gap)),
        ("Inner wall", _square_lines(10.0 + 2 * gap, 10.0 + 2 * gap, 30.0 - 2 * gap, 30.0 - 2 * gap)),
    ])
    footprint = _footprint_for(text)
    assert footprint is not None
    assert len(footprint.loops) == 1
    inner_side = (30.0 - 2 * gap) - (10.0 + 2 * gap) - config.line_width
    expected_area = inner_side * inner_side
    assert math.isclose(
        footprint.interior_area(),
        expected_area,
        rel_tol=AREA_TOLERANCE_PCT / 100.0,
    )
    assert not footprint.contains(10.0 + gap, 20.0)


def test_footprint_absent_on_layer_without_walls():
    config = TowerConfig()
    text = _object_gcode(
        [("Outer wall", _square_lines(10.0, 10.0, 30.0, 30.0)),
         ("Inner wall", _square_lines(10.45, 10.45, 29.55, 29.55))],
        extra_layers=1,
    )
    document = parse_gcode(text, config)
    assert len(document.layers) == 2
    footprint = build_footprint(
        document, document.layers[1], (0, 0), config
    )
    assert footprint is None


def test_planner_capacity_from_interior_area():
    config = TowerConfig(layer_height=0.2)
    text = _object_gcode(
        [("Outer wall", _square_lines(10.0, 10.0, 30.0, 30.0)),
         ("Inner wall", _square_lines(10.45, 10.45, 29.55, 29.55))],
        extra_layers=1,
    )
    document = parse_gcode(text, config)
    footprint = build_footprint(
        document, document.layers[0], (0, 0), config
    )
    area = footprint.interior_area()
    areas = {0: area, 1: 0.0}
    plans = plan_layers(
        document, {0: 50.0, 1: 50.0}, config, areas
    )
    capacity = area * 0.2 * (config.max_infill_pct / 100.0)
    assert math.isclose(plans[0].diverted_mm3, min(50.0, capacity))
    assert plans[1].diverted_mm3 == 0.0
    assert plans[1].overflow_mm3 == 50.0


def test_emit_object_infill_volume_and_containment():
    config = TowerConfig(layer_height=0.2)
    text = _object_gcode([
        ("Outer wall", _square_lines(0.0, 0.0, 40.0, 40.0)),
        ("Inner wall", _square_lines(0.45, 0.45, 39.55, 39.55)),
    ])
    footprint = _footprint_for(text)
    area = footprint.interior_area()
    layer_height = 0.2
    diverted = 40.0
    density = diverted / (area * layer_height) * 100.0
    plan = LayerPlan(
        layer_index=0,
        z_height=0.2,
        layer_height=layer_height,
        is_swap=True,
        demand_mm3=diverted,
        diverted_mm3=diverted,
        overflow_mm3=0.0,
        target_density_pct=density,
    )
    lines = emit_object_infill(plan, config, footprint)
    emitted_mm3 = sum_extrusion_e(lines) * config.filament_area_mm2
    expected_mm3 = diverted - config.e_to_mm3(config.retract_length)
    assert math.isclose(emitted_mm3, expected_mm3, rel_tol=0.01)
    xy_re = re.compile(r"^G1 X(-?[\d.]+) Y(-?[\d.]+)")
    for line in lines:
        match = xy_re.match(line)
        if not match:
            continue
        point_x, point_y = float(match.group(1)), float(match.group(2))
        assert point_in_region(
            point_x, point_y, footprint.loops
        ) or _near_region(point_x, point_y, footprint)


def _near_region(point_x, point_y, footprint) -> bool:
    """Boundary endpoints: even-odd ray casting is ambiguous on edges,
    so accept points within half a line width outside the region."""
    for loop in footprint.loops:
        for index in range(len(loop)):
            ax, ay = loop[index]
            bx, by = loop[(index + 1) % len(loop)]
            dx, dy = bx - ax, by - ay
            length_sq = dx * dx + dy * dy
            if length_sq == 0.0:
                continue
            t = max(0.0, min(1.0, (
                (point_x - ax) * dx + (point_y - ay) * dy
            ) / length_sq))
            if math.hypot(
                point_x - (ax + t * dx), point_y - (ay + t * dy)
            ) <= 0.5:
                return True
    return False


def test_object_mode_end_to_end():
    config = TowerConfig()
    text = _clear_object_infill(FIXTURE_PATH.read_text())
    new_text, summary = transform_text(text, config, BambuAMSDialect())
    assert summary.mode == MODE_OBJECT
    assert summary.placed
    assert summary.object_name == "Cube (flush)"
    assert summary.total_diverted_mm3 > 0.0
    assert new_text.count("M620") == text.count("M620")
    assert new_text.count("M621") == text.count("M621")
    cut_lines = [l for l in text.split("\n") if "M620.1" in l or "M620.2" in l]
    for line in cut_lines:
        assert line in new_text
    assert "; FEATURE: Adaptive Purge Tower" in new_text


def test_fallback_to_box_without_marker():
    config = TowerConfig()
    text = FIXTURE_PATH.read_text().replace("(flush)", "")
    new_text, summary = transform_text(text, config, BambuAMSDialect())
    assert summary.mode == MODE_BOX
    assert summary.placed


def test_no_space_returns_unchanged_with_warning():
    config = TowerConfig()
    text = _object_gcode(
        [("Outer wall", _square_lines(0.0, 0.0, 256.0, 256.0)),
         ("Inner wall", _square_lines(0.45, 0.45, 255.55, 255.55))],
        object_name="Cube",
    )
    new_text, summary = transform_text(text, config, BambuAMSDialect())
    assert summary.mode == MODE_NONE
    assert not summary.placed
    assert new_text == text
    assert summary.warnings


def test_unique_label_markers_do_not_clear_object():
    """Regression: ``; stop printing object, unique label id: N`` must
    not end the owning object's block (real 2h45m excerpt)."""
    config = TowerConfig()
    text = (
        Path(__file__).parent / "fixtures" / "unique_label.gcode"
    ).read_text()
    document = parse_gcode(text, config)
    assert len(document.layers) == 1
    layer = document.layers[0]
    attributed = [
        segment
        for index, segment in enumerate(
            document.line_segments[layer.start_line:layer.end_line],
            start=layer.start_line,
        )
        if segment is not None
        and document.line_objects[index] is not None
        and document.line_objects[index][:2] == (3, 0)
        and document.line_features[index] in WALL_FEATURES
    ]
    assert attributed, "no wall segments attributed to object id:3"
    footprint = build_footprint(document, layer, (3, 0), config)
    assert footprint is not None
    assert footprint.interior_area() > 0.0
    assert footprint.contains(111.0, 78.0)


def test_unlabelled_loop_is_not_treated_as_wall():
    config = TowerConfig()
    text = _object_gcode([
        ("Sparse infill", _square_lines(11.0, 11.0, 29.0, 29.0)),
        ("Outer wall", _square_lines(10.0, 10.0, 30.0, 30.0)),
    ])
    footprint = _footprint_for(text)
    assert footprint is not None
    assert len(footprint.loops) == 1


def test_footprint_loop_chained_across_wall_features():
    """A single loop split across ``Outer wall`` and ``Overhang wall``
    feature runs must still reconstruct as one closed loop."""
    text = _object_gcode([
        ("Outer wall", [
            "G1 X10.0 Y10.0 F18000",
            "G1 X30.0 Y10.0 E0.5 F2000",
            "G1 X30.0 Y30.0 E0.5 F2000",
        ]),
        ("Overhang wall", [
            "G1 X10.0 Y30.0 E0.5 F2000",
            "G1 X10.0 Y10.0 E0.5 F2000",
        ]),
    ])
    footprint = _footprint_for(text)
    assert footprint is not None
    # ~19.55mm square interior after the half-line-width shrink
    assert footprint.interior_area() > 300.0


def test_tiny_interior_has_no_capacity():
    config = TowerConfig()
    text = _object_gcode([
        ("Outer wall", _square_lines(10.0, 10.0, 12.0, 12.0)),
    ])
    footprint = _footprint_for(text)
    assert footprint is None


def test_existing_infill_volume_measured():
    config = TowerConfig(layer_height=0.2)
    from core.gcode_parser import object_infill_volume_mm3
    text = _object_gcode([
        ("Outer wall", _square_lines(0.0, 0.0, 20.0, 20.0)),
        ("Inner wall", _square_lines(0.45, 0.45, 19.55, 19.55)),
        ("Sparse infill", [
            "G1 X5.0 Y5.0 F18000",
            "G1 X15.0 Y5.0 E5.0 F2000",
        ]),
    ])
    document = parse_gcode(text, config)
    volume = object_infill_volume_mm3(
        document, document.layers[0], (0, 0), config
    )
    assert volume == pytest.approx(5.0 * config.filament_area_mm2)


def _flush_object_with_infill_gcode(infill_e: float) -> str:
    gap = 0.45
    return "\n".join([
        "M83",
        "; CHANGE_LAYER",
        "; Z_HEIGHT:0.2",
        "; LAYER_HEIGHT:0.2",
        "; printing object Cube (flush) id:0 copy 0",
        "; FEATURE: Outer wall",
        *_square_lines(0.0, 0.0, 20.0, 20.0),
        "; FEATURE: Inner wall",
        *_square_lines(gap, gap, 20.0 - gap, 20.0 - gap),
        "; FEATURE: Sparse infill",
        "G1 X5.0 Y5.0 F18000",
        f"G1 X15.0 Y5.0 E{infill_e} F2000",
        "; stop printing object Cube (flush) id:0 copy 0",
        "; printing object Model id:1 copy 0",
        "; FEATURE: Outer wall",
        *_square_lines(100.0, 100.0, 120.0, 120.0),
        "; stop printing object Model id:1 copy 0",
        "; FLUSH_START",
        "G1 E50.0 F600",
        "; FLUSH_END",
    ]) + "\n"


def test_sparse_infill_reduces_capacity_end_to_end():
    """The object's own sparse infill consumes part of its capacity, so
    the plugin may only add (capacity - existing) mm3."""
    from core.gcode_parser import object_infill_volume_mm3
    config = TowerConfig(layer_height=0.2)
    text = _flush_object_with_infill_gcode(infill_e=5.0)
    document = parse_gcode(text, config)
    footprint = build_footprint(
        document, document.layers[0], (0, 0), config
    )
    interior_volume = (
        footprint.interior_area() * 0.2
        * (config.max_infill_pct / 100.0)
    )
    existing = object_infill_volume_mm3(
        document, document.layers[0], (0, 0), config
    )
    assert 0.0 < existing < interior_volume
    _new_text, summary = transform_text(text, config, BambuAMSDialect())
    assert summary.mode == MODE_OBJECT
    assert summary.total_diverted_mm3 == pytest.approx(
        interior_volume - existing, rel=0.01
    )
    assert summary.total_overflow_mm3 == pytest.approx(
        summary.total_demand_mm3 - summary.total_diverted_mm3,
        rel=0.01,
    )


def test_skin_layer_has_zero_capacity():
    """A solid skin layer leaves no room: capacity clamps to zero and
    the whole demand overflows; no infill block is emitted."""
    config = TowerConfig(layer_height=0.2)
    text = _flush_object_with_infill_gcode(infill_e=500.0)
    new_text, summary = transform_text(text, config, BambuAMSDialect())
    assert summary.mode == MODE_OBJECT
    assert summary.total_diverted_mm3 == 0.0
    assert summary.total_overflow_mm3 == pytest.approx(
        summary.total_demand_mm3, rel=0.01
    )
    assert "; FEATURE: Adaptive Purge Tower" not in new_text
