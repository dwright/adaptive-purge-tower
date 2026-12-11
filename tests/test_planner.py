import pytest

from core.config import TowerConfig
from core.planner import plan_layers
from core.gcode_parser import parse_gcode


def _document(layer_heights=(0.2, 0.2, 0.2)):
    lines = ["M83", "G92 E0"]
    for layer_index, height in enumerate(layer_heights):
        lines += [
            "; CHANGE_LAYER",
            f"; Z_HEIGHT:{0.2 * (layer_index + 1)}",
            f"; LAYER_HEIGHT:{height}",
            "G1 X10 Y10 E1.0",
        ]
    return parse_gcode("\n".join(lines), TowerConfig())


def test_zero_demand_uses_infill_floor():
    document = _document()
    plans = plan_layers(document, {}, TowerConfig())
    assert len(plans) == 3
    for plan in plans:
        assert plan.target_density_pct == pytest.approx(8.0)
        assert plan.diverted_mm3 == 0.0
        assert plan.overflow_mm3 == 0.0
        assert not plan.is_swap


def test_demand_scales_density():
    document = _document()
    config = TowerConfig()
    interior_volume = config.interior_area_mm2 * 0.2
    demand = interior_volume * 0.5
    plans = plan_layers(document, {1: demand}, config)
    swap_plan = plans[1]
    assert swap_plan.is_swap
    assert swap_plan.diverted_mm3 == pytest.approx(demand)
    assert swap_plan.overflow_mm3 == 0.0
    assert swap_plan.target_density_pct == pytest.approx(50.0)


def test_overflow_beyond_capacity():
    document = _document()
    config = TowerConfig()
    interior_volume = config.interior_area_mm2 * 0.2
    capacity = interior_volume * config.max_infill_pct / 100.0
    demand = interior_volume * 2.0
    plans = plan_layers(document, {0: demand}, config)
    swap_plan = plans[0]
    assert swap_plan.diverted_mm3 == pytest.approx(capacity)
    assert swap_plan.overflow_mm3 == pytest.approx(demand - capacity)
    assert swap_plan.target_density_pct == pytest.approx(
        config.max_infill_pct
    )


def test_density_floor_applies_to_small_demand():
    document = _document()
    config = TowerConfig()
    tiny_demand = config.interior_area_mm2 * 0.2 * 0.02
    plans = plan_layers(document, {2: tiny_demand}, config)
    assert plans[2].target_density_pct == pytest.approx(config.min_infill_pct)
    assert plans[2].diverted_mm3 == pytest.approx(tiny_demand)


def test_transition_ramp_before_dense_band():
    document = _document()
    config = TowerConfig()
    interior_volume = config.interior_area_mm2 * 0.2
    plans = plan_layers(document, {2: interior_volume * 0.8}, config)
    assert plans[1].target_density_pct >= 50.0
