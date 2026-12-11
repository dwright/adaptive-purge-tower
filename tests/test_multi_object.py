"""Multi-object flush allocation and the waste report/recommendation."""

from __future__ import annotations

import math
import re

import pytest
from pathlib import Path

from core.config import TowerConfig, MODE_NONE, MODE_OBJECT
from core.dialects.bambu_ams import BambuAMSDialect
from core.emitter import END_COMMENT, FEATURE_COMMENT, sum_extrusion_e
from core.gcode_parser import parse_gcode
from core.pipeline import transform_text
from core.report import REPORT_TITLE, build_report, recommendation_options
from core.planner import LayerPlan, plan_layers

FIXTURES = Path(__file__).parent / "fixtures"
REAL_FILE = FIXTURES / "a1_two_layer_swap.gcode"
E_WORD_RE = re.compile(r"E(-?\d*\.?\d+)")
TRAVEL_RE = re.compile(r"^G1 X-?[\d.]+ Y-?[\d.]+ F18000$")


def _square(min_x, min_y, max_x, max_y):
    return [
        f"G1 X{min_x} Y{min_y} F18000",
        f"G1 X{max_x} Y{min_y} E0.5 F2000",
        f"G1 X{max_x} Y{max_y} E0.5 F2000",
        f"G1 X{min_x} Y{max_y} E0.5 F2000",
        f"G1 X{min_x} Y{min_y} E0.5 F2000",
    ]


def _two_object_gcode() -> str:
    gap = 0.45
    lines = [
        "M83",
        "; CHANGE_LAYER",
        "; Z_HEIGHT:0.2",
        "; LAYER_HEIGHT:0.2",
        "; printing object Big (flush) id:0 copy 0",
        "; FEATURE: Outer wall",
        *_square(0.0, 0.0, 20.0, 20.0),
        "; FEATURE: Inner wall",
        *_square(gap, gap, 20.0 - gap, 20.0 - gap),
        "; stop printing object Big (flush) id:0 copy 0",
        "; printing object Small (flush) id:1 copy 0",
        "; FEATURE: Outer wall",
        *_square(30.0, 30.0, 35.0, 35.0),
        "; FEATURE: Inner wall",
        *_square(30.0 + gap, 30.0 + gap, 35.0 - gap, 35.0 - gap),
        "; stop printing object Small (flush) id:1 copy 0",
        "; printing object Model id:2 copy 0",
        "; FEATURE: Outer wall",
        *_square(100.0, 100.0, 120.0, 120.0),
        "; stop printing object Model id:2 copy 0",
        "; FLUSH_START",
        "G1 E50.0 F600",
        "; FLUSH_END",
        "G1 X100 Y100 F18000",
        "; CHANGE_LAYER",
        "; Z_HEIGHT:0.4",
        "; LAYER_HEIGHT:0.2",
        "; printing object Model id:2 copy 0",
        "; FEATURE: Outer wall",
        *_square(100.0, 100.0, 120.0, 120.0),
        "; stop printing object Model id:2 copy 0",
        "; FLUSH_START",
        "G1 E10.0 F600",
        "; FLUSH_END",
    ]
    return "\n".join(lines) + "\n"


def _block_lines(text: str) -> list[list[str]]:
    lines = text.split("\n")
    blocks = []
    for index, line in enumerate(lines):
        if line == FEATURE_COMMENT:
            end = lines.index(END_COMMENT, index)
            blocks.append(lines[index:end + 1])
    return blocks


def _per_object_extrusion_mm3(block: list[str], config: TowerConfig):
    """Split an emitted block into per-object extrusion volumes.

    Each object section ends at the retract that starts the next section
    (or the final retract); retractions net to zero so summing positive E
    works per contiguous run.
    """
    sections: list[float] = []
    current = 0.0
    for line in block:
        match = E_WORD_RE.search(line)
        if match and float(match.group(1)) > 0.0:
            current += float(match.group(1))
        elif line.startswith("G1 E-") and current > 0.0:
            sections.append(current)
            current = 0.0
    if current > 0.0:
        sections.append(current)
    return [e * config.filament_area_mm2 for e in sections]


