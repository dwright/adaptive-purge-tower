# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Adaptive Purge Tower"
# version = "0.1.1"
# description = "Adaptive-density purge tower that diverts toolchange flush into an on-bed tower."
# ///

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from dataclasses import dataclass, field
import logging
import math
import os
import re
import sys
import tempfile


# ==== core/config.py ====

"""Tower settings and defaults for the Adaptive Purge Tower plugin."""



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


# ==== core/geometry.py ====

"""Polygon helpers for footprint reconstruction and scanline clipping."""



Point = tuple[float, float]
Polygon = list[Point]

MAX_MITER_FACTOR = 3.0


def shoelace_area(polygon: Polygon) -> float:
    """Signed area (positive = counter-clockwise)."""
    total = 0.0
    count = len(polygon)
    for index in range(count):
        x1, y1 = polygon[index]
        x2, y2 = polygon[(index + 1) % count]
        total += (x1 * y2) - (x2 * y1)
    return total / 2.0


def point_in_polygon(x: float, y: float, polygon: Polygon) -> bool:
    """Even-odd containment via horizontal ray casting."""
    inside = False
    count = len(polygon)
    for index in range(count):
        x1, y1 = polygon[index]
        x2, y2 = polygon[(index + 1) % count]
        if (y1 > y) == (y2 > y):
            continue
        x_cross = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
        if x < x_cross:
            inside = not inside
    return inside


def point_in_region(x: float, y: float, polygons: list[Polygon]) -> bool:
    """True when the point has odd containment depth over all polygons."""
    crossings = sum(
        1 for polygon in polygons if point_in_polygon(x, y, polygon)
    )
    return crossings % 2 == 1


def _point_segment_distance(
    px: float, py: float, ax: float, ay: float, bx: float, by: float
) -> float:
    dx, dy = bx - ax, by - ay
    length_sq = dx * dx + dy * dy
    if length_sq == 0.0:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / length_sq
    t = max(0.0, min(1.0, t))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def polygon_distance(child: Polygon, parent: Polygon) -> float:
    """Min distance from child vertices to the parent's edges."""
    best = math.inf
    count = len(parent)
    for px, py in child:
        for index in range(count):
            ax, ay = parent[index]
            bx, by = parent[(index + 1) % count]
            best = min(best, _point_segment_distance(px, py, ax, ay, bx, by))
    return best


def loop_depth(polygon: Polygon, others: list[Polygon]) -> int:
    """How many other loops contain this polygon's first vertex."""
    x, y = polygon[0]
    return sum(
        1
        for other in others
        if other is not polygon and point_in_polygon(x, y, other)
    )


def inset_polygon(polygon: Polygon, distance: float) -> Polygon:
    """Shrink a closed loop toward its interior by ``distance`` mm."""
    count = len(polygon)
    clockwise = shoelace_area(polygon) < 0.0
    result: Polygon = []
    for index in range(count):
        x_prev, y_prev = polygon[(index - 1) % count]
        x_here, y_here = polygon[index]
        x_next, y_next = polygon[(index + 1) % count]
        normals: list[Point] = []
        for ax, ay, bx, by in (
            (x_prev, y_prev, x_here, y_here),
            (x_here, y_here, x_next, y_next),
        ):
            ex, ey = bx - ax, by - ay
            length = math.hypot(ex, ey) or 1.0
            if clockwise:
                normals.append((ey / length, -ex / length))
            else:
                normals.append((-ey / length, ex / length))
        nx = normals[0][0] + normals[1][0]
        ny = normals[0][1] + normals[1][1]
        norm = math.hypot(nx, ny)
        if norm == 0.0:
            result.append((x_here, y_here))
            continue
        nx, ny = nx / norm, ny / norm
        miter = min(MAX_MITER_FACTOR, 1.0 / max(norm / 2.0, 0.5))
        result.append(
            (x_here + nx * distance * miter, y_here + ny * distance * miter)
        )
    return result


def scanline_intervals(
    polygons: list[Polygon], position: float, horizontal: bool
) -> list[tuple[float, float]]:
    """Intersect a scanline (y=pos horizontal, x=pos vertical) with the
    even-odd region; return sorted inside intervals."""
    crossings: list[float] = []
    for polygon in polygons:
        count = len(polygon)
        for index in range(count):
            a1, b1 = polygon[index]
            a2, b2 = polygon[(index + 1) % count]
            if not horizontal:
                a1, b1, a2, b2 = b1, a1, b2, a2
            if (b1 > position) == (b2 > position):
                continue
            cross = a1 + (position - b1) * (a2 - a1) / (b2 - b1)
            crossings.append(cross)
    crossings.sort()
    return [
        (crossings[index], crossings[index + 1])
        for index in range(0, len(crossings) - 1, 2)
    ]


def region_bounds(polygons: list[Polygon]) -> tuple[float, float, float, float]:
    xs = [x for polygon in polygons for x, _y in polygon]
    ys = [y for polygon in polygons for _x, y in polygon]
    return min(xs), min(ys), max(xs), max(ys)


# ==== core/gcode_parser.py ====

"""G-code layer segmentation, extrusion state tracking and bed scanning."""




COMMAND_RE = re.compile(r"^([GMT]\d+)")
WORD_RE = re.compile(r"([A-Z])(-?\d*\.?\d+)")
BED_DIM_LINE_RE = re.compile(
    r"(?:bed_(?:size|shape|dimensions)|printable_area)\s*[:=]", re.IGNORECASE
)
FLUSH_START_MARKER = "; FLUSH_START"
FLUSH_END_MARKER = "; FLUSH_END"
BED_PAIR_RE = re.compile(r"(\d+(?:\.\d+)?)x(\d+(?:\.\d+)?)")

CHANGE_LAYER_MARKER = "; CHANGE_LAYER"
Z_HEIGHT_MARKER = "; Z_HEIGHT:"
LAYER_HEIGHT_MARKER = "; LAYER_HEIGHT:"
BAMBU_LAYER_MARKER = ";LAYER_CHANGE"
OBJECT_START_RE = re.compile(r"^; printing object (.*) id:(\d+) copy (\d+)")
OBJECT_STOP_RE = re.compile(
    r"^; stop printing object .* id:\d+ copy \d+"
)
# "; start/stop printing object, unique label id: N" blocks nest inside
# object blocks and only label extrusion regions; they do not change the
# owning object.
FEATURE_RE = re.compile(r"^; ?(?:FEATURE|TYPE)\s*:\s*(.+?)\s*$")
WALL_FEATURES = ("Outer wall", "Inner wall", "Overhang wall")
LOOP_CLOSE_TOLERANCE_MM = 0.35
MIN_INTERIOR_AREA_MM2 = 4.0
MIN_LOOP_SEGMENTS = 3
WALL_STEP_MIN_AREA_RATIO = 0.2
WALL_CHAIN_GAP_FACTOR = 2.0

M82_ABSOLUTE_E = "M82"
M83_RELATIVE_E = "M83"
G90_ABSOLUTE_POSITIONING = "G90"
G91_RELATIVE_POSITIONING = "G91"
G92_SET_POSITION = "G92"
G21_MILLIMETERS = "G21"
MOVE_COMMANDS = ("G0", "G1", "G2", "G3")


class TowerPlacementError(RuntimeError):
    """Raised when no bed margin can hold the tower footprint."""


@dataclass
class Layer:
    """A contiguous block of G-code lines printed at one Z height."""

    index: int
    z_height: float
    layer_height: float
    start_line: int
    end_line: int


@dataclass
class ExtrusionState:
    """Extrusion mode and absolute position at a point in the file."""

    absolute: bool
    abs_e: float
    z: float | None = None
    x: float | None = None
    y: float | None = None


@dataclass
class BedBounds:
    """Axis-aligned bounding box of on-bed extrusion moves."""

    min_x: float
    min_y: float
    max_x: float
    max_y: float


@dataclass
class ExtrusionSegment:
    """A single extruding move: start point, end point, E delta."""

    x0: float
    y0: float
    x1: float
    y1: float
    delta_e: float


@dataclass
class ObjectFootprint:
    """Flush-object interior region for one layer (innermost wall loops)."""

    object_keys: list[tuple[int, int]]
    loops: list[list[tuple[float, float]]]

    def interior_area(self) -> float:
        """Even-odd region area: parity-selected loop areas alternate sign."""
        total = 0.0
        for index, polygon in enumerate(self.loops):
            depth = loop_depth(polygon, self.loops)
            sign = 1.0 if depth % 2 == 0 else -1.0
            total += sign * abs(shoelace_area(polygon))
        return abs(total)

    def contains(self, x: float, y: float) -> bool:
        return point_in_region(x, y, self.loops)


