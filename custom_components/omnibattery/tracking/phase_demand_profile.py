"""Learn phase-local residual daytime energy demand for predictive charging.

These data inform the per-phase morning reserves and the allocator. Without
reliable phase evidence the planner falls back to battery headroom.

The Shelly is a NET grid meter: to avoid training on our own battery commands,
residual demand = phase grid import - measured battery AC charge (+W) /
discharge (-W). It is demand *net of phase PV*, not gross household usage.
No per-phase PV estimate is invented.
"""
from __future__ import annotations

import logging
import math
from datetime import date, datetime, time, timedelta
from typing import Any

from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..control.phase_meter_fallback import select_phase_meter
from .vacation_profile import ev_learning_paused, vacation_dates

_LOGGER = logging.getLogger(__name__)
PHASES = ("L1", "L2", "L3")
DAYS_TO_KEEP = 28
MAX_SAMPLE_GAP_S = 180
MIN_SAMPLE_STEP_S = 20
MAX_SAMPLE_POWER_W = 24000
SAVE_INTERVAL_S = 300
MIN_TRAINING_DAYS = 3
MIN_DAYTIME_COVERAGE_H = 10
DAYTIME_HOURS = tuple(range(6, 22))


class PhaseDemandProfile:
    """Persistent daytime net-demand profiles with strict complete-phase evidence."""

    def __init__(self, hass, entry, controller):
        self.hass = hass
        self.entry = entry
        self.controller = controller
        self.store = Store(hass, 1, f"omnibattery_phase_demand_{entry.entry_id}")
        self.days: dict[str, dict[str, dict[str, list[float]]]] = {}
        self.vacation_days: dict[str, dict[str, dict[str, list[float]]]] = {}
        self._previous: tuple[datetime, dict[str, float]] | None = None
        self._last_saved: datetime | None = None
        self._dirty = False
        self.diagnostics: dict[str, Any] = {"source": "learning"}

    async def async_load(self) -> None:
        try:
            saved = await self.store.async_load() or {}
            if not isinstance(saved, dict) or saved.get("version") != 1:
                return
            if saved.get("signature") != self._signature():
                _LOGGER.info("Phase demand profile: phase meter configuration changed; resetting history")
                return
            self.days = self._restore_days(saved.get("days"))
            self.vacation_days = self._restore_days(saved.get("vacation_days"))
            if "vacation_days" not in saved:
                # The former store mixed both modes. Discard ambiguous dates
                # rather than treating a partly occupied day as a vacation.
                tracker = getattr(self.controller, "_consumption_tracker", None)
                if tracker is not None:
                    for key in list(self.days):
                        start = datetime.combine(
                            date.fromisoformat(key), time.min, tzinfo=dt_util.now().tzinfo
                        )
                        if tracker._period_intersects(start, start + timedelta(days=1)):
                            del self.days[key]
                self._dirty = True
            self._prune()
        except Exception:
            _LOGGER.exception("Phase demand profile: could not restore history")

    @staticmethod
    def _restore_days(raw):
        days = {}
        if not isinstance(raw, dict):
            return days
        for day, phases in raw.items():
            try:
                key = date.fromisoformat(day).isoformat()
                cleaned = {}
                for phase in PHASES:
                    record = phases[phase]
                    energy, seconds = record["energy"], record["seconds"]
                    if not isinstance(energy, list) or not isinstance(seconds, list):
                        raise ValueError("invalid bins")
                    if len(energy) != 24 or len(seconds) != 24:
                        raise ValueError("invalid bin count")
                    if any(not math.isfinite(float(v)) or float(v) < 0 for v in energy + seconds):
                        raise ValueError("invalid profile data")
                    cleaned[phase] = {
                        "energy": [float(v) for v in energy],
                        "seconds": [float(v) for v in seconds],
                    }
                days[key] = cleaned
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
        return days

    @property
    def _active_days(self):
        if getattr(self.controller, "vacation_mode_enabled", False):
            return self.vacation_days
        return self.days

    def break_sample(self):
        """End integration at departure/return even between two meter updates."""
        self._previous = None
        self.diagnostics = {"source": "learning"}

    def _signature(self):
        runtime = self.controller._phase_runtime
        if runtime is None:
            return []
        return sorted(
            [c.phase, c.battery_key, c.grid_sensor,
             runtime._fallback_by_phase.get(c.phase)]
            for c in runtime.channels if c.enabled
        )

    def _valid_runtime(self) -> bool:
        runtime = self.controller._phase_runtime
        return (
            runtime is not None
            and set(runtime.by_phase) == set(PHASES)
            and len(runtime.active_batteries) == 3
        )

    def _read_demands(self, now: datetime) -> dict[str, float] | None:
        if not self._valid_runtime():
            return None
        runtime = self.controller._phase_runtime
        demands = {}
        for phase in PHASES:
            channel = runtime.by_phase[phase]
            battery = runtime.by_name[channel.battery_key]
            if not battery.is_available or not battery.data:
                return None
            sample = select_phase_meter(
                self.hass.states,
                phase=phase,
                primary_entity_id=channel.grid_sensor,
                fallback_entity_id=runtime._fallback_by_phase.get(phase),
                now=now,
            )
            if sample.reading.power_w is None:
                return None
            battery_w = self.controller._coordinator_delivered_power(battery)
            if battery_w is None or not math.isfinite(float(battery_w)):
                return None
            net_demand_w = float(sample.reading.power_w) - float(battery_w)
            if not math.isfinite(net_demand_w):
                return None
            # Net phase demand after PV; exported energy cannot be consumed by
            # the phase battery, so it receives no extra predictive weight.
            demands[phase] = min(MAX_SAMPLE_POWER_W, max(0.0, net_demand_w))
        return demands

    def _new_day(self):
        return {
            phase: {"energy": [0.0] * 24, "seconds": [0.0] * 24}
            for phase in PHASES
        }

    def _prune(self):
        today = dt_util.now().date()
        self.vacation_days = {
            d.isoformat(): self.vacation_days[d.isoformat()]
            for d in vacation_dates(map(date.fromisoformat, self.vacation_days), today)
        }
        cutoff = (today - timedelta(days=DAYS_TO_KEEP)).isoformat()
        self.days = {day: v for day, v in self.days.items() if cutoff <= day <= today.isoformat()}

    def _integrate(self, start: datetime, end: datetime, powers: dict[str, float]):
        # Split at local hour boundaries; timedeltas run in UTC to handle DST.
        cursor = start
        while cursor < end:
            local = dt_util.as_local(cursor)
            boundary_local = local.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
            # Bound the step in UTC even across a DST transition.
            boundary = min(end, cursor + timedelta(seconds=3600), boundary_local)
            if boundary <= cursor:
                boundary = min(end, cursor + timedelta(seconds=60))
            seconds = (boundary - cursor).total_seconds()
            if seconds <= 0:
                break
            day = local.date().isoformat()
            slots = self._active_days.setdefault(day, self._new_day())
            for phase in PHASES:
                slots[phase]["energy"][local.hour] += powers[phase] * seconds / 3600000.0
                slots[phase]["seconds"][local.hour] += seconds
            self._dirty = True
            cursor = boundary

    async def record(self) -> None:
        # EV charging is an exceptional load, not a normal house-demand
        # pattern. Skip it instead of incorrectly sizing tomorrow's P3 SOC.
        if ev_learning_paused(self.controller):
            self._previous = None
            return
        now = dt_util.utcnow()
        powers = self._read_demands(now)
        if powers is None:
            self._previous = None
            return
        old = self._previous
        if old and (now - old[0]).total_seconds() < MIN_SAMPLE_STEP_S:
            return
        self._previous = (now, powers)
        if old:
            elapsed = (now - old[0]).total_seconds()
            if elapsed <= MAX_SAMPLE_GAP_S:
                mean = {p: (old[1][p] + powers[p]) / 2.0 for p in PHASES}
                self._integrate(old[0], now, mean)
        if self._dirty and (
            self._last_saved is None
            or (now - self._last_saved).total_seconds() >= SAVE_INTERVAL_S
        ):
            await self.async_save()

    async def async_save(self) -> None:
        if not self._dirty:
            return
        self._prune()
        try:
            await self.store.async_save({
                "version": 1, "signature": self._signature(), "days": self.days,
                "vacation_days": self.vacation_days,
            })
            self._dirty = False
            self._last_saved = dt_util.utcnow()
        except Exception:
            _LOGGER.exception("Phase demand profile: cannot persist history")

    def forecast_hourly_residual_w(self) -> dict[str, dict[int, float]]:
        """Observed net demand by local hour, for charge-capacity estimates.

        Reuse the existing 24-hour samples without changing the daytime SOC
        allocation. Each hour needs three completed days with at least 45
        minutes on every phase; missing hours stay missing, never zero.
        """
        if not self._valid_runtime():
            return {}
        today = dt_util.now().date().isoformat()
        result = {p: {} for p in PHASES}
        for hour in range(24):
            values = []
            for day in sorted(self._active_days, reverse=True):
                if day >= today:
                    continue
                phases = self._active_days[day]
                if any(phases[p]["seconds"][hour] < 2700 for p in PHASES):
                    continue
                values.append({
                    p: phases[p]["energy"][hour] * 3600000 / phases[p]["seconds"][hour]
                    for p in PHASES
                })
                if len(values) >= 7:
                    break
            if len(values) >= MIN_TRAINING_DAYS:
                for phase in PHASES:
                    result[phase][hour] = sum(v[phase] for v in values) / len(values)
        return result

    def forecast_daytime(self) -> dict[str, float] | None:
        """Return projected residual daytime kWh by phase, with confidence guard.

        A day is eligible only if all three phases have >=10 h of reliable
        06:00-22:00 samples. At least three distinct completed days are required.
        No live-day partial profile and no fallback phase values are synthesized.
        """
        if not self._valid_runtime():
            self.diagnostics = {"source": "fallback", "reason": "three_phase_pd_not_configured"}
            return None
        today = dt_util.now().date().isoformat()
        estimates = []
        for day in sorted(self._active_days, reverse=True):
            if day >= today:
                continue
            phases = self._active_days[day]
            if any(
                sum(phases[p]["seconds"][h] for h in DAYTIME_HOURS) < MIN_DAYTIME_COVERAGE_H * 3600
                for p in PHASES
            ):
                continue
            values = {}
            for p in PHASES:
                covered = sum(phases[p]["seconds"][h] for h in DAYTIME_HOURS)
                energy = sum(phases[p]["energy"][h] for h in DAYTIME_HOURS)
                # Scale missing parts of the 16h daytime window, but only after
                # the strict per-phase coverage threshold above.
                values[p] = energy * (16 * 3600) / covered
            estimates.append(values)
            if len(estimates) >= 7:
                break
        if len(estimates) < MIN_TRAINING_DAYS:
            self.diagnostics = {
                "source": "fallback",
                "reason": "insufficient_complete_days",
                "complete_days": len(estimates),
                "required_days": MIN_TRAINING_DAYS,
            }
            return None
        forecast = {
            p: sum(d[p] for d in estimates) / len(estimates)
            for p in PHASES
        }
        if sum(forecast.values()) < 0.25:
            self.diagnostics = {"source": "fallback", "reason": "negligible_net_demand"}
            return None
        self.diagnostics = {
            "source": "phase_net_demand",
            "complete_days": len(estimates),
            "daytime_kwh": {p: round(v, 2) for p, v in forecast.items()},
            "pv_note": "phase demand is net of solar; gross PV generation not estimated",
        }
        return forecast


def allocate_energy_by_phase(
    total_kwh: float, headroom_kwh: dict, demand_kwh: dict
) -> dict:
    """Bounded water-fill preserving the global energy purchase exactly.

    `headroom_kwh` and `demand_kwh` have the same battery keys.
    Relative demand is used only to choose the battery receiving energy;
    the global predictive decision has already determined `total_kwh`.
    """
    allocation = {key: 0.0 for key in headroom_kwh}
    remaining = min(max(0.0, total_kwh), sum(max(0.0, h) for h in headroom_kwh.values()))
    active = {k for k, h in headroom_kwh.items() if h > 0.0}
    while remaining > 1e-8 and active:
        # Prevent a genuinely low-demand phase from being starved forever.
        weights = {key: max(0.05, float(demand_kwh.get(key, 0.0))) for key in active}
        total_weight = sum(weights.values())
        if total_weight <= 0:
            break
        spent = 0.0
        for key in tuple(active):
            room = max(0.0, headroom_kwh[key] - allocation[key])
            take = min(room, remaining * weights[key] / total_weight)
            allocation[key] += take
            spent += take
            if room - take < 1e-8:
                active.remove(key)
        if spent <= 1e-8:
            break
        remaining -= spent
    return allocation
