"""Tower settings and defaults for the Adaptive Purge Tower plugin."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

PLACEMENT_AUTO = "auto"
PLACEMENT_MANUAL = "manual"

OVERFLOW_CHUTE = "chute"
OVERFLOW_WARN = "warn"

DEFAULT_BED_X_MM = 256.0
DEFAULT_BED_Y_MM = 256.0
DEFAULT_WIDTH_MM = 30.0
DEFAULT_DEPTH_MM = 30.0
DEFAULT_WALL_COUNT = 2
DEFAULT_MIN_INFILL_PCT = 8.0
DEFAULT_MAX_INFILL_PCT = 95.0
DEFAULT_MAX_MODEL_INFILL_PCT = 95.0
DEFAULT_LINE_WIDTH_MM = 0.45
DEFAULT_FILAMENT_DIAMETER_MM = 1.75
DEFAULT_MAX_VOLUMETRIC_SPEED = 12.0
DEFAULT_PRINT_SPEED_MM_S = 200.0
DEFAULT_CLEARANCE_MM = 5.0
DEFAULT_RETRACT_LENGTH_MM = 1.0
DEFAULT_RETRACT_SPEED_MM_S = 35.0
DEFAULT_Z_HOP_MM = 0.0
DEFAULT_PURGE_VOLUME_MM3 = 120.0
FLUSH_OBJECT_MARKER = "(flush)"
INFILL_OBJECT_MARKER = "(infill)"
VALID_PLACEMENTS = (PLACEMENT_AUTO, PLACEMENT_MANUAL)
VALID_OVERFLOW_POLICIES = (OVERFLOW_CHUTE, OVERFLOW_WARN)


@dataclass
class TowerConfig:
    """Settings controlling tower geometry, density and purge diversion."""

    placement: str = PLACEMENT_AUTO
    x: float = 0.0
    y: float = 0.0
    width: float = DEFAULT_WIDTH_MM
    depth: float = DEFAULT_DEPTH_MM
    wall_count: int = DEFAULT_WALL_COUNT
    min_infill_pct: float = DEFAULT_MIN_INFILL_PCT
    max_infill_pct: float = DEFAULT_MAX_INFILL_PCT
    max_model_infill_pct: float = DEFAULT_MAX_MODEL_INFILL_PCT
    line_width: float = DEFAULT_LINE_WIDTH_MM
    filament_diameter: float = DEFAULT_FILAMENT_DIAMETER_MM
    layer_height: float = 0.2
    max_volumetric_speed: float = DEFAULT_MAX_VOLUMETRIC_SPEED
    print_speed: float = DEFAULT_PRINT_SPEED_MM_S
    clearance: float = DEFAULT_CLEARANCE_MM
    retract_length: float = DEFAULT_RETRACT_LENGTH_MM
    retract_speed: float = DEFAULT_RETRACT_SPEED_MM_S
    z_hop: float = DEFAULT_Z_HOP_MM
    overflow_policy: str = OVERFLOW_CHUTE
    bed_x: float = DEFAULT_BED_X_MM
    bed_y: float = DEFAULT_BED_Y_MM
    purge_volume_mm3: float = DEFAULT_PURGE_VOLUME_MM3
    travel_speed: float = 300.0
    flush_object_marker: str = FLUSH_OBJECT_MARKER
    infill_object_marker: str = INFILL_OBJECT_MARKER

    def __post_init__(self) -> None:
        if self.placement not in VALID_PLACEMENTS:
            raise ValueError(f"placement must be one of {VALID_PLACEMENTS}")
        if self.overflow_policy not in VALID_OVERFLOW_POLICIES:
            raise ValueError(
                f"overflow_policy must be one of {VALID_OVERFLOW_POLICIES}"
            )
        if self.min_infill_pct <= 0.0 or self.min_infill_pct > self.max_infill_pct:
            raise ValueError("min_infill_pct must be in (0, max_infill_pct]")
        if self.max_infill_pct > 100.0:
            raise ValueError("max_infill_pct cannot exceed 100")
        if self.max_model_infill_pct <= 0.0 or self.max_model_infill_pct > 100.0:
            raise ValueError("max_model_infill_pct must be in (0, 100]")
        if self.width <= 0.0 or self.depth <= 0.0:
            raise ValueError("tower width/depth must be positive")

    @property
    def filament_area_mm2(self) -> float:
        radius = self.filament_diameter / 2.0
        return math.pi * radius * radius

    @property
    def interior_width(self) -> float:
        return self.width - (2.0 * self.wall_count * self.line_width)

    @property
    def interior_depth(self) -> float:
        return self.depth - (2.0 * self.wall_count * self.line_width)

    @property
    def interior_area_mm2(self) -> float:
        return self.interior_width * self.interior_depth

    def mm3_to_e(self, volume_mm3: float) -> float:
        return volume_mm3 / self.filament_area_mm2

    def e_to_mm3(self, e_mm: float) -> float:
        return e_mm * self.filament_area_mm2

    def capped_feedrate_mm_min(self, layer_height: float) -> float:
        volumetric_limit = self.max_volumetric_speed / (
            self.line_width * layer_height
        )
        return min(self.print_speed, volumetric_limit) * 60.0


MODE_BOX = "box"
MODE_OBJECT = "object"
MODE_NONE = "none"

OVERFLOW_EPSILON_MM3 = 0.5


@dataclass
class ProcessSummary:
    """Statistics returned after transforming a G-code file."""

    mode: str = MODE_BOX
    placed: bool = True
    object_name: str = ""
    tower_x: float = 0.0
    tower_y: float = 0.0
    width: float = 0.0
    depth: float = 0.0
    swap_layers: int = 0
    total_diverted_mm3: float = 0.0
    total_overflow_mm3: float = 0.0
    layer_count: int = 0
    warnings: list[str] = field(default_factory=list)
    total_demand_mm3: float = 0.0
    overflow_layers: int = 0
    per_object_mm3: dict[str, float] = field(default_factory=dict)
    per_object_capacity_mm3: dict[str, float] = field(default_factory=dict)
    report_lines: list[str] = field(default_factory=list)
    recommendation: str = ""
    recommendation_options: list = field(default_factory=list)
