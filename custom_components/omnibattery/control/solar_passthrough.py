"""Driver-confirmed panel passthrough at a battery's discharge floor (#848).

The allowance is per battery. It only relaxes its minimum-SOC blocker; callers
still enforce every other blocker, phase limit and ownership rule.
"""
from __future__ import annotations

from math import isfinite

from ..const import DISCHARGE_MIN_SOC_REENTRY_MARGIN


def floor_passthrough_w(controller, coordinator) -> int | None:
    """Return the panel-only discharge allowance at the floor, else None.

    Below the floor the panels must replenish the battery. Within the SOC
    re-entry band a latched battery may still pass its panels through, while
    a battery whose delivery was refused stays excluded until it recovers.
    """
    passthrough_fn = getattr(getattr(coordinator, "driver", None), "floor_passthrough_w", None)
    data = getattr(coordinator, "data", None)
    if not callable(passthrough_fn) or not data:
        return None
    if getattr(coordinator, "_discharge_refused_soc", None) is not None:
        return None
    try:
        passthrough = passthrough_fn(data)
        soc = data.get("battery_soc")
        if isinstance(soc, bool) or isinstance(passthrough, bool):
            return None
        power = float(passthrough)
        soc = float(soc)
        floor = max(
            float(controller._effective_discharge_min_soc(coordinator)[0]),
            float(coordinator.min_soc),
        )
        minimum_power = float(getattr(controller, "min_discharge_power", 0))
    except (TypeError, ValueError, AttributeError, OverflowError):
        return None
    if not all(isfinite(value) for value in (power, soc, floor, minimum_power)):
        return None
    if power <= 0 or power < minimum_power or soc < floor:
        return None
    if soc > floor and (
        not getattr(coordinator, "_discharge_min_soc_latched", False)
        or soc >= floor + DISCHARGE_MIN_SOC_REENTRY_MARGIN
    ):
        return None
    return max(0, int(power))