def test_multi_object_allocation_and_conservation():
    config = TowerConfig(layer_height=0.2)
    text = _two_object_gcode()
    new_text, summary = transform_text(text, config, BambuAMSDialect())
    assert summary.mode == MODE_OBJECT
    # layer 0 demand: 50mm filament * area; layer 1: 10mm
    demand0 = 50.0 * config.filament_area_mm2
    demand1 = 10.0 * config.filament_area_mm2
    assert math.isclose(
        summary.total_demand_mm3, demand0 + demand1, rel_tol=0.01
    )
    # Big interior ~ (20-0.9-0.45)^2 = 347mm2 -> ~69.5mm3 capacity;
    # Small ~ (5-0.9-0.45)^2 = 13.3mm2 -> ~2.7mm3. Layer 0 must split
    # across both; layer 1 has no flush-object walls -> all overflow.
    assert len(summary.per_object_mm3) == 2
    total_absorbed = sum(summary.per_object_mm3.values())
    assert math.isclose(
        total_absorbed, summary.total_diverted_mm3, rel_tol=0.001
    )
    assert math.isclose(
        summary.total_diverted_mm3 + summary.total_overflow_mm3,
        summary.total_demand_mm3,
        rel_tol=0.01,
    )
    assert summary.overflow_layers == 2  # layer0 partial + layer1 total
    # volume conservation per object within 1%
    blocks = _block_lines(new_text)
    assert len(blocks) == 1
    sections = _per_object_extrusion_mm3(blocks[0], config)
    assert len(sections) == 2
    sorted_alloc = sorted(summary.per_object_mm3.values())
    unretract_mm3 = config.e_to_mm3(config.retract_length)
    for emitted, expected in zip(sorted(sections), sorted_alloc):
        emitted -= unretract_mm3
        assert math.isclose(emitted, expected, rel_tol=0.01), (
            emitted, expected
        )


def test_report_inserted_as_comments():
    config = TowerConfig()
    new_text, summary = transform_text(
        _two_object_gcode(), config, BambuAMSDialect()
    )
    lines = new_text.split("\n")
    title_index = lines.index(REPORT_TITLE)
    assert title_index < 30
    block = "\n".join(lines[title_index:title_index + 16])
    assert "flush demand:" in block
    assert "remaining in chute:" in block
    assert "chute waste removed:" in block
    assert "recommendation" in block
    assert "+1 object" in block
    assert summary.recommendation
    assert summary.recommendation_options


def test_recommendation_zero_overflow():
    config = TowerConfig()
    document = parse_gcode(
        (FIXTURES / "bambu_ams_minimal.gcode").read_text(), config
    )
    plans = plan_layers(document, {0: 0.0}, config)
    assert recommendation_options(plans, config) == []


def test_recommendation_sizes_cover_overflow():
    config = TowerConfig()
    text = _two_object_gcode()
    document = parse_gcode(text, config)
    flush_ids = {key: name for key, name in document.objects.items()
                 if "(flush)" in name.lower()}
    from core.gcode_parser import build_footprint
    object_areas = {}
    for layer in document.layers:
        object_areas[layer.index] = {}
        for key in flush_ids:
            fp = build_footprint(document, layer, key, config)
            if fp is not None:
                object_areas[layer.index][key] = fp.interior_area()
    from core.dialects.bambu_ams import BambuAMSDialect
    demands = BambuAMSDialect().layer_demands(document, config)
    plans = plan_layers(
        document, demands, config,
        object_areas=object_areas, object_names=flush_ids,
    )
    options = recommendation_options(plans, config)
    assert options
    v_factor = config.max_infill_pct / 100.0
    total_overflow = sum(p.overflow_mm3 for p in plans)
    for option in options:
        interior = (
            option.side_mm - 2 * config.wall_count * config.line_width
        ) ** 2
        covered = sum(
            min(
                plan.overflow_mm3,
                interior * plan.layer_height * v_factor,
            )
            for plan in plans
        )
        expected = total_overflow * option.coverage_pct / 100.0
        assert covered >= expected * 0.99, (option, covered, expected)
        assert option.height_mm > 0.0
    full = options[-1]
    assert full.coverage_pct == 100.0
    interior = (
        full.side_mm - 2 * config.wall_count * config.line_width
    ) ** 2
    for plan in plans:
        extra = interior * plan.layer_height * v_factor
        assert plan.overflow_mm3 - extra <= 1e-6


