"""G-code layer segmentation, extrusion state tracking and bed scanning."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from .config import TowerConfig
from .geometry import (
    inset_polygon,
    loop_depth,
    point_in_polygon,
    point_in_region,
    polygon_distance,
    shoelace_area,
)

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
