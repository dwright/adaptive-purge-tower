import re

import pytest

from core.config import TowerConfig
from core.dialects.bambu_ams import BambuAMSDialect
from core.dialects.generic_mmu import GenericMMUDialect
from core.gcode_parser import parse_gcode
from core.planner import plan_layers
from core.pipeline import transform_text

FIXTURE_DIR = __file__.rsplit("/", 1)[0] + "/fixtures"


def _fixture(name: str) -> str:
    with open(f"{FIXTURE_DIR}/{name}", encoding="utf-8") as handle:
        return handle.read()


def test_bambu_detects_flush_demand_only_on_swap_layer():
    config = TowerConfig()
    document = parse_gcode(_fixture("bambu_ams_minimal.gcode"), config)
    demands = BambuAMSDialect().layer_demands(document, config)
    assert set(demands) == {1}
    expected_e = (20.0 - 8.0) + (26.0 - 20.0)
    assert demands[1] == pytest.approx(config.e_to_mm3(expected_e))


def test_bambu_diverts_only_flush_extrusion():
    config = TowerConfig()
    document = parse_gcode(_fixture("bambu_ams_minimal.gcode"), config)
    dialect = BambuAMSDialect()
    demands = dialect.layer_demands(document, config)
    plans = plan_layers(document, demands, config)
    swap_plan = plans[1]
    layer = document.layers[1]
    new_lines, diverted = dialect.divert_flush(
        document, layer, swap_plan.diverted_mm3, config
    )
    assert diverted == pytest.approx(swap_plan.diverted_mm3)
    # cut/retract/load/wipe and M620/M621 are untouched
    assert "M620 S1" in new_lines
    assert "M621 S1" in new_lines
    assert "G1 E-2.0 F2100" in new_lines
    assert "G1 E8.0 F300" in new_lines
    assert "G1 X-15 Y50 F18000" in new_lines
    # flush extrusion was reduced and absolute state resynced
    assert "G1 X-15 Y60 E20.0 F600" not in new_lines
    assert any(line.startswith("G92 E") for line in new_lines)


def test_bambu_partial_diversion_leaves_remainder():
    config = TowerConfig()
    document = parse_gcode(_fixture("bambu_ams_minimal.gcode"), config)
    dialect = BambuAMSDialect()
    layer = document.layers[1]
    half_mm3 = config.e_to_mm3(9.0)
    new_lines, diverted = dialect.divert_flush(
        document, layer, half_mm3, config
    )
    assert diverted == pytest.approx(half_mm3)
    flush_lines = [
        line for line in new_lines
        if line.startswith("G1") and "E" in line and "X-15" in line
    ]
    assert flush_lines  # remainder still flushes into the chute


def test_generic_detects_toolchanges():
    config = TowerConfig(purge_volume_mm3=120.0)
    document = parse_gcode(_fixture("generic_mmu_minimal.gcode"), config)
    demands = GenericMMUDialect().layer_demands(document, config)
    # layer 1 has a CP TOOLCHANGE comment + T1 (one event), layer 2 has T0
    assert demands == {1: 120.0, 2: 120.0}


def test_generic_diverts_nothing_from_source():
    config = TowerConfig()
    document = parse_gcode(_fixture("generic_mmu_minimal.gcode"), config)
    dialect = GenericMMUDialect()
    layer = document.layers[1]
    new_lines, diverted = dialect.divert_flush(
        document, layer, 50.0, config
    )
    assert new_lines == document.lines[layer.start_line:layer.end_line]
    assert diverted == pytest.approx(50.0)


def test_end_to_end_bambu_pipeline(tmp_path):
    config = TowerConfig()
    new_text, summary = transform_text(
        _fixture("bambu_ams_minimal.gcode"), config, BambuAMSDialect()
    )
    assert summary.swap_layers == 1
    assert summary.total_diverted_mm3 > 0.0
    assert "; FEATURE: Adaptive Purge Tower" in new_text
    assert new_text.count("; FEATURE: Adaptive Purge Tower") == 3
    # M82 file: each tower block restores absolute extrusion state
    assert new_text.count("\nM83\n") == 3
    assert len(re.findall(r"M82\nG92 E\d+\.\d{5}", new_text)) == 3
    # toolchange machinery survives verbatim
    for keep in (
        "M620 S1", "M621 S1", "G1 E-2.0 F2100",
        "; FLUSH_START", "; FLUSH_END",
    ):
        assert keep in new_text


def test_end_to_end_generic_pipeline():
    config = TowerConfig()
    new_text, summary = transform_text(
        _fixture("generic_mmu_minimal.gcode"), config, GenericMMUDialect()
    )
    assert summary.swap_layers == 2
    assert "T1" in new_text and "T0" in new_text
    # M83 file: no M82/M83 wrapping needed
    assert "\nM82\n" not in new_text