def test_recommendation_spiky_overflow_prefers_small_option():
    """A few spike layers should not drive the whole recommendation."""
    config = TowerConfig()
    plans = []
    for index in range(40):
        plans.append(
            LayerPlan(
                layer_index=index, z_height=0.2 * index,
                layer_height=0.2, is_swap=True,
                demand_mm3=120.0, diverted_mm3=95.0,
                overflow_mm3=20.0, target_density_pct=50.0,
            )
        )
    plans.append(
        LayerPlan(
            layer_index=40, z_height=8.0,
            layer_height=0.2, is_swap=True,
            demand_mm3=300.0, diverted_mm3=95.0,
            overflow_mm3=200.0, target_density_pct=100.0,
        )
    )
    options = recommendation_options(plans, config)
    by_cov = {opt.coverage_pct: opt for opt in options}
    assert 100.0 in by_cov
    small = next(o for o in options if o.best_value)
    assert small.coverage_pct >= 80.0
    assert small.side_mm < by_cov[100.0].side_mm * 0.7
    best_line = [o for o in options if o.best_value]
    assert len(best_line) == 1


def _swap_plan(index, z, demand, diverted, overflow):
    return LayerPlan(
        layer_index=index, z_height=z, layer_height=0.2,
        is_swap=True, demand_mm3=demand, diverted_mm3=diverted,
        overflow_mm3=overflow, target_density_pct=50.0,
    )


def test_report_concentration_single_spike_layer():
    """Mirrors the real 2h45m case: all remaining waste on one layer."""
    config = TowerConfig()
    plans = [
        _swap_plan(i, 0.2 * i, 130.0, 130.0, 0.0) for i in range(40)
    ]
    plans.append(
        _swap_plan(40, 11.34, 326.3, 175.2, 151.1)
    )
    from core.config import ProcessSummary
    summary = ProcessSummary()
    build_report([], plans, summary, config)
    text = "\n".join(summary.report_lines)
    assert "overflow layers:       1" in text
    assert (
        "Z=11.34: demand 326.3 mm3, capacity 175.2 mm3, "
        "short 151.1 mm3" in text
    )
    assert "of the remaining waste is on Z=11.34" in text
    assert "sizes driven by the shortfall on Z=11.34" in text


def test_report_ignores_epsilon_residuals():
    config = TowerConfig()
    plans = [
        _swap_plan(i, 0.2 * i, 130.0, 130.0, 0.0) for i in range(40)
    ]
    for plan in plans[:40]:
        plan.overflow_mm3 = 1e-9
    from core.config import ProcessSummary
    summary = ProcessSummary()
    build_report([], plans, summary, config)
    text = "\n".join(summary.report_lines)
    assert "overflow layers:       0" in text
    assert "no additional object needed" in text
    assert "note:" not in text


def test_report_on_real_file():
    config = TowerConfig()
    text = REAL_FILE.read_text()
    # mark object id:1 as the flush object (temp string, file untouched)
    marked = text.replace("Cube id:1", "Cube (flush) id:1")
    assert "(flush)" in marked
    new_text, summary = transform_text(marked, config, BambuAMSDialect())
    assert summary.mode == MODE_OBJECT
    assert summary.total_demand_mm3 > 0.0
    assert math.isclose(
        summary.total_diverted_mm3 + summary.total_overflow_mm3,
        summary.total_demand_mm3,
        rel_tol=0.01,
    )
    assert summary.per_object_mm3
    assert summary.recommendation
    lines = new_text.split("\n")
    assert REPORT_TITLE in lines
    report = "\n".join(
        lines[lines.index(REPORT_TITLE):
              lines.index(REPORT_TITLE) + 12]
    )
    print("\n" + report)


