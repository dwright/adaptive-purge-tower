"""Polygon helpers for footprint reconstruction and scanline clipping."""

from __future__ import annotations

import math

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
