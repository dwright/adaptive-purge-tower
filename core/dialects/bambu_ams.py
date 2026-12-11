"""Bambu Lab AMS dialect: M620/M621 toolchanges and FLUSH_START/END blocks."""

from __future__ import annotations

import re

from ..config import TowerConfig
from ..gcode_parser import (
    G92_SET_POSITION,
    GcodeDocument,
    Layer,
    MOVE_COMMANDS,
    parse_command,
    parse_params,
)
from .base import FlushDialect

FLUSH_START = "; FLUSH_START"
FLUSH_END = "; FLUSH_END"
E_WORD_RE = re.compile(r"E(-?\d*\.?\d+)")
TOOLCHANGE_START_RE = re.compile(r"^M620\b")
TOOLCHANGE_END_RE = re.compile(r"^M621\b")


def _flush_block_ranges(lines: list[str]) -> list[tuple[int, int]]:
    """Return (start, end_exclusive) index ranges of FLUSH blocks."""
    ranges: list[tuple[int, int]] = []
    block_start: int | None = None
    for line_index, line in enumerate(lines):
        stripped = line.strip()
        if stripped == FLUSH_START:
            block_start = line_index
        elif stripped == FLUSH_END and block_start is not None:
            ranges.append((block_start, line_index + 1))
            block_start = None
    return ranges


class BambuAMSDialect(FlushDialect):
    """Diverts extrusion inside ``; FLUSH_START``..``; FLUSH_END`` only."""

    name = "bambu_ams"

    def layer_demands(
        self,
        document: GcodeDocument,
        config: TowerConfig,
    ) -> dict[int, float]:
        demands: dict[int, float] = {}
        for layer in document.layers:
            layer_lines = document.lines[layer.start_line:layer.end_line]
            total_mm3 = 0.0
            for block_start, block_end in _flush_block_ranges(layer_lines):
                total_mm3 += self._block_extrusion_mm3(
                    document, layer, block_start, block_end, config
                )
            if total_mm3 > 0.0:
                demands[layer.index] = total_mm3
        return demands

    def _block_extrusion_mm3(
        self,
        document: GcodeDocument,
        layer: Layer,
        block_start: int,
        block_end: int,
        config: TowerConfig,
    ) -> float:
        total_e = 0.0
        for offset in range(block_start, block_end):
            line_index = layer.start_line + offset
            line = document.lines[line_index]
            if parse_command(line) not in MOVE_COMMANDS:
                continue
            params = parse_params(line)
            if "E" not in params:
                continue
            state = document.state_at(line_index)
            if state.absolute:
                delta_e = params["E"] - state.abs_e
            else:
                delta_e = params["E"]
            if delta_e > 0.0:
                total_e += delta_e
        return config.e_to_mm3(total_e)

    def divert_flush(
        self,
        document: GcodeDocument,
        layer: Layer,
        target_mm3: float,
        config: TowerConfig,
    ) -> tuple[list[str], float]:
        layer_lines = list(
            document.lines[layer.start_line:layer.end_line]
        )
        ranges = _flush_block_ranges(layer_lines)
        if not ranges or target_mm3 <= 0.0:
            return layer_lines, 0.0
        target_e = config.mm3_to_e(target_mm3)
        remaining_e = target_e
        diverted_e = 0.0
        for block_start, block_end in ranges:
            if remaining_e <= 0.0:
                break
            removed = self._shrink_block(
                document, layer, layer_lines, block_start, block_end,
                remaining_e,
            )
            diverted_e += removed
            remaining_e -= removed
        return layer_lines, config.e_to_mm3(diverted_e)

    def _shrink_block(
        self,
        document: GcodeDocument,
        layer: Layer,
        layer_lines: list[str],
        block_start: int,
        block_end: int,
        max_remove_e: float,
    ) -> float:
        """Scale down positive extrusion deltas inside one flush block."""
        moves: list[tuple[int, float]] = []
        for offset in range(block_start, block_end):
            line_index = layer.start_line + offset
            line = layer_lines[offset]
            if parse_command(line) not in MOVE_COMMANDS:
                continue
            params = parse_params(line)
            if "E" not in params:
                continue
            state = document.state_at(line_index)
            delta_e = (
                params["E"] - state.abs_e if state.absolute else params["E"]
            )
            if delta_e > 0.0:
                moves.append((offset, delta_e))
        total_e = sum(delta for _offset, delta in moves)
        if total_e <= 0.0:
            return 0.0
        removed_e = min(max_remove_e, total_e)
        scale = (total_e - removed_e) / total_e
        physical_e: float | None = None
        last_original_target = 0.0
        absolute_mode = False
        for offset, original_delta in moves:
            line_index = layer.start_line + offset
            line = layer_lines[offset]
            params = parse_params(line)
            state = document.state_at(line_index)
            absolute_mode = state.absolute
            new_delta = original_delta * scale
            if absolute_mode:
                if physical_e is None:
                    physical_e = state.abs_e
                physical_e += new_delta
                new_e_value = physical_e
                last_original_target = params["E"]
            else:
                new_e_value = new_delta
            layer_lines[offset] = E_WORD_RE.sub(
                f"E{new_e_value:.5f}", line, count=1
            )
        if absolute_mode and removed_e > 0.0:
            resync = f"{G92_SET_POSITION} E{last_original_target:.5f}"
            layer_lines.insert(block_end, resync)
        return removed_e

    def insertion_index(self, layer_lines: list[str]) -> int:
        """Place tower code right after the final FLUSH_END, else at end."""
        last_end = -1
        for line_index, line in enumerate(layer_lines):
            if line.strip() == FLUSH_END:
                last_end = line_index
        if last_end >= 0:
            return last_end + 1
        return len(layer_lines)
