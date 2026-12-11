"""Generic multi-extruder dialect: T<n> / ``; CP TOOLCHANGE`` swaps."""

from __future__ import annotations

import re

from ..config import TowerConfig
from ..gcode_parser import GcodeDocument, Layer, parse_command
from .base import FlushDialect

TOOLCHANGE_RE = re.compile(r"^T(\d+)\b")
CP_TOOLCHANGE_MARKER = "; CP TOOLCHANGE"


class GenericMMUDialect(FlushDialect):
    """Injects a configurable purge volume per toolchange into the tower."""

    name = "generic_mmu"

    def __init__(self, purge_volume_mm3: float | None = None) -> None:
        self._override_volume = purge_volume_mm3

    def _toolchange_offsets(self, layer_lines: list[str]) -> list[int]:
        t_offsets: list[int] = []
        cp_offsets: list[int] = []
        for line_index, line in enumerate(layer_lines):
            stripped = line.strip()
            if stripped.upper().startswith(CP_TOOLCHANGE_MARKER.upper()):
                cp_offsets.append(line_index)
                continue
            command = parse_command(line)
            if command and TOOLCHANGE_RE.match(command):
                t_offsets.append(line_index)
        return t_offsets if t_offsets else cp_offsets

    def layer_demands(
        self,
        document: GcodeDocument,
        config: TowerConfig,
    ) -> dict[int, float]:
        volume = (
            self._override_volume
            if self._override_volume is not None
            else config.purge_volume_mm3
        )
        demands: dict[int, float] = {}
        for layer in document.layers:
            layer_lines = document.lines[layer.start_line:layer.end_line]
            swap_count = len(self._toolchange_offsets(layer_lines))
            if swap_count > 0:
                demands[layer.index] = swap_count * volume
        return demands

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
        return layer_lines, target_mm3

    def insertion_index(self, layer_lines: list[str]) -> int:
        """Place tower code just after the last toolchange in the layer."""
        offsets = self._toolchange_offsets(layer_lines)
        if offsets:
            return offsets[-1] + 1
        return len(layer_lines)