@dataclass
class GcodeDocument:
    """Parsed G-code: raw lines, layers and per-line extrusion state."""

    lines: list[str]
    layers: list[Layer]
    states: list[ExtrusionState]
    bed_x: float
    bed_y: float
    bounds: BedBounds | None
    uses_absolute_e: bool = field(default=True)
    line_features: list[str | None] = field(default_factory=list)
    line_objects: list[tuple[int, int, str] | None] = field(
        default_factory=list
    )
    line_segments: list[ExtrusionSegment | None] = field(default_factory=list)
    objects: dict[tuple[int, int], str] = field(default_factory=dict)

    def state_at(self, line_index: int) -> ExtrusionState:
        return self.states[line_index]


def _comment_stripped(line: str) -> str:
    code, _, _comment = line.partition(";")
    return code.strip()


def _words_of(line: str) -> dict[str, float]:
    return {letter: float(value) for letter, value in WORD_RE.findall(line)}


def parse_command(line: str) -> str | None:
    match = COMMAND_RE.match(_comment_stripped(line))
    return match.group(1) if match else None


def parse_params(line: str) -> dict[str, float]:
    return _words_of(_comment_stripped(line))


def detect_bed_size(lines: list[str]) -> tuple[float, float] | None:
    for line in lines:
        if not BED_DIM_LINE_RE.search(line):
            continue
        pairs = BED_PAIR_RE.findall(line)
        if pairs:
            return (
                max(float(x) for x, _y in pairs),
                max(float(y) for _x, y in pairs),
            )
    return None


def split_layers(lines: list[str]) -> list[Layer]:
    """Split lines into layers on OrcaSlicer/Bambu layer markers."""
    layers: list[Layer] = []
    current_start: int | None = None
    current_z = 0.0
    current_height = 0.0
    for line_index, line in enumerate(lines):
        stripped = line.strip()
        upper = stripped.upper()
        if upper.startswith(Z_HEIGHT_MARKER) or upper.startswith(";Z:"):
            _, _, value = stripped.partition(":")
            try:
                current_z = float(value.strip())
            except ValueError:
                pass
        elif upper.startswith(LAYER_HEIGHT_MARKER):
            _, _, value = stripped.partition(":")
            try:
                current_height = float(value.strip())
            except ValueError:
                pass
        elif upper.startswith(CHANGE_LAYER_MARKER) or upper.startswith(
            BAMBU_LAYER_MARKER.upper()
        ):
            if current_start is not None:
                layers.append(
                    Layer(
                        index=len(layers),
                        z_height=current_z,
                        layer_height=current_height,
                        start_line=current_start,
                        end_line=line_index,
                    )
                )
            current_z = 0.0
            current_height = 0.0
            current_start = line_index
    if current_start is not None:
        layers.append(
            Layer(
                index=len(layers),
                z_height=current_z,
                layer_height=current_height,
                start_line=current_start,
                end_line=len(lines),
            )
        )
    return layers


def _scan_states(
    lines: list[str],
    bounds_mask: list[bool] | None,
) -> tuple[list[ExtrusionState], list[tuple[float, float, float]]]:
    """Track E mode/position per line and collect extruding XY points."""
    states: list[ExtrusionState] = []
    points: list[tuple[float, float, float]] = []
    features: list[str | None] = []
    objects: list[tuple[int, int, str] | None] = []
    segments: list[ExtrusionSegment | None] = []
    object_names: dict[tuple[int, int], str] = {}
    absolute = True
    abs_e = 0.0
    current_x: float | None = None
    current_y: float | None = None
    current_feature: str | None = None
    current_object: tuple[int, int, str] | None = None
    positioning_absolute = True
    current_z: float | None = None
    for line_index, line in enumerate(lines):
        states.append(
            ExtrusionState(
                absolute=absolute,
                abs_e=abs_e,
                z=current_z,
                x=current_x,
                y=current_y,
            )
        )
        collect_point = bounds_mask is None or bounds_mask[line_index]
        stripped = line.strip()
        object_match = OBJECT_START_RE.match(stripped)
        if object_match:
            object_id = int(object_match.group(2))
            copy_index = int(object_match.group(3))
            current_object = (object_id, copy_index, object_match.group(1))
            object_names[(object_id, copy_index)] = object_match.group(1)
        elif OBJECT_STOP_RE.match(stripped):
            current_object = None
        feature_match = FEATURE_RE.match(stripped)
        if feature_match:
            current_feature = feature_match.group(1)
        features.append(current_feature)
        objects.append(current_object)
        segments.append(None)
        command = parse_command(line)
        if command is None:
            continue
        if command == M82_ABSOLUTE_E:
            absolute = True
            continue
        if command == M83_RELATIVE_E:
            absolute = False
            continue
        if command == G90_ABSOLUTE_POSITIONING:
            positioning_absolute = True
            continue
        if command == G91_RELATIVE_POSITIONING:
            positioning_absolute = False
            continue
        params = parse_params(line)
        if command == G92_SET_POSITION:
            if "E" in params:
                abs_e = params["E"]
            if "Z" in params:
                current_z = params["Z"]
            continue
        if command not in MOVE_COMMANDS:
            continue
        prev_x, prev_y = current_x, current_y
        if "X" in params:
            current_x = params["X"]
        if "Y" in params:
            current_y = params["Y"]
        if "Z" in params:
            if positioning_absolute or current_z is None:
                current_z = params["Z"]
            else:
                current_z += params["Z"]
        if "E" not in params:
            continue
        e_value = params["E"]
        if absolute:
            delta_e = e_value - abs_e
            abs_e = e_value
        else:
            delta_e = e_value
            abs_e += e_value
        if (
            delta_e > 0.0
            and collect_point
            and current_x is not None
            and current_y is not None
        ):
            points.append((current_x, current_y, delta_e))
        if (
            delta_e > 0.0
            and current_x is not None
            and current_y is not None
            and prev_x is not None
            and prev_y is not None
        ):
            segments[line_index] = ExtrusionSegment(
                x0=prev_x, y0=prev_y, x1=current_x, y1=current_y,
                delta_e=delta_e,
            )
    return states, points, features, objects, segments, object_names


def scan_bed_bounds(
    points: list[tuple[float, float, float]],
    bed_x: float,
    bed_y: float,
) -> BedBounds | None:
    """Bounding box of extrusions inside the printable bed area."""
    on_bed = [
        (x, y)
        for x, y, _e in points
        if 0.0 <= x <= bed_x and 0.0 <= y <= bed_y
    ]
    if not on_bed:
        return None
    xs = [x for x, _y in on_bed]
    ys = [y for _x, y in on_bed]
    return BedBounds(
        min_x=min(xs), min_y=min(ys), max_x=max(xs), max_y=max(ys)
    )


def parse_gcode(text: str, config: TowerConfig) -> GcodeDocument:
    lines = text.splitlines()
    detected = detect_bed_size(lines)
    bed_x, bed_y = detected if detected else (config.bed_x, config.bed_y)
    layers = split_layers(lines)
    # Bounds scan covers only lines inside layers: start/end G-code purge
    # lines and toolchange flush blocks are not part of the model footprint.
    bounds_mask = [False] * len(lines)
    for layer in layers:
        for line_index in range(layer.start_line, layer.end_line):
            bounds_mask[line_index] = True
    in_flush = False
    for line_index, line in enumerate(lines):
        stripped = line.strip()
        if stripped == FLUSH_START_MARKER:
            in_flush = True
        if in_flush:
            bounds_mask[line_index] = False
        if stripped == FLUSH_END_MARKER:
            in_flush = False
    states, points, features, objects, segments, object_names = _scan_states(
        lines, bounds_mask
    )
    bounds = scan_bed_bounds(points, bed_x, bed_y)
    uses_absolute = any(state.absolute for state in states)
    return GcodeDocument(
        lines=lines,
        layers=layers,
        states=states,
        bed_x=bed_x,
        bed_y=bed_y,
        bounds=bounds,
        uses_absolute_e=uses_absolute,
        line_features=features,
        line_objects=objects,
        line_segments=segments,
        objects=object_names,
    )


def find_flush_objects(
    document: GcodeDocument, marker: str
) -> dict[tuple[int, int], str]:
    """Object (id, copy) keys whose names contain the flush marker."""
    needle = marker.lower()
    return {
        key: name
        for key, name in document.objects.items()
        if needle in name.lower()
    }


def find_marked_objects(
    document: GcodeDocument, config: TowerConfig
) -> dict[tuple[int, int], tuple[str, str]]:
    """Object (id, copy) keys -> (name, kind) for marked objects.

    ``kind`` is ``"flush"`` for names containing the flush marker and
    ``"infill"`` for names containing the infill marker; a name with
    both counts as flush.  Unmarked objects are never returned.
    """
    flush_needle = config.flush_object_marker.lower()
    infill_needle = config.infill_object_marker.lower()
    marked: dict[tuple[int, int], tuple[str, str]] = {}
    for key, name in document.objects.items():
        lowered = name.lower()
        if flush_needle in lowered:
            marked[key] = (name, "flush")
        elif infill_needle in lowered:
            marked[key] = (name, "infill")
    return marked


