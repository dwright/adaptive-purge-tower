"""Per-layer purge demand -> infill density and overflow planning."""

from __future__ import annotations

from dataclasses import dataclass

from .config import OVERFLOW_EPSILON_MM3, TowerConfig
from .gcode_parser import GcodeDocument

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