def _three_equal_object_gcode() -> str:
    gap = 0.45
    lines = [
        "M83",
        "; CHANGE_LAYER",
        "; Z_HEIGHT:0.2",
        "; LAYER_HEIGHT:0.2",
    ]
    for index, min_x in enumerate((0.0, 30.0, 60.0)):
        max_x = min_x + 20.0
        name = f"Cube (flush) id:{index} copy 0"
        lines += [
            f"; printing object {name}",
            "; FEATURE: Outer wall",
            *_square(min_x, 0.0, max_x, 20.0),
            "; FEATURE: Inner wall",
            *_square(min_x + gap, gap, max_x - gap, 20.0 - gap),
            f"; stop printing object {name}",
        ]
    lines += [
        "; printing object Model id:3 copy 0",
        "; FEATURE: Outer wall",
        *_square(100.0, 100.0, 120.0, 120.0),
        "; stop printing object Model id:3 copy 0",
        "; FLUSH_START",
        "G1 E20.0 F600",
        "; FLUSH_END",
    ]
    return "\n".join(lines) + "\n"


def test_three_equal_objects_absorb_equally():
    config = TowerConfig(layer_height=0.2)
    new_text, summary = transform_text(
        _three_equal_object_gcode(), config, BambuAMSDialect()
    )
    assert summary.mode == MODE_OBJECT
    assert len(summary.per_object_mm3) == 3
    absorbed = list(summary.per_object_mm3.values())
    assert math.isclose(
        sum(absorbed), summary.total_diverted_mm3, rel_tol=0.001
    )
    for mm3 in absorbed:
        assert math.isclose(mm3, absorbed[0], rel_tol=0.01)
    # equal density -> identical avg % of capacity in the report
    report = "\n".join(summary.report_lines)
    assert report.count("absorbed (avg ") == 3


def test_proportional_split_equal_density():
    document = parse_gcode(_two_object_gcode(), TowerConfig())
    config = TowerConfig(layer_height=0.2)
    # layer 0: areas 100 and 50; demand below combined capacity
    plans = plan_layers(
        document,
        {0: 10.0},
        config,
        object_areas={0: {(0, 0): 100.0, (1, 0): 50.0}},
        object_names={(0, 0): "Big", (1, 0): "Small"},
    )
    allocs = plans[0].allocations
    assert len(allocs) == 2
    fractions = {
        a.object_key: a.diverted_mm3 / a.capacity_mm3 for a in allocs
    }
    assert math.isclose(fractions[(0, 0)], fractions[(1, 0)], rel_tol=1e-9)
    assert math.isclose(
        sum(a.diverted_mm3 for a in allocs), 10.0, rel_tol=1e-9
    )


def test_proportional_split_caps_and_zero_capacity():
    document = parse_gcode(_two_object_gcode(), TowerConfig())
    config = TowerConfig(layer_height=0.2)
    v_layer = 0.2 * config.max_infill_pct / 100.0
    # demand beyond combined capacity: both objects at capacity,
    # rest overflows; object with zero area gets nothing.
    plans = plan_layers(
        document,
        {0: 1000.0},
        config,
        object_areas={0: {(0, 0): 100.0, (1, 0): 50.0, (2, 0): 0.0}},
        object_names={
            (0, 0): "Big", (1, 0): "Small", (2, 0): "Empty"
        },
    )
    allocs = {a.object_key: a for a in plans[0].allocations}
    assert len(allocs) == 2
    assert allocs[(0, 0)].diverted_mm3 == pytest.approx(
        100.0 * v_layer
    )
    assert allocs[(1, 0)].diverted_mm3 == pytest.approx(50.0 * v_layer)
    assert plans[0].overflow_mm3 == pytest.approx(
        1000.0 - 150.0 * v_layer
    )