def object_infill_volume_mm3(
    document: GcodeDocument,
    layer: Layer,
    object_key: tuple[int, int],
    config: TowerConfig,
) -> float:
    """Volume the object's own toolpaths already extrude on a layer.

    Counts every extrusion owned by the object whose feature is not a
    wall (sparse/solid/gap infill, top/bottom skin, bridges, ironing);
    this space is unavailable for added adaptive infill.
    """
    e_mm = 0.0
    for line_index in range(layer.start_line, layer.end_line):
        segment = document.line_segments[line_index]
        owner = document.line_objects[line_index]
        feature = document.line_features[line_index]
        if (
            segment is None
            or owner is None
            or owner[:2] != object_key
            or feature in WALL_FEATURES
        ):
            continue
        e_mm += segment.delta_e
    return config.e_to_mm3(e_mm)


def _infill_boundary_loops(
    loops: list[list[tuple[float, float]]], config: TowerConfig
) -> list[list[tuple[float, float]]]:
    """Material-side wall loop of every wall chain, inset into the material.

    Nested loops of the same winding within ``WALL_CHAIN_GAP_FACTOR`` line
    widths form one chain; separate islands never share a chain.  Walls of one boundary share a winding and a hole
    winds opposite to the contour around it, so a close-by cavity wall
    never joins the outer chain.  The largest loop sets the contour
    winding: contour chains keep their innermost wall loop (shrunk), hole chains
    keep their largest loop (grown), so the region never covers hole
    walls or the cavity.
    """
    chain_gap = config.line_width * WALL_CHAIN_GAP_FACTOR
    half_width = config.line_width / 2.0
    areas = [shoelace_area(loop) for loop in loops]
    contour_positive = areas[max(range(len(loops)), key=lambda i: abs(areas[i]))] > 0.0
    chain_of = list(range(len(loops)))

    def _root(index: int) -> int:
        while chain_of[index] != index:
            chain_of[index] = chain_of[chain_of[index]]
            index = chain_of[index]
        return index

    for first in range(len(loops)):
        for second in range(first + 1, len(loops)):
            if (
                (areas[first] > 0.0) == (areas[second] > 0.0)
                and _root(first) != _root(second)
                and (
                    point_in_polygon(*loops[first][0], loops[second])
                    or point_in_polygon(*loops[second][0], loops[first])
                )
                and min(
                    polygon_distance(loops[first], loops[second]),
                    polygon_distance(loops[second], loops[first]),
                ) <= chain_gap
            ):
                chain_of[_root(second)] = _root(first)
    chains: dict[int, list[int]] = {}
    for index in range(len(loops)):
        chains.setdefault(_root(index), []).append(index)
    boundary: list[list[tuple[float, float]]] = []
    for members in chains.values():
        is_contour = (areas[members[0]] > 0.0) == contour_positive
        by_area = sorted(members, key=lambda i: -abs(areas[i]))
        pick = by_area[0]
        if is_contour:
            for index in by_area[1:]:
                if (
                    abs(areas[index]) >= WALL_STEP_MIN_AREA_RATIO * abs(areas[pick])
                    and point_in_polygon(*loops[index][0], loops[pick])
                ):
                    pick = index
        distance = half_width if is_contour else -half_width
        boundary.append(inset_polygon(loops[pick], distance))
    return boundary


def build_footprint(
    document: GcodeDocument,
    layer: Layer,
    object_key: tuple[int, int],
    config: TowerConfig,
) -> ObjectFootprint | None:
    """Reconstruct the flush objects' interior region for one layer.

    Wall loops come from consecutive extrusion runs under ``Outer wall``,
    ``Inner wall`` and ``Overhang wall`` features of the object; a loop
    may be interrupted by travel or toolchange moves but not by another
    extrusion of the same object.  ``_infill_boundary_loops`` then picks
    the material-side wall of each contour and hole chain, and the
    interior is the even-odd region over those loops.
    """
    runs: list[list[ExtrusionSegment]] = []
    current_run: list[ExtrusionSegment] | None = None
    for line_index in range(layer.start_line, layer.end_line):
        segment = document.line_segments[line_index]
        owner = document.line_objects[line_index]
        feature = document.line_features[line_index]
        stripped = document.lines[line_index].strip()
        is_wall_extrusion = (
            segment is not None
            and owner is not None
            and owner[:2] == object_key
            and feature in WALL_FEATURES
        )
        if not is_wall_extrusion:
            if (
                segment is not None
                and owner is not None
                and owner[:2] == object_key
            ):
                current_run = None
            continue
        if current_run is not None:
            last = current_run[-1]
            first = current_run[0]
            if (
                math.hypot(segment.x0 - last.x1, segment.y0 - last.y1)
                > LOOP_CLOSE_TOLERANCE_MM
                or (
                    len(current_run) >= MIN_LOOP_SEGMENTS
                    and math.hypot(last.x1 - first.x0, last.y1 - first.y0)
                    <= LOOP_CLOSE_TOLERANCE_MM
                )
            ):
                current_run = None
        if current_run is None:
            current_run = []
            runs.append(current_run)
        current_run.append(segment)
    min_loop_area = config.line_width * config.line_width
    loops: list[list[tuple[float, float]]] = []
    for run in runs:
        if len(run) < 3:
            continue
        points = [(seg.x0, seg.y0) for seg in run]
        last = run[-1]
        points.append((last.x1, last.y1))
        if (
            math.hypot(points[0][0] - points[-1][0],
                       points[0][1] - points[-1][1])
            > LOOP_CLOSE_TOLERANCE_MM
        ):
            continue
        loop = points[:-1]
        if abs(shoelace_area(loop)) < min_loop_area:
            continue
        loops.append(loop)
    if not loops:
        return None
    shrunk = _infill_boundary_loops(loops, config)
    footprint = ObjectFootprint(object_keys=[object_key], loops=shrunk)
    if footprint.interior_area() < MIN_INTERIOR_AREA_MM2:
        return None
    return footprint


def auto_place_tower(
    config: TowerConfig,
    bounds: BedBounds | None,
) -> tuple[float, float]:
    """Pick the first collision-free margin holding the tower footprint."""
    if config.placement == "manual":
        return config.x, config.y
    if bounds is None:
        return config.bed_x - config.width - config.clearance, config.clearance
    gap = config.clearance
    # Side strips span the full bed in the orthogonal axis: a strip already
    # separated by `gap` on one axis cannot collide on the other.  Corner
    # rectangles are separated from the bbox on both axes.
    candidates = (
        (bounds.max_x + gap, 0.0, config.bed_x, config.bed_y),
        (0.0, 0.0, bounds.min_x - gap, config.bed_y),
        (0.0, bounds.max_y + gap, config.bed_x, config.bed_y),
        (0.0, 0.0, config.bed_x, bounds.min_y - gap),
        (bounds.max_x + gap, bounds.max_y + gap, config.bed_x, config.bed_y),
        (0.0, bounds.max_y + gap, bounds.min_x - gap, config.bed_y),
        (bounds.max_x + gap, 0.0, config.bed_x, bounds.min_y - gap),
        (0.0, 0.0, bounds.min_x - gap, bounds.min_y - gap),
    )
    for region_min_x, region_min_y, region_max_x, region_max_y in candidates:
        usable_width = region_max_x - region_min_x
        usable_depth = region_max_y - region_min_y
        if usable_width >= config.width and usable_depth >= config.depth:
            place_x = min(region_min_x, config.bed_x - config.width)
            place_y = min(region_min_y, config.bed_y - config.depth)
            return max(place_x, 0.0), max(place_y, 0.0)
    raise TowerPlacementError(
        f"no collision-free margin for {config.width}x{config.depth} mm "
        f"tower with {gap:.1f} mm clearance on {config.bed_x}x"
        f"{config.bed_y} mm bed; model bounding box "
        f"({bounds.min_x:.1f},{bounds.min_y:.1f})-"
        f"({bounds.max_x:.1f},{bounds.max_y:.1f}); "
        f"set placement = 'manual' with x/y coordinates"
    )


# ==== core/dialects/base.py ====

"""Abstract printer-dialect interface for flush/toolchange handling."""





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


# ==== core/dialects/bambu_ams.py ====

"""Bambu Lab AMS dialect: M620/M621 toolchanges and FLUSH_START/END blocks."""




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


# ==== core/dialects/generic_mmu.py ====

"""Generic multi-extruder dialect: T<n> / ``; CP TOOLCHANGE`` swaps."""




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


# ==== core/planner.py ====

"""Per-layer purge demand -> infill density and overflow planning."""




DENSE_BAND_PCT = 50.0
TRANSITION_RAMP_PCT = 50.0


@dataclass
class ObjectAllocation:
    """Flush volume assigned to one named object on one layer."""

    object_key: tuple[int, int]
    object_name: str
    diverted_mm3: float
    density_pct: float
    capacity_mm3: float = 0.0


