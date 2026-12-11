import pytest

from core.config import TowerConfig
from core.gcode_parser import (
    BedBounds,
    TowerPlacementError,
    auto_place_tower,
    parse_gcode,
    split_layers,
)

FIXTURE_DIR = __file__.rsplit("/", 1)[0] + "/fixtures"


def _fixture(name: str) -> str:
    with open(f"{FIXTURE_DIR}/{name}", encoding="utf-8") as handle:
        return handle.read()


def test_layer_split_on_orca_markers():
    text = _fixture("bambu_ams_minimal.gcode")
    layers = split_layers(text.splitlines())
    assert len(layers) == 3
    assert layers[0].z_height == pytest.approx(0.2)
    assert layers[1].z_height == pytest.approx(0.4)
    assert all(layer.layer_height == pytest.approx(0.2) for layer in layers)


def test_m82_m83_state_tracking():
    text = _fixture("bambu_ams_minimal.gcode")
    document = parse_gcode(text, TowerConfig())
    assert document.uses_absolute_e
    flush_line = next(
        index
        for index, line in enumerate(document.lines)
        if "E20.0" in line
    )
    state = document.state_at(flush_line)
    assert state.absolute
    assert state.abs_e == pytest.approx(8.0)

    relative_doc = parse_gcode(
        _fixture("generic_mmu_minimal.gcode"), TowerConfig()
    )
    assert not all(state.absolute for state in relative_doc.states)


def test_bed_size_detection_and_bounds_ignore_chute():
    document = parse_gcode(
        _fixture("bambu_ams_minimal.gcode"), TowerConfig()
    )
    assert document.bed_x == pytest.approx(256.0)
    assert document.bed_y == pytest.approx(256.0)
    assert document.bounds is not None
    # chute extrusions at X=-15 must not be counted
    assert document.bounds.min_x == pytest.approx(10.0)
    assert document.bounds.max_x == pytest.approx(100.0)


def test_auto_placement_finds_collision_free_margin():
    document = parse_gcode(
        _fixture("bambu_ams_minimal.gcode"), TowerConfig()
    )
    config = TowerConfig()
    origin_x, origin_y = auto_place_tower(config, document.bounds)
    assert 0.0 <= origin_x <= config.bed_x - config.width
    assert 0.0 <= origin_y <= config.bed_y - config.depth
    bounds = document.bounds
    clearance = config.clearance
    overlaps_x = (
        origin_x < bounds.max_x + clearance
        and origin_x + config.width > bounds.min_x - clearance
    )
    overlaps_y = (
        origin_y < bounds.max_y + clearance
        and origin_y + config.depth > bounds.min_y - clearance
    )
    assert not (overlaps_x and overlaps_y)


def test_auto_placement_raises_when_no_space():
    config = TowerConfig(bed_x=100.0, bed_y=100.0)
    bounds = BedBounds(min_x=5.0, min_y=5.0, max_x=95.0, max_y=95.0)
    with pytest.raises(TowerPlacementError):
        auto_place_tower(config, bounds)


def test_manual_placement():
    config = TowerConfig(placement="manual", x=200.0, y=200.0)
    bounds = BedBounds(min_x=10.0, min_y=10.0, max_x=50.0, max_y=50.0)
    assert auto_place_tower(config, bounds) == (200.0, 200.0)