def _mixed_marker_gcode() -> str:
    gap = 0.45
    model_block = [
        "; printing object Model id:2 copy 0",
        "; FEATURE: Outer wall",
        *_square(100.0, 100.0, 120.0, 120.0),
        "; stop printing object Model id:2 copy 0",
    ]
    lines = [
        "M83",
        "; CHANGE_LAYER",
        "; Z_HEIGHT:0.2",
        "; LAYER_HEIGHT:0.2",
        "; printing object Cube (flush) id:0 copy 0",
        "; FEATURE: Outer wall",
        *_square(0.0, 0.0, 20.0, 20.0),
        "; FEATURE: Inner wall",
        *_square(gap, gap, 20.0 - gap, 20.0 - gap),
        "; stop printing object Cube (flush) id:0 copy 0",
        "; printing object Plate (infill) id:1 copy 0",
        "; FEATURE: Outer wall",
        *_square(30.0, 0.0, 50.0, 20.0),
        "; FEATURE: Inner wall",
        *_square(30.0 + gap, gap, 50.0 - gap, 20.0 - gap),
        "; stop printing object Plate (infill) id:1 copy 0",
        *model_block,
        "; FLUSH_START",
        "G1 E20.0 F600",
        "; FLUSH_END",
    ]
    return "\n".join(lines) + "\n", "\n".join(model_block)


def test_infill_marker_object_used_and_labelled():
    config = TowerConfig(layer_height=0.2)
    text, _model_block = _mixed_marker_gcode()
    new_text, summary = transform_text(text, config, BambuAMSDialect())
    assert summary.mode == MODE_OBJECT
    labels = set(summary.per_object_mm3)
    assert any("[flush]" in label for label in labels)
    assert any("[infill]" in label for label in labels)
    # equal sizes -> equal absorbed volume across both objects
    absorbed = sorted(summary.per_object_mm3.values())
    assert len(absorbed) == 2
    assert math.isclose(absorbed[0], absorbed[1], rel_tol=0.01)


def test_unmarked_object_untouched():
    config = TowerConfig(layer_height=0.2)
    text, model_block = _mixed_marker_gcode()
    new_text, summary = transform_text(text, config, BambuAMSDialect())
    assert len(summary.per_object_mm3) == 2
    # the unmarked object's block is byte-identical in the output
    model_lines = model_block.split("\n")
    out_lines = new_text.split("\n")
    start = out_lines.index(model_lines[0])
    assert out_lines[start:start + len(model_lines)] == model_lines
    # no emitted plugin extrusion inside the unmarked object's XY range
    block = "\n".join(_block_lines(new_text)[0])
    assert "X100." not in block and "X11" not in block


def _full_bed_gcode() -> str:
    lines = [
        "M83",
        "; CHANGE_LAYER",
        "; Z_HEIGHT:0.2",
        "; LAYER_HEIGHT:0.2",
        "; printing object Big id:0 copy 0",
        "; FEATURE: Outer wall",
        *_square(0.0, 0.0, 256.0, 256.0),
        "; stop printing object Big id:0 copy 0",
        "; FLUSH_START",
        "G1 E50.0 F600",
        "; FLUSH_END",
    ]
    return "\n".join(lines) + "\n"


def test_report_emitted_when_tower_cannot_be_placed():
    config = TowerConfig(layer_height=0.2)
    text = _full_bed_gcode()
    new_text, summary = transform_text(text, config, BambuAMSDialect())
    assert summary.mode == MODE_NONE
    assert not summary.placed
    lines = new_text.split("\n")
    assert REPORT_TITLE in lines
    block = "\n".join(lines[lines.index(REPORT_TITLE):])
    assert "flush demand:" in block
    assert "recommendation" in block
    assert "+1 object" in block
    # toolpaths unchanged apart from the inserted report block
    without_report = new_text.replace(
        "\n".join(summary.report_lines) + "\n", "", 1
    )
    assert without_report == text