@dataclass
class LayerPlan:
    """Tower extrusion plan for a single layer."""

    layer_index: int
    z_height: float
    layer_height: float
    is_swap: bool
    demand_mm3: float
    diverted_mm3: float
    overflow_mm3: float
    target_density_pct: float
    allocations: list[ObjectAllocation] | None = None


def plan_layers(
    document: GcodeDocument,
    demands: dict[int, float],
    config: TowerConfig,
    interior_areas: dict[int, float] | None = None,
    object_areas: dict[int, dict[tuple[int, int], float]] | None = None,
    object_names: dict[tuple[int, int], str] | None = None,
    object_capacities: dict[int, dict[tuple[int, int], float]]
    | None = None,
) -> list[LayerPlan]:
    """Apply the section-4 formulas to every layer in the document.

    ``interior_areas`` overrides the fixed tower interior per layer
    (single-region mode); a missing or zero entry means that layer has
    no capacity, so all demand overflows.  ``object_areas`` maps each
    layer to ``{object_key: interior_area}`` for the named-object mode:
    demand is split across objects proportional to capacity (equal fill density).
    """
    plans: list[LayerPlan] = []
    for layer in document.layers:
        layer_height = layer.layer_height or config.layer_height
        demand_mm3 = demands.get(layer.index, 0.0)
        if object_areas is not None:
            plans.append(
                _plan_object_layer(
                    layer, demand_mm3, layer_height, config,
                    object_areas.get(layer.index, {}),
                    object_names or {},
                    (object_capacities or {}).get(layer.index),
                )
            )
            continue
        if interior_areas is None:
            interior_area = config.interior_area_mm2
        else:
            interior_area = interior_areas.get(layer.index, 0.0)
        v_max = (
            interior_area * layer_height * (config.max_infill_pct / 100.0)
        )
        if demand_mm3 <= 0.0:
            plans.append(
                LayerPlan(
                    layer_index=layer.index,
                    z_height=layer.z_height,
                    layer_height=layer_height,
                    is_swap=False,
                    demand_mm3=0.0,
                    diverted_mm3=0.0,
                    overflow_mm3=0.0,
                    target_density_pct=config.min_infill_pct,
                )
            )
            continue
        diverted_mm3 = min(demand_mm3, v_max)
        overflow_mm3 = max(0.0, demand_mm3 - v_max)
        if overflow_mm3 < OVERFLOW_EPSILON_MM3:
            overflow_mm3 = 0.0
        if interior_area > 0.0:
            raw_density = (
                diverted_mm3 / (interior_area * layer_height)
            ) * 100.0
        else:
            raw_density = config.min_infill_pct
        plans.append(
            LayerPlan(
                layer_index=layer.index,
                z_height=layer.z_height,
                layer_height=layer_height,
                is_swap=True,
                demand_mm3=demand_mm3,
                diverted_mm3=diverted_mm3,
                overflow_mm3=overflow_mm3,
                target_density_pct=max(config.min_infill_pct, raw_density),
            )
        )
    _apply_transition_ramp(plans, config)
    return plans


def _plan_object_layer(
    layer,
    demand_mm3: float,
    layer_height: float,
    config: TowerConfig,
    areas: dict[tuple[int, int], float],
    names: dict[tuple[int, int], str],
    capacities_mm3: dict[tuple[int, int], float] | None = None,
) -> LayerPlan:
    """Allocate demand across objects, proportional to capacity.

    Every object with wall area on this layer receives
    ``capacity_i * min(1, demand / total_capacity)`` mm3, so all
    objects are filled to the same density; demand beyond the combined
    capacity overflows to the chute.
    """
    v_layer = layer_height * (config.max_infill_pct / 100.0)
    capacities = [
        (
            key,
            (capacities_mm3 or {}).get(key, area * v_layer),
        )
        for key, area in areas.items()
        if area > 0.0
    ]
    total_capacity = sum(capacity for _, capacity in capacities)
    fill_fraction = (
        min(1.0, demand_mm3 / total_capacity)
        if total_capacity > 0.0 else 0.0
    )
    allocations: list[ObjectAllocation] = []
    diverted_total = 0.0
    for key, capacity in capacities:
        diverted = capacity * fill_fraction
        if diverted <= 0.0:
            continue
        density = (
            diverted / (areas[key] * layer_height)
        ) * 100.0
        allocations.append(
            ObjectAllocation(
                object_key=key,
                object_name=names.get(key, str(key)),
                diverted_mm3=diverted,
                density_pct=max(config.min_infill_pct, density),
                capacity_mm3=capacity,
            )
        )
        diverted_total += diverted
    remaining = demand_mm3 - diverted_total
    return LayerPlan(
        layer_index=layer.index,
        z_height=layer.z_height,
        layer_height=layer_height,
        is_swap=demand_mm3 > 0.0,
        demand_mm3=demand_mm3,
        diverted_mm3=diverted_total,
        overflow_mm3=(
            remaining if remaining >= OVERFLOW_EPSILON_MM3 else 0.0
        ),
        target_density_pct=(
            max(config.min_infill_pct, diverted_total
                / max(sum(areas.values()), 1e-9) / layer_height * 100.0)
            if demand_mm3 > 0.0 else config.min_infill_pct
        ),
        allocations=allocations,
    )


def _apply_transition_ramp(
    plans: list[LayerPlan],
    config: TowerConfig,
) -> None:
    """Lift a floor-density layer preceding a dense band for bridging."""
    for plan_index in range(1, len(plans)):
        plan = plans[plan_index]
        previous = plans[plan_index - 1]
        if (
            plan.target_density_pct > DENSE_BAND_PCT
            and previous.target_density_pct <= config.min_infill_pct
        ):
            previous.target_density_pct = max(
                previous.target_density_pct, TRANSITION_RAMP_PCT
            )


# ==== core/report.py ====

"""Waste accounting report and extra-object sizing recommendation."""




REPORT_TITLE = "; ===== Adaptive Purge Tower report ====="
REPORT_FOOTER = "; ===== end report ====="
FILAMENT_DENSITY_RE = re.compile(r";\s*filament_density\s*[:=]\s*([\d.,]+)")
HEADER_END_MARKER = "; HEADER_BLOCK_END"
COMMENT_PREFIX = "; "
HEIGHT_STEP_MM = 5.0
TOP_OVERFLOW_SHOWN = 5
DOMINANT_LAYER_SHARE = 0.5
COVERAGE_TARGETS_PCT = (50.0, 80.0, 95.0, 100.0)
BEST_VALUE_MIN_PCT = 80.0
AREA_SEARCH_STEPS = 60
MM3_PER_CM3 = 1000.0
NO_OBJECT_TEXT = "no additional object needed - all flush is absorbed"


@dataclass
class RecommendationOption:
    """One 'add another (flush) object' tradeoff for the report."""

    coverage_pct: float
    side_mm: float
    height_mm: float
    interior_area_mm2: float
    removed_mm3: float
    overall_removed_pct: float
    best_value: bool = False


def parse_filament_density(lines: list[str]) -> float | None:
    """First ``; filament_density`` value (g/cm3) from the header."""
    for line in lines:
        match = FILAMENT_DENSITY_RE.match(line.strip())
        if match:
            first = match.group(1).split(",")[0]
            try:
                return float(first)
            except ValueError:
                return None
    return None


def _covered_mm3(
    interior_area: float, plans: list[LayerPlan], v_factor: float
) -> float:
    return sum(
        min(
            plan.overflow_mm3,
            interior_area * plan.layer_height * v_factor,
        )
        for plan in plans
    )


def _object_side(interior_area: float, config: TowerConfig) -> float:
    """Square footprint side holding ``interior_area`` plus its walls."""
    return (
        math.sqrt(interior_area)
        + 2.0 * config.wall_count * config.line_width
    )


