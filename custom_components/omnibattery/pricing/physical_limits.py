"""Read-only physical charge limits for predictive plans.

These estimates never grant command ownership. PhaseRuntime rechecks meters,
import ceilings and battery limits for every actual write.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import math
from zoneinfo import ZoneInfo

from ..const import (
    CHARGE_EFFICIENCY,
    PHASE_CONFIG, PHASE_NOMINAL_VOLTAGE_V, PHASE_BATTERY_POWER_FACTOR,
)
from ..control.phase_meter_fallback import select_phase_meter
from ..control.grid_charge_limits import phase_grid_import_limit_w


def _finite(value, default=None):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def vacation_daytime_demand(controller, intervals, first_start):
    """Stored kWh needed at 06:00, before deducting each battery's own SOC.

    Only use the coming HP period. The planner already applied the dated PV
    curve, margin, exclusions and discharge blocks. Walk backwards so later
    sunshine cannot erase a morning shortage. Only surplus PV incurs storage
    losses, and a phase cannot spend another phase's surplus.
    """
    from ..control.predictive_soc_hold import offpeak_deadline

    aware = first_start if first_start.tzinfo else first_start.replace(tzinfo=ZoneInfo("Europe/Paris"))
    dawn = offpeak_deadline(aware)
    if dawn is None:
        return None
    if first_start.tzinfo is None:
        dawn = dawn.replace(tzinfo=None)
    end = dawn.replace(hour=22)
    daytime = [item for item in intervals if dawn <= item.start and item.end <= end]
    # A missing dated forecast can limit the evening horizon to sunrise.
    # Preserve the mature net-history fallback until the next complete plan.
    if not daytime or daytime[0].start != dawn or daytime[-1].end != end:
        return None
    profile = getattr(controller, "_phase_demand_profile", None)
    read_shares = getattr(profile, "vacation_shares_by_hour", None)
    shares = read_shares() if callable(read_shares) else {}
    need = {"L1": 0.0, "L2": 0.0, "L3": 0.0}
    for item in reversed(daytime):
        weights = shares.get(item.start.hour, (1 / 3,) * 3)
        for phase, share in zip(need, weights):
            net = item.consumption_kwh * share - item.solar_kwh / 3
            need[phase] = max(0.0, need[phase] + (net if net >= 0 else net * CHARGE_EFFICIENCY))
    return need


def learned_phase_daytime_minimums(
    controller, coordinators, room_kwh, *, floor_of, vacation_demand=None,
):
    """Per-phase HC reserve needed for the next day's net-of-PV demand.

    The 06:00–22:00 residual demand model is already trained on (grid minus
    battery AC) per phase, *after* actual solar production. Never subtract
    tomorrow's global PV forecast again, or credit another phase's battery.
    In vacation mode a time-resolved projection can supply this net demand
    even before historical phase observations have reached maturity.
    This is a planning request, never an authorization to command hardware.
    """
    runtime = getattr(controller, "_phase_runtime", None)
    profile = getattr(controller, "_phase_demand_profile", None)
    forecast_fn = getattr(profile, "forecast_daytime", None)
    channels = getattr(runtime, "channels", ()) or ()
    enabled = [channel for channel in channels if getattr(channel, "enabled", False)]
    phase_by_name = {
        channel.battery_key: channel.phase for channel in enabled
    }
    if (
        len(coordinators) != 3
        or len(room_kwh) != 3
        or len(enabled) != 3
        or set(phase_by_name.values()) != {"L1", "L2", "L3"}
        or {getattr(c, "name", None) for c in coordinators} != set(phase_by_name)
        or (vacation_demand is None and not callable(forecast_fn))
    ):
        return None
    try:
        forecast = vacation_demand if vacation_demand is not None else forecast_fn()
        if not isinstance(forecast, dict) or set(forecast) != {"L1", "L2", "L3"}:
            return None
        if any(_finite(forecast[p]) is None or float(forecast[p]) < 0 for p in forecast):
            return None
        needs = {}
        for c, room in zip(coordinators, room_kwh):
            if vacation_demand is not None and not getattr(c, "is_available", False):
                return None
            capacity = float(c.data["battery_total_energy"])
            soc = float(c.data["battery_soc"])
            floor = float(floor_of(c))
            room = float(room)
            if (
                not all(math.isfinite(v) for v in (capacity, soc, floor, room))
                or capacity <= 0 or not 0 <= soc <= 100
                or not 0 <= floor <= 100 or room < 0
            ):
                return None
            phase = phase_by_name[c.name]
            usable = (soc - floor) / 100.0 * capacity
            # At 9% with a 10% floor, the first point bought from the grid
            # restores the floor, it cannot also cover tomorrow's load.
            if vacation_demand is None:
                usable = max(0.0, usable)
            needs[c] = min(room, max(0.0, float(forecast[phase]) - usable))
        return needs
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


def reserve_phase_daytime_needs(controller, coordinators, room_kwh, energy_kwh, minimums):
    """Preserve individual minimums while assigning the *remaining* fleet kWh.

    The usual phase-demand weighting is only applied to the excess. In
    particular an L3 minimum may never be transferred to an L1/L2 battery.
    """
    if minimums is None or set(minimums) != set(coordinators):
        return None
    reserved = {
        c: min(max(0.0, float(room)), max(0.0, float(minimums[c])))
        for c, room in zip(coordinators, room_kwh)
    }
    # A helper must not allocate more than the caller's total kWh, even if a
    # future caller passes fewer kWh than the local requirements request.
    budget = min(max(0.0, float(energy_kwh)), sum(max(0.0, float(v)) for v in room_kwh))
    minimum_total = sum(reserved.values())
    if minimum_total > budget and minimum_total > 0:
        reserved = {c: value * budget / minimum_total for c, value in reserved.items()}
    room_left = [max(0.0, float(room) - reserved[c]) for c, room in zip(coordinators, room_kwh)]
    available = max(0.0, min(sum(room_left), budget - sum(reserved.values())))
    extra = phase_charge_shares(controller, coordinators, room_left, available)
    if extra is None:
        total = sum(room_left)
        extra = {
            c: available * room / total if total > 0 else 0.0
            for c, room in zip(coordinators, room_left)
        }
    return {c: reserved[c] + extra[c] for c in coordinators}


def phase_charge_shares(controller, coordinators, room_kwh, energy_kwh):
    """The same phase-demand shares as runtime, or None for a non-phase fleet."""
    runtime = getattr(controller, "_phase_runtime", None)
    channels = getattr(runtime, "channels", ()) or ()
    phases = {c.battery_key: c.phase for c in channels if c.enabled}
    if not coordinators or not all(getattr(c, "name", None) in phases for c in coordinators):
        return None
    gaps = dict(zip(coordinators, room_kwh))
    profile = getattr(controller, "_phase_demand_profile", None)
    forecast_fn = getattr(profile, "forecast_daytime", None)
    forecast = forecast_fn() if callable(forecast_fn) else None
    if forecast and all(phases[c.name] in forecast for c in coordinators):
        from ..tracking.phase_demand_profile import allocate_energy_by_phase

        return allocate_energy_by_phase(
            energy_kwh, gaps, {c: forecast[phases[c.name]] for c in coordinators}
        )
    total = sum(room_kwh)
    energy = min(max(0.0, energy_kwh), total)
    return {c: energy * gap / total if total > 0 else 0.0 for c, gap in gaps.items()}


def _window_parts(now, slots):
    """Disjoint candidate pieces, split at every local-hour boundary."""
    windows = sorted((max(now, s.start) if now is not None else s.start, s.end)
                     for s in slots if now is None or s.end > now)
    merged = []
    for start, end in windows:
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    pieces = []
    for start, end in merged:
        cursor = start
        while cursor < end:
            stop = min(end, cursor.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1))
            pieces.append((cursor, stop))
            cursor = stop
    return pieces


def planning_charge_profile(controller, coordinators, *, now=None, slots=(), learned=True):
    """Return per-battery charge watts and transparent phase-limit diagnostics.

    Hourly learned residual demand (already net of phase PV) is preferred. For
    the active window, fresh live phase load can fill a missing profile. For a
    future window without phase history, only the configured ceiling is known;
    that limitation is explicit in diagnostics. A phase's energy is never
    moved to a different phase to conceal an impossible target.
    """
    # Future slots use the configured/device ceiling. This cycle's SOC taper,
    # temperature derating and live driver limit are enforced by PhaseRuntime,
    # but must not size an entire later night at the last-percent trickle (#984).
    runtime = getattr(controller, "_phase_runtime", None)
    channels = {
        c.battery_key: c for c in getattr(runtime, "channels", ()) or () if c.enabled
    }
    data = getattr(getattr(controller, "config_entry", None), "data", {}) or {}
    profile = getattr(controller, "_phase_demand_profile", None)
    hourly_fn = getattr(profile, "forecast_hourly_residual_w", None)
    hourly = hourly_fn() if callable(hourly_fn) else {}
    hourly = hourly or {}
    pieces = _window_parts(now, slots)
    segments = [(start, end, []) for start, end in pieces]
    duration = sum((end - start).total_seconds() for start, end in pieces)
    rates = []
    diagnostics = {}
    for battery in coordinators:
        try:
            watts = _finite(getattr(
                battery, "effective_max_charge_power",
                getattr(battery, "max_charge_power", None),
            ))
        except (AttributeError, TypeError, ValueError):
            return None, {}, []
        if watts is None:
            return None, {}, []
        watts = max(0.0, watts)
        learner = getattr(controller, "_charge_power_learner", None)
        if learned and learner is not None:
            from ..tracking.charge_power_learner import planning_power_w
            watts = min(watts, planning_power_w(learner, battery))
        name = getattr(battery, "name", None)
        channel = channels.get(name)
        if channel is not None:
            # Battery power and total grid import are separate constraints.
            # The legacy Tempo budget included house/EV demand in a small
            # battery-sized ceiling and could erase a whole night's charge.
            ceiling = phase_grid_import_limit_w(controller)
            # A configured fuse is an additional bound, not extra headroom.
            limiter = getattr(controller, "_phase_power_limiter", None)
            if getattr(limiter, "enabled", False):
                _sensor_key, fuse_key = PHASE_CONFIG[channel.phase.lower()]
                fuse = _finite(data.get(fuse_key), 0.0)
                if fuse > 0:
                    ceiling = min(ceiling, fuse * PHASE_NOMINAL_VOLTAGE_V * PHASE_BATTERY_POWER_FACTOR)
            phase_hours = hourly.get(channel.phase, {})
            live_load = None
            if now is not None and any(start <= now < end for start, end in pieces):
                hass = getattr(controller, "hass", None)
                delivered = getattr(controller, "_coordinator_delivered_power", None)
                if hass is not None and callable(delivered):
                    local_now = now
                    if local_now is not None and local_now.tzinfo is None:
                        zone = getattr(getattr(hass, "config", None), "time_zone", "Europe/Paris")
                        local_now = local_now.replace(tzinfo=ZoneInfo(zone))
                    selected = select_phase_meter(
                        hass.states, phase=channel.phase,
                        primary_entity_id=channel.grid_sensor,
                        fallback_entity_id=getattr(runtime, "_fallback_by_phase", {}).get(channel.phase),
                        max_age_s=15, now=local_now,
                    )
                    grid = selected.reading.power_w
                    battery_w = _finite(delivered(battery))
                    if grid is not None and battery_w is not None:
                        live_load = max(0.0, float(grid) - battery_w)
            details = []
            weighted_watts = 0.0
            weighted_load = 0.0
            known_duration = 0.0
            for start, end, segment_rates in segments:
                observed = _finite(phase_hours.get(start.hour))
                source = "learned_phase_net_load" if observed is not None else "configured_phase_ceiling"
                if observed is None and now is not None and start <= now < end and live_load is not None:
                    observed = live_load
                    source = "live_phase_net_load"
                available = min(watts, max(0.0, ceiling - max(0.0, observed or 0.0)))
                seconds = (end - start).total_seconds()
                segment_rates.append(available)
                weighted_watts += available * seconds
                if observed is not None:
                    weighted_load += observed * seconds
                    known_duration += seconds
                details.append({
                    "start": start.isoformat(), "end": end.isoformat(),
                    "charge_limit_w": round(available, 3),
                    "source": source, "net_load_w": observed,
                })
            watts = weighted_watts / duration if duration > 0 else min(watts, ceiling)
            sources = {item["source"] for item in details}
            diagnostics[name] = {
                "phase": channel.phase, "charge_limit_w": round(watts, 3),
                "source": next(iter(sources)) if len(sources) == 1 else "mixed" if sources else "configured_phase_ceiling",
                "net_load_w": weighted_load / known_duration if known_duration > 0 else None,
                "intervals": details,
            }
        else:
            for _start, _end, segment_rates in segments:
                segment_rates.append(watts)
        rates.append(watts)
    return rates, diagnostics, segments


def planning_charge_limits(controller, coordinators, *, now=None, slots=()):
    """Duration-weighted rates; callers needing deadlines use the profile."""
    rates, diagnostics, _segments = planning_charge_profile(
        controller, coordinators, now=now, slots=slots,
    )
    return rates, diagnostics


def apply_phase_charge_capacity(
    intervals, segments, *, target_shares=None, target_until=None,
    power_kw, grid_ceiling_kw,
):
    """Project per-phase charge availability into chronological intervals.

    For an ordinary Time Slot plan, preserve each phase's original energy
    target and stop adding capacity once that target is full. Candidate
    windows have identical synthetic prices, so filling the earliest usable
    interval preserves the greatest chance of meeting every deadline. Each
    phase and the combined grid import remain bounded independently.
    A protected morning budget can span split HC windows; it expires at that
    morning's deadline so it cannot cap capacity in the following night.
    """
    from dataclasses import replace
    from ..const import CHARGE_EFFICIENCY

    remaining = list(target_shares) if target_shares is not None else None
    result = []
    for interval in intervals:
        edges = {interval.start, interval.end}
        if target_until is not None and interval.start < target_until < interval.end:
            edges.add(target_until)
        for start, end, _rates in segments:
            if interval.start < start < interval.end:
                edges.add(start)
            if interval.start < end < interval.end:
                edges.add(end)
        edges = sorted(edges)
        for start, end in zip(edges, edges[1:]):
            fraction = (end - start).total_seconds() / (interval.end - interval.start).total_seconds()
            part = replace(
                interval, start=start, end=end,
                consumption_kwh=interval.consumption_kwh * fraction,
                solar_kwh=interval.solar_kwh * fraction,
                house_load_kwh=None if interval.house_load_kwh is None else interval.house_load_kwh * fraction,
                house_solar_kwh=None if interval.house_solar_kwh is None else interval.house_solar_kwh * fraction,
            )
            rates = next((rates for lo, hi, rates in segments if lo <= start < hi), None)
            if rates is not None:
                hours = (end - start).total_seconds() / 3600.0
                available = [max(0.0, watts) / 1000.0 * hours * CHARGE_EFFICIENCY for watts in rates]
                budgeted = remaining is not None and (target_until is None or start < target_until)
                if budgeted:
                    available = [min(room, energy) for room, energy in zip(remaining, available)]
                grid_power = max(0.0, grid_ceiling_kw - part.grid_net_load_kwh / hours)
                combined_limit = min(power_kw, grid_power) * hours * CHARGE_EFFICIENCY
                total = sum(available)
                scale = min(1.0, combined_limit / total) if total > 0 else 0.0
                accepted = [energy * scale for energy in available]
                if budgeted:
                    remaining = [max(0.0, room - energy) for room, energy in zip(remaining, accepted)]
                part = replace(part, charge_limit_kw=sum(accepted) / (hours * CHARGE_EFFICIENCY))
            result.append(part)
    return result
