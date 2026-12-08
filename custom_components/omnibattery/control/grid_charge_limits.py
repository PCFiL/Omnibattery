"""Contractual grid limits shared by the independent three-phase owners.

Battery charge power and grid import are different quantities. The battery
limit comes from its configured/device capability; household and EV loads
consume the phase's grid headroom, not the battery's charge-power allowance.
"""
from __future__ import annotations

from math import isfinite


def phase_grid_import_limit_w(controller) -> float:
    """Return one physical phase's share of the configured grid contract.

    L1/L2/L3 always share a three-phase connection, even if only one or two PD
    channels are enabled. Do not divide by the number of enabled batteries,
    nor by the lower, optional *global* peak-shaving ceiling. Physical fuse
    protections and the aggregate grid limit remain additional constraints.

    The historical ``tempo_phase_import_limit_w`` setting mixed household
    import with battery charge power. It is intentionally no longer used.
    Missing or malformed contractual limits never authorize extra charging.
    """
    value = getattr(controller, "max_contracted_power", None)
    if value is None:
        data = getattr(getattr(controller, "config_entry", None), "data", {}) or {}
        value = data.get("max_contracted_power")
    if isinstance(value, bool):
        return 0.0
    try:
        total_w = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return total_w / 3.0 if isfinite(total_w) and total_w > 0 else 0.0