def recommendation_options(
    plans: list[LayerPlan], config: TowerConfig
) -> list[RecommendationOption]:
    """Sizing options covering 50/80/95/100% of the remaining overflow.

    Coverage of an object with ``interior_area`` on a layer is
    ``min(overflow_i, area*lh_i*max_pct/100)``; the object is assumed to
    span every layer up to the highest layer that has overflow.
    """
    overflow_layers = [
        plan for plan in plans
        if plan.overflow_mm3 >= OVERFLOW_EPSILON_MM3
    ]
    total_overflow = sum(plan.overflow_mm3 for plan in overflow_layers)
    total_demand = sum(plan.demand_mm3 for plan in plans)
    total_diverted = sum(plan.diverted_mm3 for plan in plans)
    if not overflow_layers or total_overflow <= 0.0:
        return []
    v_factor = config.max_infill_pct / 100.0
    full_area = max(
        plan.overflow_mm3 / (plan.layer_height * v_factor)
        for plan in overflow_layers
        if plan.layer_height > 0.0
    )
    height = max(plan.z_height for plan in overflow_layers)
    height = math.ceil(height / HEIGHT_STEP_MM) * HEIGHT_STEP_MM
    options: list[RecommendationOption] = []
    for coverage in COVERAGE_TARGETS_PCT:
        if coverage >= 100.0:
            area = full_area
        else:
            target = total_overflow * coverage / 100.0
            low, high = 0.0, full_area
            for _ in range(AREA_SEARCH_STEPS):
                mid = (low + high) / 2.0
                if _covered_mm3(mid, plans, v_factor) >= target:
                    high = mid
                else:
                    low = mid
            area = high
        removed = _covered_mm3(area, plans, v_factor)
        overall = (
            (total_diverted + removed) / total_demand * 100.0
            if total_demand > 0.0
            else 0.0
        )
        options.append(
            RecommendationOption(
                coverage_pct=coverage,
                side_mm=_object_side(area, config),
                height_mm=height,
                interior_area_mm2=area,
                removed_mm3=removed,
                overall_removed_pct=overall,
            )
        )
    deduped: dict[int, RecommendationOption] = {}
    for option in options:
        deduped[round(option.side_mm)] = option
    options = sorted(deduped.values(), key=lambda opt: opt.coverage_pct)
    viable = [
        option for option in options
        if option.coverage_pct >= BEST_VALUE_MIN_PCT
    ]
    if viable:
        best = min(viable, key=lambda opt: opt.side_mm)
        best.best_value = True
    return options


def _dominant_layer(
    plans: list[LayerPlan], total_overflow: float
) -> LayerPlan | None:
    """Top overflow layer when it alone holds most of the waste."""
    overflow_layers = [
        plan for plan in plans
        if plan.overflow_mm3 >= OVERFLOW_EPSILON_MM3
    ]
    if not overflow_layers or total_overflow <= 0.0:
        return None
    top = max(overflow_layers, key=lambda plan: plan.overflow_mm3)
    if top.overflow_mm3 / total_overflow > DOMINANT_LAYER_SHARE:
        return top
    return None


def _overflow_detail_lines(
    plans: list[LayerPlan], total_overflow: float
) -> list[str]:
    overflow_layers = sorted(
        (
            plan for plan in plans
            if plan.overflow_mm3 >= OVERFLOW_EPSILON_MM3
        ),
        key=lambda plan: plan.overflow_mm3,
        reverse=True,
    )
    lines = [
        f"{COMMENT_PREFIX}overflow layers:       {len(overflow_layers)}"
    ]
    for plan in overflow_layers[:TOP_OVERFLOW_SHOWN]:
        capacity = plan.demand_mm3 - plan.overflow_mm3
        lines.append(
            f"{COMMENT_PREFIX}  Z={plan.z_height:.2f}: "
            f"demand {plan.demand_mm3:.1f} mm3, "
            f"capacity {capacity:.1f} mm3, "
            f"short {plan.overflow_mm3:.1f} mm3"
        )
    dominant = _dominant_layer(plans, total_overflow)
    if dominant is not None:
        share = dominant.overflow_mm3 / total_overflow * 100.0
        lines.append(
            f"{COMMENT_PREFIX}note: {share:.0f}% of the remaining "
            f"waste is on Z={dominant.z_height:.2f}; extra capacity "
            "sized for that layer only helps there"
        )
    return lines


def _recommendation_lines(
    options: list[RecommendationOption],
    total_overflow: float,
    marker: str,
    dominant: LayerPlan | None,
) -> list[str]:
    if not options:
        return [f"{COMMENT_PREFIX}recommendation:      {NO_OBJECT_TEXT}"]
    driver = ""
    if dominant is not None:
        driver = (
            f"; sizes driven by the shortfall on "
            f"Z={dominant.z_height:.2f}"
        )
    lines = [
        f"{COMMENT_PREFIX}recommendation (remaining chute waste "
        f"{total_overflow:.0f} mm3{driver}; object name must contain "
        f"'{marker}'):"
    ]
    for option in options:
        tag = " [best value]" if option.best_value else ""
        lines.append(
            f"{COMMENT_PREFIX}  +1 object {option.side_mm:.0f} x "
            f"{option.side_mm:.0f} x {option.height_mm:.0f} mm -> "
            f"removes ~{option.coverage_pct:.0f}% of remaining "
            f"(overall {option.overall_removed_pct:.1f}% removed){tag}"
        )
    return lines


def _recommendation_summary(options: list[RecommendationOption]) -> str:
    if not options:
        return NO_OBJECT_TEXT
    best = next(
        (option for option in options if option.best_value),
        options[-1],
    )
    return (
        f"+1 object {best.side_mm:.0f} x {best.side_mm:.0f} x "
        f"{best.height_mm:.0f} mm removes ~{best.coverage_pct:.0f}% of "
        f"remaining chute waste; more options in the G-code report"
    )


def build_report(
    lines: list[str],
    plans: list[LayerPlan],
    summary: ProcessSummary,
    config: TowerConfig,
) -> ProcessSummary:
    """Fill summary accounting fields and produce ``; `` report lines."""
    total_demand = sum(plan.demand_mm3 for plan in plans)
    total_diverted = sum(plan.diverted_mm3 for plan in plans)
    total_overflow = sum(
        plan.overflow_mm3
        for plan in plans
        if plan.overflow_mm3 >= OVERFLOW_EPSILON_MM3
    )
    swap_layers = sum(1 for plan in plans if plan.is_swap)
    overflow_layers = sum(
        1 for plan in plans if plan.overflow_mm3 >= OVERFLOW_EPSILON_MM3
    )
    pct_removed = (
        total_diverted / total_demand * 100.0 if total_demand > 0.0 else 0.0
    )
    density_g_cm3 = parse_filament_density(lines)
    demand_text = f"{total_demand:.1f} mm3"
    diverted_text = f"{total_diverted:.1f} mm3"
    if density_g_cm3 is not None:
        demand_text += (
            f" (~{total_demand / MM3_PER_CM3 * density_g_cm3:.1f}"
            " g filament)"
        )
        diverted_text += (
            f" (~{total_diverted / MM3_PER_CM3 * density_g_cm3:.1f}"
            " g filament)"
        )
    options = recommendation_options(plans, config)
    report = [
        REPORT_TITLE,
        f"{COMMENT_PREFIX}flush demand:        {demand_text}",
        f"{COMMENT_PREFIX}diverted:            {diverted_text}",
        f"{COMMENT_PREFIX}remaining in chute:  {total_overflow:.1f} mm3",
        f"{COMMENT_PREFIX}chute waste removed: {pct_removed:.1f}%",
        f"{COMMENT_PREFIX}swap layers:         {swap_layers} "
        f"({overflow_layers} with chute overflow)",
    ]
    report.extend(_overflow_detail_lines(plans, total_overflow))
    if summary.per_object_mm3:
        for name, mm3 in summary.per_object_mm3.items():
            capacity = summary.per_object_capacity_mm3.get(name, 0.0)
            avg_pct = (
                mm3 / capacity * 100.0 if capacity > 0.0 else 0.0
            )
            report.append(
                f"{COMMENT_PREFIX}{name}: {mm3:.1f} mm3 absorbed "
                f"(avg {avg_pct:.0f}% of capacity)"
            )
    report.extend(
        _recommendation_lines(
            options,
            total_overflow,
            config.flush_object_marker,
            _dominant_layer(plans, total_overflow),
        )
    )
    report.append(REPORT_FOOTER)
    summary.total_demand_mm3 = total_demand
    summary.swap_layers = swap_layers
    summary.overflow_layers = overflow_layers
    summary.recommendation_options = options
    summary.recommendation = _recommendation_summary(options)
    summary.report_lines = report
    return summary


def report_insert_index(lines: list[str]) -> int:
    """Where to splice the report: after the header block, else line 1."""
    for index, line in enumerate(lines):
        if line.strip() == HEADER_END_MARKER:
            return index + 1
    return 1 if lines else 0


# ==== core/emitter.py ====

"""Perimeter + alternating rectilinear infill G-code generator."""




FEATURE_COMMENT = "; FEATURE: Adaptive Purge Tower"
END_COMMENT = "; END Adaptive Purge Tower"
OUTER_WALL_TYPE = "; TYPE:Outer wall"
SPARSE_INFILL_TYPE = "; TYPE:Sparse infill"
E_WORD_RE = re.compile(r"E(-?\d*\.?\d+)")
XY_PLACEHOLDER = 0.5
MM_PER_MINUTE = 60.0


def _segment_e(length_mm: float, config: TowerConfig, layer_height: float) -> float:
    return (
        length_mm * config.line_width * layer_height
    ) / config.filament_area_mm2


def _z_needs_descend(
    previous_z: float | None, layer_z: float
) -> bool:
    """Descend unless the nozzle is known to already be at layer Z."""
    return previous_z is None or abs(previous_z - layer_z) > 1e-9


