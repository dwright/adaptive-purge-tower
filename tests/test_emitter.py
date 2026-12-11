import pytest

from core.config import TowerConfig
from core.emitter import (
    emit_tower_layer,
    restore_absolute_e_block,
    sum_extrusion_e,
)
from core.gcode_parser import parse_gcode
from core.planner import plan_layers


def _document(layer_count=3):
    lines = ["M83", "G92 E0"]
    for layer_index in range(layer_count):
        lines += [
            "; CHANGE_LAYER",
            f"; Z_HEIGHT:{0.2 * (layer_index + 1)}",
            "; LAYER_HEIGHT:0.2",
            "G1 X10 Y10 E1.0",
        ]
    return parse_gcode("\n".join(lines), TowerConfig())


def _expected_wall_e(config: TowerConfig) -> float:
    total = 0.0
    for wall_index in range(config.wall_count):
        inset = config.line_width * (wall_index + 0.5)
        perimeter = 2.0 * (
            (config.width - 2 * inset) + (config.depth - 2 * inset)
        )
        total += (
            perimeter * config.line_width * 0.2
        ) / config.filament_area_mm2
    return total


def test_volume_conservation_within_one_percent():
    config = TowerConfig()
    document = _document()
    demand = config.interior_area_mm2 * 0.2 * 0.6
    plans = plan_layers(document, {1: demand}, config)
    emitted_e = 0.0
    expected_e = 0.0
    for plan in plans:
        tower_lines = emit_tower_layer(plan, config, 200.0, 200.0)
        # trailing retract is unmatched inside the block (travels back
        # retracted); add it back for deposition accounting
        emitted_e += sum_extrusion_e(tower_lines) + config.retract_length
        infill_volume = (
            (plan.target_density_pct / 100.0)
            * config.interior_area_mm2
            * plan.layer_height
        )
        expected_e += config.mm3_to_e(infill_volume) + _expected_wall_e(config)
    assert emitted_e == pytest.approx(expected_e, rel=0.01)


def test_diverted_volume_meets_demand():
    config = TowerConfig()
    document = _document()
    demand = config.interior_area_mm2 * 0.2 * 0.6
    plans = plan_layers(document, {1: demand}, config)
    swap_plan = plans[1]
    tower_lines = emit_tower_layer(swap_plan, config, 200.0, 200.0)
    emitted_mm3 = config.e_to_mm3(sum_extrusion_e(tower_lines))
    floor_mm3 = config.e_to_mm3(_expected_wall_e(config)) + (
        config.min_infill_pct / 100.0
    ) * config.interior_area_mm2 * 0.2
    assert emitted_mm3 >= demand - floor_mm3


def test_m82_restoration_block():
    config = TowerConfig()
    document = _document()
    plans = plan_layers(document, {}, config)
    tower_lines = emit_tower_layer(plans[0], config, 200.0, 200.0)
    wrapped = restore_absolute_e_block(tower_lines, 12.345)
    assert wrapped[0] == "M83"
    assert wrapped[-2] == "M82"
    assert wrapped[-1] == "G92 E12.34500"


def test_emitted_moves_are_valid_gcode():
    config = TowerConfig()
    document = _document()
    plans = plan_layers(document, {}, config)
    tower_lines = emit_tower_layer(plans[0], config, 200.0, 200.0)
    assert tower_lines[0] == "; FEATURE: Adaptive Purge Tower"
    assert "; TYPE:Outer wall" in tower_lines
    assert "; TYPE:Sparse infill" in tower_lines
    extruding = [
        line for line in tower_lines if line.startswith("G1") and "E" in line
    ]
    assert extruding
    for line in tower_lines:
        assert line.startswith(("G1", "M8", "G92", ";"))


def test_feedrate_capped_by_volumetric_speed():
    config = TowerConfig(
        print_speed=500.0, max_volumetric_speed=3.0
    )
    document = _document()
    plans = plan_layers(document, {}, config)
    tower_lines = emit_tower_layer(plans[0], config, 200.0, 200.0)
    cap_mm_min = config.capped_feedrate_mm_min(0.2)
    extruding_feeds = [
        float(line.rsplit("F", 1)[1])
        for line in tower_lines
        if line.startswith("G1") and "X" in line and "E" in line
    ]
    assert extruding_feeds
    assert max(extruding_feeds) <= cap_mm_min + 0.5
