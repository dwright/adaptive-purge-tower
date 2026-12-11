"""Abstract printer-dialect interface for flush/toolchange handling."""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..config import TowerConfig
from ..gcode_parser import GcodeDocument, Layer


class FlushDialect(ABC):
    """Maps printer-specific toolchange syntax to purge demand/diversion."""

    name: str = "abstract"

    @abstractmethod
    def layer_demands(
        self,
        document: GcodeDocument,
        config: TowerConfig,
    ) -> dict[int, float]:
        """Return {layer_index: required purge volume in mm3}."""

    @abstractmethod
    def divert_flush(
        self,
        document: GcodeDocument,
        layer: Layer,
        target_mm3: float,
        config: TowerConfig,
    ) -> tuple[list[str], float]:
        """Trim up to target_mm3 of flush extrusion from the layer's lines.

        Returns the replacement lines for the layer's original line range
        and the mm3 actually diverted into the tower.  Must never modify
        cut, retract, load or wipe moves.
        """

    def insertion_index(self, layer_lines: list[str]) -> int:
        """Line offset inside the (post-diversion) layer for tower code."""
        return len(layer_lines)