def _z_needs_restore(
    previous_z: float | None, layer_z: float
) -> bool:
    return previous_z is not None and abs(previous_z - layer_z) > 1e-9


def emit_tower_layer(
    plan: LayerPlan,
    config: TowerConfig,
    origin_x: float,
    origin_y: float,
    previous_z: float | None = None,
) -> list[str]:
    """Emit one tower layer (M83-relative extrusion) as G-code lines.

    ``previous_z`` is the nozzle height at the insertion point; when it
    differs from the layer Z (e.g. the toolchange macro lifted the head),
    the block descends before extruding and restores it on exit.
    """
    layer_height = plan.layer_height
    feedrate = config.capped_feedrate_mm_min(layer_height)
    travel_feed = config.travel_speed * MM_PER_MINUTE
    retract_feed = config.retract_speed * MM_PER_MINUTE
    lines = [FEATURE_COMMENT]
    lines.append(f"G1 E-{config.retract_length:.3f} F{retract_feed:.0f}")
    if config.z_hop > 0.0:
        lines.append(f"G1 Z{plan.z_height + config.z_hop:.3f} F{travel_feed:.0f}")
    first_x = origin_x + config.line_width * XY_PLACEHOLDER
    first_y = origin_y + config.line_width * XY_PLACEHOLDER
    lines.append(f"G1 X{first_x:.3f} Y{first_y:.3f} F{travel_feed:.0f}")
    if config.z_hop > 0.0:
        lines.append(f"G1 Z{plan.z_height:.3f} F{travel_feed:.0f}")
    elif _z_needs_descend(previous_z, plan.z_height):
        lines.append(f"G1 Z{plan.z_height:.3f} F{travel_feed:.0f}")
    lines.append(f"G1 E{config.retract_length:.3f} F{retract_feed:.0f}")
    lines.extend(
        _emit_walls(plan, config, origin_x, origin_y, feedrate, travel_feed)
    )
    lines.extend(
        _emit_infill(plan, config, origin_x, origin_y, feedrate, travel_feed)
    )
    lines.append(f"G1 E-{config.retract_length:.3f} F{retract_feed:.0f}")
    if _z_needs_restore(previous_z, plan.z_height):
        lines.append(f"G1 Z{previous_z:.3f} F{travel_feed:.0f}")
    lines.append(END_COMMENT)
    return lines


def _emit_walls(
    plan: LayerPlan,
    config: TowerConfig,
    origin_x: float,
    origin_y: float,
    feedrate: float,
    travel_feed: float,
) -> list[str]:
    lines = [OUTER_WALL_TYPE]
    for wall_index in range(config.wall_count):
        inset = config.line_width * (wall_index + XY_PLACEHOLDER)
        min_x = origin_x + inset
        min_y = origin_y + inset
        max_x = origin_x + config.width - inset
        max_y = origin_y + config.depth - inset
        corners = [
            (min_x, min_y),
            (max_x, min_y),
            (max_x, max_y),
            (min_x, max_y),
            (min_x, min_y),
        ]
        start_x, start_y = corners[0]
        lines.append(f"G1 X{start_x:.3f} Y{start_y:.3f} F{travel_feed:.0f}")
        prev_x, prev_y = start_x, start_y
        for corner_x, corner_y in corners[1:]:
            length = abs(corner_x - prev_x) + abs(corner_y - prev_y)
            delta_e = _segment_e(length, config, plan.layer_height)
            lines.append(
                f"G1 X{corner_x:.3f} Y{corner_y:.3f} "
                f"E{delta_e:.5f} F{feedrate:.0f}"
            )
            prev_x, prev_y = corner_x, corner_y
    return lines


def _emit_infill(
    plan: LayerPlan,
    config: TowerConfig,
    origin_x: float,
    origin_y: float,
    feedrate: float,
    travel_feed: float,
) -> list[str]:
    lines = [SPARSE_INFILL_TYPE]
    density = plan.target_density_pct / 100.0
    spacing = config.line_width / density
    inner_inset = config.wall_count * config.line_width
    min_x = origin_x + inner_inset
    max_x = origin_x + config.width - inner_inset
    min_y = origin_y + inner_inset
    max_y = origin_y + config.depth - inner_inset
    horizontal = plan.layer_index % 2 == 0
    if horizontal:
        axis_min, axis_max = min_y, max_y
        span = max_x - min_x
    else:
        axis_min, axis_max = min_x, max_x
        span = max_y - min_y
    cross_length = axis_max - axis_min
    if span <= 0.0 or cross_length <= 0.0:
        return lines
    reverse = False
    position = axis_min + (spacing * XY_PLACEHOLDER)
    while position <= axis_max:
        if horizontal:
            line_start = (min_x, position) if not reverse else (max_x, position)
            line_end = (max_x, position) if not reverse else (min_x, position)
        else:
            line_start = (position, min_y) if not reverse else (position, max_y)
            line_end = (position, max_y) if not reverse else (position, min_y)
        delta_e = _segment_e(span, config, plan.layer_height)
        lines.append(
            f"G1 X{line_start[0]:.3f} Y{line_start[1]:.3f} F{travel_feed:.0f}"
        )
        lines.append(
            f"G1 X{line_end[0]:.3f} Y{line_end[1]:.3f} "
            f"E{delta_e:.5f} F{feedrate:.0f}"
        )
        reverse = not reverse
        position += spacing
    return lines


@dataclass
class InfillTarget:
    """One object's share of a layer's diverted flush."""

    object_key: tuple[int, int]
    object_name: str
    footprint: ObjectFootprint
    diverted_mm3: float
    density_pct: float


def _footprint_centroid(footprint: ObjectFootprint) -> tuple[float, float]:
    min_x, min_y, max_x, max_y = region_bounds(footprint.loops)
    return (min_x + max_x) / 2.0, (min_y + max_y) / 2.0


def order_targets_nearest(
    targets: list[InfillTarget],
    start_x: float | None,
    start_y: float | None,
) -> list[InfillTarget]:
    """Greedy nearest-neighbour ordering by footprint centroid."""
    remaining = list(targets)
    ordered: list[InfillTarget] = []
    if start_x is None or start_y is None:
        start_x, start_y = _footprint_centroid(remaining[0].footprint)
    position = (start_x, start_y)
    while remaining:
        nearest = min(
            remaining,
            key=lambda target: math.hypot(
                position[0] - _footprint_centroid(target.footprint)[0],
                position[1] - _footprint_centroid(target.footprint)[1],
            ),
        )
        ordered.append(nearest)
        remaining.remove(nearest)
        position = _footprint_centroid(nearest.footprint)
    return ordered


def _object_scanline_segments(
    footprint: ObjectFootprint,
    density_pct: float,
    layer_index: int,
    config: TowerConfig,
) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    density = density_pct / 100.0
    spacing = config.line_width / density
    min_x, min_y, max_x, max_y = region_bounds(footprint.loops)
    horizontal = layer_index % 2 == 0
    axis_min, axis_max = (min_y, max_y) if horizontal else (min_x, max_x)
    position = axis_min + (spacing * XY_PLACEHOLDER)
    reverse = False
    segments: list[tuple[tuple[float, float], tuple[float, float]]] = []
    while position <= axis_max:
        intervals = scanline_intervals(
            footprint.loops, position, horizontal
        )
        if reverse:
            intervals = intervals[::-1]
        for interval_start, interval_end in intervals:
            if interval_end - interval_start <= 0.0:
                continue
            if horizontal:
                segments.append(
                    ((interval_start, position), (interval_end, position))
                )
            else:
                segments.append(
                    ((position, interval_start), (position, interval_end))
                )
        reverse = not reverse
        position += spacing
    return segments


