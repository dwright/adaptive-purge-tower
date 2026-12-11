"""Z-height safety: emitted tower/infill must print at the layer Z.

Bambu's change_filament macro lifts the nozzle to layer_z + 3 before the
FLUSH blocks; the plugin inserts its block right after the last
``; FLUSH_END``, so it must descend to the layer Z and restore the lifted
Z afterwards.
"""

from __future__ import annotations

import re
from pathlib import Path

from core.config import TowerConfig, MODE_OBJECT
from core.dialects.bambu_ams import BambuAMSDialect
from core.dialects.generic_mmu import GenericMMUDialect
from core.emitter import END_COMMENT, FEATURE_COMMENT
from core.pipeline import transform_text

FIXTURES = Path(__file__).parent / "fixtures"
BLOCK_LINE_RE = re.compile(r"^(G1 |M83|M82|G92 |; TYPE:|; FEATURE:)")
E_WORD_RE = re.compile(r"E(-?\d*\.?\d+)")
Z_WORD_RE = re.compile(r"Z(-?\d*\.?\d+)")
XY_MOVE_RE = re.compile(r"^G1 X-?[\d.]+ Y-?[\d.]+")


def _emitted_blocks(lines: list[str]) -> list[tuple[int, int]]:
    """(start, end) index spans of injected tower blocks in output."""
    blocks = []
    for index, line in enumerate(lines):
        if line == FEATURE_COMMENT:
            end = index + 1
            while end < len(lines) and lines[end] != END_COMMENT:
                end += 1
            blocks.append((index, end + 1))
    return blocks


def _z_after_line(line: str, current_z: float | None) -> float | None:
    match = Z_WORD_RE.search(line)
    if match and line.startswith(("G1 ", "G0 ", "G92 ")):
        return float(match.group(1))
    return current_z


def _assert_block_z(lines: list[str], layer_z: float | None = None) -> None:
    """Every emitted extrusion must happen at one constant Z (the block's
    own descend target), and each block must leave Z unchanged."""
    blocks = _emitted_blocks(lines)
    assert blocks, "no emitted tower block found"
    current_z: float | None = None
    z_at_block_start: dict[int, float | None] = {}
    extrusion_zs: dict[int, set[float]] = {}
    block_iter = iter(blocks)
    block_start, block_end = next(block_iter, (-1, -1))
    inside = False
    for index, line in enumerate(lines):
        if index == block_start:
            z_at_block_start[block_start] = current_z
            extrusion_zs[block_start] = set()
            inside = True
        if inside and line.startswith("G1 "):
            e_match = E_WORD_RE.search(line)
            if e_match and float(e_match.group(1)) > 0.0 and XY_MOVE_RE.match(line):
                assert current_z is not None, (
                    f"extrusion with unknown Z: {line} (line {index})"
                )
                extrusion_zs[block_start].add(current_z)
        if index == block_end - 1:
            start_z = z_at_block_start[block_start]
            if start_z is not None:
                assert current_z == start_z, (
                    f"block left Z at {current_z}, was {start_z}"
                )
            assert extrusion_zs[block_start], "block emitted no extrusions"
            assert len(extrusion_zs[block_start]) == 1, (
                f"block extruded at multiple Z: "
                f"{extrusion_zs[block_start]}"
            )
            if layer_z is not None:
                assert extrusion_zs[block_start] == {layer_z}
            inside = False
            block_start, block_end = next(block_iter, (-1, -1))
        new_z = _z_after_line(line, current_z)
        if new_z is not None:
            current_z = new_z


def test_object_mode_restores_lifted_z():
    """Real A1 file: macro lifts to Z3.3 before FLUSH; layer z is 0.3."""
    config = TowerConfig()
    from test_flush_object import _clear_object_infill
    text = _clear_object_infill(
        (FIXTURES / "a1_flush_object.gcode").read_text()
    )
    new_text, summary = transform_text(text, config, BambuAMSDialect())
    assert summary.mode == MODE_OBJECT
    lines = new_text.split("\n")
    _assert_block_z(lines, layer_z=0.3)
    block_lines = lines[
        _emitted_blocks(lines)[0][0]:_emitted_blocks(lines)[0][1]
    ]
    assert "G1 Z0.300" in "\n".join(block_lines)
    assert "G1 Z3.300" in "\n".join(block_lines)


def test_box_mode_restores_lifted_z():
    config = TowerConfig()
    text = (FIXTURES / "bambu_ams_minimal.gcode").read_text()
    lifted = text.replace(
        "; FLUSH_START", "G1 Z3.4 F1200\n; FLUSH_START", 1
    ).replace(
        "; FLUSH_END\n", "; FLUSH_END\nG1 Z0.4 F1200\n", 1
    )
    new_text, summary = transform_text(lifted, config, BambuAMSDialect())
    assert summary.placed
    lines = new_text.split("\n")
    _assert_block_z(lines)
    blocks = _emitted_blocks(lines)
    swap_block = lines[blocks[1][0]:blocks[1][1]]
    assert "G1 Z0.400" in "\n".join(swap_block)
    assert "G1 Z3.400" in "\n".join(swap_block)


def test_generic_dialect_restores_lifted_z():
    config = TowerConfig()
    text = (FIXTURES / "generic_mmu_minimal.gcode").read_text()
    lifted = text.replace(
        "T1\n", "G1 Z3.4 F1200\nT1\nG1 Z3.4 F1200\nG1 Z0.4 F1200\n", 1
    )
    new_text, summary = transform_text(lifted, config, GenericMMUDialect())
    assert summary.placed
    lines = new_text.split("\n")
    _assert_block_z(lines)
    blocks = _emitted_blocks(lines)
    swap_block = lines[blocks[1][0]:blocks[1][1]]
    assert "G1 Z0.400" in "\n".join(swap_block)
    assert "G1 Z3.400" in "\n".join(swap_block)


def test_no_redundant_z_moves_when_not_lifted():
    """Without a macro Z lift the block only emits the layer-Z descend."""
    config = TowerConfig()
    text = (FIXTURES / "bambu_ams_minimal.gcode").read_text()
    new_text, _summary = transform_text(text, config, BambuAMSDialect())
    lines = new_text.split("\n")
    z_moves_per_block = []
    for start, end in _emitted_blocks(lines):
        z_moves = [
            line for line in lines[start:end]
            if line.startswith(("G1 Z", "G0 Z"))
        ]
        z_moves_per_block.append(z_moves)
    assert z_moves_per_block
    for z_moves in z_moves_per_block:
        assert len(set(z_moves)) == len(z_moves) <= 1, z_moves
        for move in z_moves:
            assert move.startswith("G1 Z0.")