def emit_objects_infill(
    plan: LayerPlan,
    config: TowerConfig,
    targets: list[InfillTarget],
    previous_z: float | None = None,
) -> list[str]:
    """One infill block covering every allocated flush object.

    Each object gets its own retract / travel / descend / extrude /
    retract sequence; the lifted Z from the toolchange macro is restored
    once at the end.
    """
    layer_height = plan.layer_height
    feedrate = config.capped_feedrate_mm_min(layer_height)
    travel_feed = config.travel_speed * MM_PER_MINUTE
    retract_feed = config.retract_speed * MM_PER_MINUTE
    lines = [FEATURE_COMMENT, SPARSE_INFILL_TYPE]
    if config.z_hop > 0.0:
        lines.append(
            f"G1 Z{plan.z_height + config.z_hop:.3f} F{travel_feed:.0f}"
        )
    descended = False
    for target in targets:
        segments = _object_scanline_segments(
            target.footprint, target.density_pct, plan.layer_index, config
        )
        if not segments:
            continue
        nominal_e = sum(
            _segment_e(
                abs(end[0] - start[0]) + abs(end[1] - start[1]),
                config, layer_height,
            )
            for start, end in segments
        )
        e_scale = (
            config.mm3_to_e(target.diverted_mm3) / nominal_e
            if nominal_e > 0.0 else 0.0
        )
        lines.append(f"G1 E-{config.retract_length:.3f} F{retract_feed:.0f}")
        first_x, first_y = segments[0][0]
        lines.append(f"G1 X{first_x:.3f} Y{first_y:.3f} F{travel_feed:.0f}")
        if not descended:
            if config.z_hop > 0.0 or _z_needs_descend(
                previous_z, plan.z_height
            ):
                lines.append(
                    f"G1 Z{plan.z_height:.3f} F{travel_feed:.0f}"
                )
            descended = True
        lines.append(
            f"G1 E{config.retract_length:.3f} F{retract_feed:.0f}"
        )
        last_xy: tuple[float, float] | None = segments[0][0]
        for start, end in segments:
            span = abs(end[0] - start[0]) + abs(end[1] - start[1])
            delta_e = _segment_e(span, config, layer_height) * e_scale
            if start != last_xy:
                lines.append(
                    f"G1 X{start[0]:.3f} Y{start[1]:.3f} "
                    f"F{travel_feed:.0f}"
                )
            lines.append(
                f"G1 X{end[0]:.3f} Y{end[1]:.3f} "
                f"E{delta_e:.5f} F{feedrate:.0f}"
            )
            last_xy = end
    lines.append(f"G1 E-{config.retract_length:.3f} F{retract_feed:.0f}")
    if _z_needs_restore(previous_z, plan.z_height):
        lines.append(f"G1 Z{previous_z:.3f} F{travel_feed:.0f}")
    lines.append(END_COMMENT)
    return lines


def emit_object_infill(
    plan: LayerPlan,
    config: TowerConfig,
    footprint: ObjectFootprint,
    previous_z: float | None = None,
) -> list[str]:
    """Single-object infill; kept for callers/tests with one target."""
    target = InfillTarget(
        object_key=footprint.object_keys[0],
        object_name="",
        footprint=footprint,
        diverted_mm3=plan.diverted_mm3,
        density_pct=plan.target_density_pct,
    )
    return emit_objects_infill(plan, config, [target], previous_z)


def restore_absolute_e_block(
    tower_lines: list[str],
    resume_abs_e: float,
) -> list[str]:
    """Wrap an M83 tower block for insertion into an M82-absolute file."""
    return (
        ["M83"]
        + tower_lines
        + ["M82", f"G92 E{resume_abs_e:.5f}"]
    )


def sum_extrusion_e(lines: list[str]) -> float:
    """Net extrusion (retract/unretract cancel out) in G-code lines."""
    total = 0.0
    for line in lines:
        if line.startswith("G92"):
            continue
        match = E_WORD_RE.search(line)
        if match:
            total += float(match.group(1))
    return total


# ==== core/pipeline.py ====

"""Orchestrates parser -> dialect -> planner -> emitter over a G-code file."""




_LOG = logging.getLogger("adaptive_purge_tower")

OVERFLOW_WARNING = (
    "Layer {index}: {mm3:.1f} mm3 of flush exceeds tower capacity; "
    "remainder stays in the purge chute"
)
NO_PLACEMENT_WARNING = (
    "Adaptive Purge Tower: no tower placed - {reason}"
)
OBJECT_CAPACITY_WARNING = (
    "Layer {index}: flush object contributes no wall area on this layer; "
    "{mm3:.1f} mm3 stays in the purge chute"
)


def transform_text(
    text: str,
    config: TowerConfig,
    dialect: FlushDialect,
) -> tuple[str, ProcessSummary]:
    """Return modified G-code text plus a summary of the diversion."""
    document = parse_gcode(text, config)
    marked = find_marked_objects(document, config)
    if marked:
        return _transform_object_mode(document, marked, config, dialect)
    return _transform_box_mode(document, text, config, dialect)


def _transform_box_mode(document, text, config, dialect):
    try:
        origin_x, origin_y = auto_place_tower(config, document.bounds)
    except TowerPlacementError as error:
        warning = NO_PLACEMENT_WARNING.format(reason=str(error))
        _LOG.warning("%s", warning)
        summary = ProcessSummary(
            mode=MODE_NONE, placed=False, layer_count=len(document.layers)
        )
        summary.warnings.append(warning)
        demands = dialect.layer_demands(document, config)
        plans = plan_layers(document, demands, config, interior_areas={})
        build_report(document.lines, plans, summary, config)
        return _join_with_report(document.lines, summary), summary
    demands = dialect.layer_demands(document, config)
    plans = plan_layers(document, demands, config)
    lines = list(document.lines)
    summary = ProcessSummary(
        mode=MODE_BOX,
        tower_x=origin_x,
        tower_y=origin_y,
        width=config.width,
        depth=config.depth,
        swap_layers=sum(1 for plan in plans if plan.is_swap),
        layer_count=len(plans),
    )
    for layer in reversed(document.layers):
        plan = plans[layer.index]
        new_layer_lines = _divert_or_copy(
            document, layer, plan, config, dialect
        )
        insert_at = dialect.insertion_index(new_layer_lines)
        previous_z = _z_at_insertion(document, layer, insert_at)
        tower_lines = emit_tower_layer(
            plan, config, origin_x, origin_y, previous_z
        )
        lines[layer.start_line:layer.end_line] = (
            _wrap_for_state(
                document, layer, insert_at, new_layer_lines, tower_lines
            )
        )
        _accumulate(summary, layer.index, plan)
    build_report(document.lines, plans, summary, config)
    return _join_with_report(lines, summary), summary


def _transform_object_mode(document, marked, config, dialect):
    """marked maps ``(object_id, copy_index)`` -> (object name, kind)."""
    flush_ids = {key: name for key, (name, _kind) in marked.items()}
    cap_pcts = {
        key: (
            config.max_infill_pct if kind == "flush"
            else config.max_model_infill_pct
        )
        for key, (_name, kind) in marked.items()
    }
    footprints: dict[int, dict[tuple[int, int], ObjectFootprint]] = {}
    object_areas: dict[int, dict[tuple[int, int], float]] = {}
    for layer in document.layers:
        per_layer: dict[tuple[int, int], ObjectFootprint] = {}
        for key in flush_ids:
            footprint = build_footprint(document, layer, key, config)
            if footprint is not None:
                per_layer[key] = footprint
        footprints[layer.index] = per_layer
        object_areas[layer.index] = {
            key: footprint.interior_area()
            for key, footprint in per_layer.items()
        }
    layer_heights = {
        layer.index: layer.layer_height or config.layer_height
        for layer in document.layers
    }
    object_capacities: dict[int, dict[tuple[int, int], float]] = {}
    for layer in document.layers:
        layer_height = layer_heights[layer.index]
        object_capacities[layer.index] = {
            key: max(
                0.0,
                area * layer_height * (cap_pcts[key] / 100.0)
                - object_infill_volume_mm3(document, layer, key, config),
            )
            for key, area in object_areas[layer.index].items()
        }
    demands = dialect.layer_demands(document, config)
    plans = plan_layers(
        document, demands, config,
        object_areas=object_areas, object_names=flush_ids,
        object_capacities=object_capacities,
    )
    lines = list(document.lines)
    object_names = sorted(set(flush_ids.values()))
    summary = ProcessSummary(
        mode=MODE_OBJECT,
        object_name=", ".join(object_names),
        swap_layers=sum(1 for plan in plans if plan.is_swap),
        layer_count=len(plans),
    )
    for layer in reversed(document.layers):
        plan = plans[layer.index]
        layer_footprints = footprints.get(layer.index, {})
        new_layer_lines = _divert_or_copy(
            document, layer, plan, config, dialect
        )
        allocations = plan.allocations or []
        targets = [
            InfillTarget(
                object_key=allocation.object_key,
                object_name=allocation.object_name,
                footprint=layer_footprints[allocation.object_key],
                diverted_mm3=allocation.diverted_mm3,
                density_pct=allocation.density_pct,
            )
            for allocation in allocations
            if allocation.object_key in layer_footprints
            and allocation.diverted_mm3 > 0.0
        ]
        if plan.is_swap and targets:
            insert_at = dialect.insertion_index(new_layer_lines)
            previous_z = _z_at_insertion(document, layer, insert_at)
            anchor = document.state_at(
                min(layer.start_line + insert_at,
                    len(document.states) - 1)
            )
            ordered = order_targets_nearest(targets, anchor.x, anchor.y)
            infill_lines = emit_objects_infill(
                plan, config, ordered, previous_z
            )
            lines[layer.start_line:layer.end_line] = (
                _wrap_for_state(
                    document, layer, insert_at, new_layer_lines,
                    infill_lines,
                )
            )
        else:
            lines[layer.start_line:layer.end_line] = new_layer_lines
        _accumulate(summary, layer.index, plan)
        for allocation in allocations:
            kind = marked.get(allocation.object_key, ("", "?"))[1]
            label = (
                f"{allocation.object_name} "
                f"id:{allocation.object_key[0]} "
                f"copy:{allocation.object_key[1]} [{kind}]"
            )
            summary.per_object_mm3[label] = (
                summary.per_object_mm3.get(label, 0.0)
                + allocation.diverted_mm3
            )
            summary.per_object_capacity_mm3[label] = (
                summary.per_object_capacity_mm3.get(label, 0.0)
                + allocation.capacity_mm3
            )
        if plan.is_swap and not targets and plan.demand_mm3 > 0.0:
            summary.warnings.append(
                OBJECT_CAPACITY_WARNING.format(
                    index=layer.index, mm3=plan.demand_mm3
                )
            )
    build_report(document.lines, plans, summary, config)
    return _join_with_report(lines, summary), summary


def _join_with_report(lines, summary) -> str:
    lines = list(lines)
    lines[report_insert_index(lines):report_insert_index(lines)] = (
        summary.report_lines
    )
    return "\n".join(lines) + "\n"


def _divert_or_copy(document, layer, plan, config, dialect):
    if plan.is_swap and plan.diverted_mm3 > 0.0:
        new_layer_lines, actual_mm3 = dialect.divert_flush(
            document, layer, plan.diverted_mm3, config
        )
        leftover = plan.demand_mm3 - actual_mm3
        plan.overflow_mm3 = (
            leftover if leftover >= OVERFLOW_EPSILON_MM3 else 0.0
        )
        plan.diverted_mm3 = actual_mm3
        return new_layer_lines
    return list(document.lines[layer.start_line:layer.end_line])


def _z_at_insertion(document, layer, insert_at) -> float | None:
    """Nozzle Z in effect at the point the tower block is inserted."""
    anchor_index = min(
        layer.start_line + insert_at, len(document.states) - 1
    )
    return document.state_at(anchor_index).z


def _wrap_for_state(document, layer, insert_at, new_layer_lines, block):
    anchor_index = min(
        layer.start_line + insert_at, len(document.states) - 1
    )
    if document.state_at(anchor_index).absolute:
        resume_e = document.state_at(anchor_index).abs_e
        block = restore_absolute_e_block(block, resume_e)
    return (
        new_layer_lines[:insert_at]
        + block
        + new_layer_lines[insert_at:]
    )


def _accumulate(summary, layer_index, plan) -> None:
    summary.total_diverted_mm3 += plan.diverted_mm3
    if plan.overflow_mm3 > 0.0:
        summary.total_overflow_mm3 += plan.overflow_mm3
        summary.warnings.append(
            OVERFLOW_WARNING.format(index=layer_index, mm3=plan.overflow_mm3)
        )


# ==== plugin_main.py ====

"""OrcaSlicer 2.5+ slicing-pipeline plugin entrypoint.

All G-code logic lives in ``core/`` (pure Python, no ``orca`` imports) so it
can be unit-tested offline; only this module touches the ``orca`` API.
"""





try:
    import orca
    _CAPABILITY_BASE = orca.slicing.SlicingPipelineCapabilityBase
    _PACKAGE_BASE = orca.base
    _PLUGIN_DECORATOR = orca.plugin
except (ImportError, AttributeError):
    class _StubStep:
        psGCodePostProcess = "psGCodePostProcess"

    class _StubSlicing:
        Step = _StubStep

    class _StubPluginResult:
        RecoverableError = "RecoverableError"
        FatalError = "FatalError"

    class _StubExecutionResult:
        @staticmethod
        def success(message: str = "", data: str = ""):
            return ("success", message, data)

        @staticmethod
        def failure(status, message: str, data: str = ""):
            return ("failure", status, message, data)

    class _StubOrca:
        slicing = _StubSlicing
        ExecutionResult = _StubExecutionResult
        PluginResult = _StubPluginResult
        base = object

        @staticmethod
        def plugin(cls):
            return cls

        @staticmethod
        def register_capability(cls):
            return cls

    orca = _StubOrca()  # type: ignore[assignment]
    _CAPABILITY_BASE = object
    _PACKAGE_BASE = object
    _PLUGIN_DECORATOR = orca.plugin

_LOG = logging.getLogger("adaptive_purge_tower")
DEFAULT_DIALECT: FlushDialect = BambuAMSDialect()
PLUGIN_NAME = "Adaptive Purge Tower"
ENCODING = "utf-8"


def _read_bed_size(ctx, config: TowerConfig) -> TowerConfig:
    """Override bed dimensions from the active preset bundle when present."""
    try:
        bundle = orca.host.preset_bundle()  # type: ignore[attr-defined]
        bed = getattr(bundle, "bed_size", None) or getattr(
            bundle, "printable_area", None
        )
        if bed is not None and len(bed) >= 2:
            config.bed_x = float(bed[0])
            config.bed_y = float(bed[1])
    except Exception:  # noqa: BLE001 - preset API is best-effort
        pass
    return config


def _write_atomic(path: str, text: str) -> None:
    directory = os.path.dirname(path) or "."
    fd, temp_path = tempfile.mkstemp(
        prefix=".apt_", suffix=".gcode", dir=directory
    )
    try:
        with os.fdopen(fd, "w", encoding=ENCODING, newline="\n") as handle:
            handle.write(text)
        os.replace(temp_path, path)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def _execution_failure(message: str):
    """Build a failure ExecutionResult, tolerating orca API variations."""
    failure = getattr(orca.ExecutionResult, "failure", None)
    if failure is not None:
        status = getattr(
            getattr(orca, "PluginResult", None), "RecoverableError", None
        )
        if status is None:
            status = getattr(
                getattr(orca, "PluginResult", None), "FatalError", message
            )
        try:
            return failure(status, message)
        except TypeError:
            try:
                return failure(message)
            except TypeError:
                pass
    error = getattr(orca.ExecutionResult, "error", None)
    if error is not None:
        return error(message)
    return orca.ExecutionResult.success(message)


def _summary_message(summary: ProcessSummary) -> str:
    if summary.mode == "object":
        mode_text = f"flush object '{summary.object_name}'"
    elif summary.mode == "box":
        mode_text = (
            f"{summary.width:.0f}x{summary.depth:.0f} mm tower at "
            f"({summary.tower_x:.1f},{summary.tower_y:.1f})"
        )
    else:
        mode_text = "no tower placed"
    message = (
        f"{PLUGIN_NAME}: {mode_text}; "
        f"{summary.swap_layers} swap layer(s), "
        f"{summary.total_diverted_mm3:.1f} mm3 diverted, "
        f"{summary.total_overflow_mm3:.1f} mm3 overflow"
    )
    if summary.recommendation:
        message += f"; {summary.recommendation}"
    return message


class AdaptivePurgeTower(_CAPABILITY_BASE):
    """Inserts an adaptive-density purge tower during G-code post-process."""

    def __init__(self, config: TowerConfig | None = None,
                 dialect: FlushDialect | None = None) -> None:
        super().__init__()
        self._config = config or TowerConfig()
        self._dialect = dialect or DEFAULT_DIALECT

    def get_name(self) -> str:
        return PLUGIN_NAME

    def execute(self, ctx):
        if ctx.step != orca.slicing.Step.psGCodePostProcess:
            return orca.ExecutionResult.success()
        gcode_path = ctx.gcode_path
        config = _read_bed_size(ctx, TowerConfig(**vars(self._config)))
        try:
            with open(gcode_path, encoding=ENCODING) as handle:
                original_text = handle.read()
            new_text, summary = transform_text(
                original_text, config, self._dialect
            )
            _write_atomic(gcode_path, new_text)
        except TowerPlacementError as error:
            _LOG.error("tower placement failed: %s", error)
            return _execution_failure(str(error))
        except Exception as error:  # noqa: BLE001 - report, never crash slicing
            _LOG.exception("adaptive purge tower failed")
            return _execution_failure(str(error))
        for warning in summary.warnings:
            _LOG.warning("%s", warning)
        message = _summary_message(summary)
        _LOG.info("%s", message)
        return orca.ExecutionResult.success(message)


def process_file(
    gcode_path: str,
    config: TowerConfig | None = None,
    dialect: FlushDialect | None = None,
) -> ProcessSummary:
    """Transform a G-code file in place; usable without OrcaSlicer."""
    active_config = config or TowerConfig()
    active_dialect = dialect or DEFAULT_DIALECT
    with open(gcode_path, encoding=ENCODING) as handle:
        original_text = handle.read()
    new_text, summary = transform_text(
        original_text, active_config, active_dialect
    )
    _write_atomic(gcode_path, new_text)
    return summary


@_PLUGIN_DECORATOR
class AdaptivePurgeTowerPackage(_PACKAGE_BASE):
    """Package class: registers this plugin's capabilities with OrcaSlicer."""

    def register_capabilities(self) -> None:
        orca.register_capability(AdaptivePurgeTower)
