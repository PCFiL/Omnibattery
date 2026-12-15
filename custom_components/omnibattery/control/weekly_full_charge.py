"""Weekly full charge management for Marstek Venus.

Owns:
- Day-based activation logic (is_active)
- Persistence of completion / registers-written across HA restarts
- Hardware register (44000) writes to allow charging to 100% on v2 batteries
- Completion detection (top-voltage measurement, 100% SOC, or BMS cutoff at 99%)
- Independent per-battery full-charge maintenance until the scheduled end
- Register restore when the scheduled window ends or is interrupted
- Mid-charge abort handling when day or feature flag changes

Weekly uses the same 100% top-voltage taper/measurement flow as a user-selected
max_soc=100. Active balancing, when desired, is provided by the optional
Home Assistant blueprint.
"""
from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from datetime import date, datetime, timedelta
from math import isfinite
from time import monotonic
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from .weekly_charge_window import (
    CONF_WEEKLY_START, CONF_WEEKLY_END, DEFAULT_WEEKLY_START,
    DEFAULT_WEEKLY_END, active_cycle_date, parse_clock,
)

from .pack_soc import control_vmax, soc_vs_ceiling
from ..const import (
    DISCHARGE_ENGAGE_GRACE_S,
    DOMAIN,
    MAX_SENSOR_STALE_S,
    NORMAL_BALANCE_BMS_CUTOFF_VERSIONS,
    NORMAL_BALANCE_RECAL_CUTOFF_CYCLES,
    NORMAL_BALANCE_TAPER_CELL_VOLTAGE,
    WEEKDAY_MAP,
)
from ..solar_forecast import (
    read_remaining_solar_kwh,
    solar_forecast_local_timezone,
    solar_forecast_period_energy_between,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)

# Inverter state raw value for "Standby" (BMS has cut off, no active charge/discharge).
_INVERTER_STATE_STANDBY = 1
# Battery power below this (W) is treated as "not charging" for BMS-cutoff detection.
_BMS_CUTOFF_POWER_W = 10
# Refusal samples (one per control cycle) required before declaring completion at
# 99%. Keep this shared with the Venus A/D retry-acceptance debounce.
_BMS_CUTOFF_REQUIRED_CYCLES = NORMAL_BALANCE_RECAL_CUTOFF_CYCLES
# A cutoff is also confirmed no sooner than this many seconds after its first
# refusal sample. The control cycle runs on every meter sample and on the 2s
# safety tick, so the sample count alone can pass within about 3s. Timed on the
# controller's clock, not by reading age: a driver that serves a cached device
# state makes every poll look fresh.
_BMS_CUTOFF_CONFIRM_S = 10


def _finite_number(value: Any, *, minimum: float = 0.0) -> float | None:
    """Keep missing, malformed and non-finite readings distinct from zero."""
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if isfinite(value) and value >= minimum else None


def _outlook_periods_cover(periods: tuple, start: datetime, end: datetime) -> bool:
    """Require dated evidence for the entire requested window, including night."""
    cursor, finish = start.timestamp(), end.timestamp()
    for period in sorted(periods, key=lambda item: item.start_ts):
        if period.end_ts <= cursor:
            continue
        if period.start_ts > cursor + 1e-6:
            return False
        cursor = max(cursor, period.end_ts)
        if cursor >= finish - 1e-6:
            return True
    return False


def _outlook_soc_fresh(coordinator: Any, keys: list[str], now: datetime) -> bool:
    """Require real recent SOC reads; connection health alone is not freshness."""
    times = getattr(coordinator, "_key_update_times", None)
    if not isinstance(times, dict):
        return False
    for key in keys:
        stamp = times.get(key)
        if not isinstance(stamp, datetime) or stamp.tzinfo is None:
            return False
        if not 0 <= now.timestamp() - stamp.timestamp() <= MAX_SENSOR_STALE_S:
            return False
    return True


class WeeklyFullChargeManager:
    """Manages weekly full charge state, persistence and register writes."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        controller: Any,
    ) -> None:
        self._hass = hass
        self._controller = controller
        # Bundled store: weekly charge flags + delay_unlocked + solar_t_start.
        # Format preserved for backward-compat with existing user installs.
        self._store = Store(hass, 1, f"{DOMAIN}.{config_entry.entry_id}.weekly_charge_state")
        # Per-battery debounce counter for BMS-cutoff detection (in-memory only).
        self._bms_cutoff_counts: dict[str, int] = {}
        # Re-apply the temporary 100% cutoff once per HA session.  This set is
        # intentionally not persisted: an empty set after restart makes the
        # active weekly run re-assert 100% while retaining the persisted
        # original SOC values for the eventual restore.
        self._cutoff_applied_names: set[str] = set()
        # Edge-trigger guard so the "already completed" debug line logs once per
        # completion, not once per is_active() call (called per-battery per-cycle).
        self._already_complete_logged = False
        # Reaching full ends that battery's initial charge, not the scheduled
        # owner. The separate latch keeps its 100% target through the window
        # without cycling charge on every 1% drop or borrowing normal max-SOC
        # hysteresis state (the configured ceiling may only be 90%).
        self._hold_state: dict[str, dict[str, float | bool]] = {}

    def _create_background_task(self, coroutine, name: str) -> asyncio.Task | None:
        """Create persistence work through the owning entry controller."""
        create = getattr(self._controller, "_create_entry_background_task", None)
        if callable(create):
            task = create(coroutine, name)
        else:
            hass = getattr(self, "_hass", None)
            if hass is None:
                close = getattr(coroutine, "close", None)
                if callable(close):
                    close()
                return None
            create = getattr(hass, "async_create_task", None)
            if callable(create):
                try:
                    task = create(coroutine, name=name)
                except TypeError:
                    task = create(coroutine)
            else:
                try:
                    task = asyncio.get_running_loop().create_task(coroutine, name=name)
                except TypeError:
                    task = asyncio.get_running_loop().create_task(coroutine)
        if isinstance(task, asyncio.Task):
            return task
        close = getattr(coroutine, "close", None)
        if callable(close):
            close()
        return None

    @property
    def store(self) -> Store:
        """Expose the underlying Store (for legacy attribute compatibility)."""
        return self._store

    def _other_owner(self, coordinator: Any) -> bool:
        """Whether a user, calibration, backup or manual slot owns the battery.

        Registers are reconciled before manual time slots are dispatched. Read
        the requested slot now, not only the previous cycle's ownership set,
        so its first active cycle cannot receive a weekly 100% cutoff write.
        """
        ctrl = self._controller
        manual = getattr(ctrl, "_is_battery_manual_owned", None)
        if callable(manual):
            if manual(coordinator):
                return True
        elif getattr(coordinator, "battery_manual_mode_enabled", False):
            return True
        requested = getattr(ctrl, "_is_manual_slot_requested", None)
        if not callable(requested):
            requested = getattr(ctrl, "_is_manual_slot_owned", None)
        if callable(requested) and requested(coordinator):
            return True
        backup = getattr(ctrl, "_is_backup_function_active", None)
        return bool(callable(backup) and backup(coordinator))

    def tick_bms_cutoff(self) -> None:
        """Update per-battery BMS-cutoff counters for the current cycle.

        Must be called exactly once per update cycle, unconditionally, at the
        top of handle_registers() before any early returns.  Both
        handle_registers() and _get_available_batteries() then query
        is_battery_full() as a read-only state check.
        """
        ctrl = self._controller
        self.is_active()  # side effect: day-boundary flag reset
        top_charge_manager = getattr(ctrl, "_max_soc_mgr", None)
        tick_retry_acceptance = getattr(
            top_charge_manager, "tick_bms_cutoff_retry_acceptance", None
        )
        if tick_retry_acceptance is not None:
            # The acceptance debounce must advance once here, not from
            # is_battery_full()/availability checks which can run repeatedly
            # during the same control cycle.
            tick_retry_acceptance()
        # Consecutive accepted-charge samples that must precede a counter reset.
        accept_counts = self.__dict__.setdefault("_bms_accept_counts", {})
        # When each battery's current charge command started, and when its
        # current run of refusal samples started (monotonic seconds).
        charge_commanded_at = self.__dict__.setdefault("_bms_charge_commanded_at", {})
        first_refusal_at = self.__dict__.setdefault("_bms_cutoff_first_at", {})
        now = monotonic()
        for c in ctrl.coordinators:
            commanded = _finite_number(getattr(c, "commanded_charge_power", 0)) or 0
            if commanded > _BMS_CUTOFF_POWER_W:
                charge_commanded_at.setdefault(c.name, now)
            else:
                charge_commanded_at.pop(c.name, None)
            if self._other_owner(c):
                # Another controller owns the battery. Freeze its cutoff
                # evidence so weekly charge cannot classify or reconfigure it.
                continue
            soc = _finite_number((c.data or {}).get("battery_soc"))
            if not getattr(c, "is_available", True) or soc is None or soc > 100:
                accept_counts.pop(c.name, None)
                if not self.is_bms_cutoff_confirmed(c):
                    self._bms_cutoff_counts[c.name] = 0
                continue
            # Also arm the counter when cells are in the top taper zone regardless
            # of SOC — handles BMS coulomb drift where the BMS cuts at ~3.65 V but
            # reports e.g. 95-98% SOC. Not gated on weekly charge: an everyday BMS
            # cutoff below 99% during normal charging needs this too, otherwise the
            # charge hysteresis never latches and we keep commanding a refusing BMS.
            # control_vmax carries the coupled-pack qualifier this clause has
            # applied since #350: on a battery whose packs fill in sequence, a
            # pack that finished hours ago holds the top cell high while later
            # packs are still filling, so a lull in acceptance during a handover
            # would be counted as a cutoff at 89% SOC.
            vmax = control_vmax(c)
            in_taper_zone = vmax is not None and vmax >= NORMAL_BALANCE_TAPER_CELL_VOLTAGE
            if soc >= 99 or in_taper_zone:
                # Signed battery power is positive on charge. A discharge is
                # not an idle BMS, especially on Zendure without inverter_state.
                # Break provisional evidence, preserving an already confirmed
                # cutoff until normal hysteresis / sustained acceptance.
                power = _finite_number(c.data.get("battery_power"), minimum=-_BMS_CUTOFF_POWER_W)
                if power is None:
                    accept_counts.pop(c.name, None)
                    if not self.is_bms_cutoff_confirmed(c):
                        self._bms_cutoff_counts[c.name] = 0
                    continue
                inv_state = c.data.get("inverter_state", None)
                is_zendure = getattr(c, "brand", None) == "zendure"
                # A real top-of-charge cutoff only counts when we are actually
                # commanding the battery to charge but it refuses (≤10 W +
                # Standby). A battery that is merely idle — not allocated charge
                # this cycle (solar lull, PD prioritising another battery, or
                # already excluded as full) — reads the same ≤10 W + Standby
                # without being full. Gating on the commanded setpoint is what
                # separates a real BMS cut from "nobody asked it to charge", and
                # stops an idle battery from racking up cutoff cycles forever.
                cutoff = (
                    commanded > _BMS_CUTOFF_POWER_W
                    and power <= _BMS_CUTOFF_POWER_W
                    and (
                        inv_state == _INVERTER_STATE_STANDBY
                        # Zendure's local API has no inverter_state field.  Its
                        # commanded setpoint is the equivalent idle guard, and
                        # the SOC >= 99 gate above prevents lower-SOC false hits.
                        or (is_zendure and inv_state is None and soc >= 99)
                    )
                )
                if cutoff and now - charge_commanded_at[c.name] < self._engage_grace_s(c):
                    # A battery starting from standby reads ≤10 W + Standby until it
                    # engages, which can take well over 10s, and its readings may
                    # predate the command. Neither proves a cutoff: freeze the
                    # counter until the engage grace has passed.
                    continue
                if cutoff:
                    accept_counts.pop(c.name, None)
                    count = self._bms_cutoff_counts.get(c.name, 0) + 1
                    if count == 1 or c.name not in first_refusal_at:
                        first_refusal_at[c.name] = now
                    refusing_s = now - first_refusal_at[c.name]
                    if count == _BMS_CUTOFF_REQUIRED_CYCLES and refusing_s < _BMS_CUTOFF_CONFIRM_S:
                        # Enough samples but not enough time: hold one short of
                        # confirmation, so a count at the threshold still means
                        # confirmed for every reader.
                        count -= 1
                    self._bms_cutoff_counts[c.name] = count
                    if count == 1:
                        _LOGGER.info(
                            "%s: SOC %d%%, commanded=%.0fW, power=%.1fW, inverter=Standby — "
                            "possible BMS cutoff, confirming (%d/%d cycles)",
                            c.name, soc, commanded, power, count, _BMS_CUTOFF_REQUIRED_CYCLES,
                        )
                    elif count == _BMS_CUTOFF_REQUIRED_CYCLES:
                        _LOGGER.info(
                            "%s: BMS cutoff confirmed at %d%% (%d cycles over %.0fs at ≤%.0fW + "
                            "Standby while commanded to charge)",
                            c.name, soc, count, refusing_s, _BMS_CUTOFF_POWER_W,
                        )
                elif power > _BMS_CUTOFF_POWER_W:
                    # Battery is accepting charge → genuinely not full, but only
                    # once acceptance is sustained. A BMS that flaps Charge ↔
                    # Standby every few seconds at its cutoff (v3 at 88% with
                    # every cell full) never refuses 5 cycles in a row, and a
                    # one-sample reset kept it from ever confirming.
                    accepts = accept_counts.get(c.name, 0) + 1
                    accept_counts[c.name] = accepts
                    if accepts < _BMS_CUTOFF_REQUIRED_CYCLES:
                        continue
                    accept_counts.pop(c.name, None)
                    if self._bms_cutoff_counts.get(c.name, 0) > 0:
                        _LOGGER.debug(
                            "%s: BMS cutoff condition cleared (charging at %.1fW) — "
                            "resetting counter",
                            c.name, power,
                        )
                    self._bms_cutoff_counts[c.name] = 0
                # else: idle / not commanded to charge this cycle — freeze the
                # counter (neither increment nor reset) so a confirmed cutoff
                # latches through the charge-exclusion that follows it (a full
                # battery stops being commanded, which would otherwise reset it).
            else:
                self._bms_cutoff_counts[c.name] = 0
                accept_counts.pop(c.name, None)

    @staticmethod
    def _engage_grace_s(coordinator: Any) -> float:
        """Return how long a new charge command may go undelivered while engaging."""
        engage_grace_s = getattr(
            getattr(coordinator, "capabilities", None), "engage_grace_s", None
        )
        return DISCHARGE_ENGAGE_GRACE_S if engage_grace_s is None else engage_grace_s

    def reset_bms_cutoff_confirmation(self, coordinator: Any) -> None:
        """Forget a provisional cutoff before the one-shot retry begins."""
        self._bms_cutoff_counts.pop(getattr(coordinator, "name", coordinator), None)
        # Accept older/test state keyed directly by coordinator identity.
        self._bms_cutoff_counts.pop(coordinator, None)

    def is_battery_full(self, coordinator: Any) -> bool:
        """Return True if this battery counts as fully charged.

        The cutoff counter is advanced only by tick_bms_cutoff(); a provisional
        Venus A/D cutoff may be promoted to the one-shot retry here before the
        battery is considered complete.
        Used by both handle_registers() (weekly completion) and
        _get_available_batteries() (normal max_soc=100% case).
        """
        if self._other_owner(coordinator):
            return False
        if not getattr(coordinator, "is_available", True) or not coordinator.data:
            return False
        # The least full pack decides on a coupled-pack battery: its aggregate
        # reaches 100% while a later pack is still filling (issue #350). Returns
        # the aggregate unchanged for every battery without per-pack telemetry.
        soc = _finite_number(soc_vs_ceiling(coordinator, coordinator.data.get("battery_soc")))
        if soc is None or soc > 100:
            return False
        top_charge_manager = getattr(self._controller, "_max_soc_mgr", None)
        prepare_retry = getattr(top_charge_manager, "prepare_bms_cutoff_retry", None)
        if prepare_retry is not None:
            retry_state = prepare_retry(coordinator)
            if retry_state in {"pending", "active"}:
                # A provisional first refusal must neither complete a weekly
                # charge nor block the normal path permanently.
                return False
        if soc >= 100:
            # Venus A/D can expose 100% as soon as the first coupled pack is
            # full. When the voltage taper is active, let the top-charge path
            # keep the command alive until the shared BMS detector confirms the
            # real cutoff for all packs.
            should_charge_to_bms = getattr(
                top_charge_manager, "should_charge_to_bms_cutoff", None
            )
            if should_charge_to_bms is not None and should_charge_to_bms(coordinator, 100):
                return False
            return True
        # BMS cutoff confirmed — safe without SOC gate because tick_bms_cutoff
        # only increments the counter when soc >= 99 OR (weekly active AND cells
        # in taper zone), so the count is 0 outside those conditions.
        return self._bms_cutoff_counts.get(coordinator.name, 0) >= _BMS_CUTOFF_REQUIRED_CYCLES

    def is_bms_cutoff_confirmed(self, coordinator: Any) -> bool:
        """Return only the debounced BMS-cutoff state, independent of SOC."""
        return self._bms_cutoff_counts.get(coordinator.name, 0) >= _BMS_CUTOFF_REQUIRED_CYCLES

    def _set_hold_state(self, name: str, soc_at_full: float, recharging: bool) -> None:
        """Persist only a genuine full/maintenance transition."""
        state = self.__dict__.setdefault("_hold_state", {})
        updated = {"soc_at_full": soc_at_full, "recharging": recharging}
        if state.get(name) == updated:
            return
        state[name] = updated
        self._create_background_task(
            self.save_state(), "omnibattery_weekly_charge_hold_save"
        )

    def charge_requested(self, coordinator: Any) -> bool:
        """Whether this scheduled owner currently requests charge for a battery.

        A battery reaching its genuine pack/BMS full condition holds there
        independently of the rest of the fleet. It only starts a new charge
        below its reached SOC minus the configured hysteresis, then continues
        until full again. No command or hardware setting is written here.
        """
        if (not self.is_active() or self._other_owner(coordinator)
                or not getattr(coordinator, "is_available", True)
                or not coordinator.data):
            return False
        if (coordinator.capabilities.hardware_soc_cutoff
                and coordinator.name not in getattr(self, "_cutoff_applied_names", set())):
            # A failed register write cannot authorize a software target of
            # 100% against a lower hardware limit. handle_registers retries
            # this battery while confirmed/software-only peers can charge.
            return False
        soc = _finite_number(coordinator.data.get("battery_soc"))
        if soc is None or soc > 100:
            return False
        holds = self.__dict__.setdefault("_hold_state", {})
        hold = holds.get(coordinator.name)
        if hold is not None and not hold["recharging"]:
            try:
                hysteresis = float(getattr(coordinator, "charge_hysteresis_percent", 0) or 0)
            except (TypeError, ValueError):
                hysteresis = 0.0
            if not getattr(coordinator, "enable_charge_hysteresis", False):
                hysteresis = 0.0
            threshold = float(hold["soc_at_full"]) - max(0.0, hysteresis)
            if soc >= threshold:
                return False
            # The confirmation belonged to the previous full-charge episode.
            # Re-arm once at the threshold crossing; any NEW debounced BMS
            # refusal while recharging remains authoritative below.
            self.reset_bms_cutoff_confirmation(coordinator)
            self.__dict__.get("_bms_cutoff_first_at", {}).pop(coordinator.name, None)
            self._set_hold_state(coordinator.name, float(hold["soc_at_full"]), True)
        if self.is_battery_full(coordinator):
            self._set_hold_state(coordinator.name, soc, False)
            return False
        return True

    def _end_cycle(self) -> None:
        """Release maintenance and retain hardware cleanup across restarts."""
        ctrl = self._controller
        holds = self.__dict__.setdefault("_hold_state", {})
        changed = bool(
            getattr(ctrl, "_weekly_active_cycle_date", None)
            or ctrl.weekly_full_charge_complete
            or ctrl.weekly_full_charge_registers_written
            or holds
        )
        if (ctrl.weekly_full_charge_registers_written
                or getattr(ctrl, "_weekly_charge_saved_max_soc", {})):
            ctrl._weekly_charge_needs_restore = True
        ctrl._weekly_active_cycle_date = None
        ctrl.weekly_full_charge_complete = False
        ctrl.weekly_full_charge_registers_written = False
        holds.clear()
        ctrl._weekly_charge_status["state"] = "Idle"
        ctrl._weekly_charge_status.pop("completion_reason", None)
        if changed:
            self._create_background_task(
                self.save_state(), "omnibattery_weekly_charge_state_save"
            )

    def _sunrise_on(self, day: date) -> datetime | None:
        """Local sunrise on ``day`` (naive), or None when it cannot be told."""
        tracker = getattr(self._controller, "_consumption_tracker", None)
        calculate = getattr(tracker, "calculate_sunrise", None)
        if not callable(calculate):
            return None
        try:
            hours = calculate(day)
        except Exception:  # noqa: BLE001
            return None
        if hours is None:
            return None
        return datetime.combine(day, datetime.min.time()) + timedelta(hours=float(hours))

    def window_end(self, now: datetime) -> datetime | None:
        """Exclusive end of the configured active window, in ``now``'s timezone.

        The predictive planner must use the same deadline as ``is_active``.
        A sunrise deadline could otherwise reserve charging after a configured
        05:30 finish. The configured finish is exclusive, as in ``in_window``.
        """
        ctrl = self._controller
        start = ctrl.config_entry.data.get(CONF_WEEKLY_START, DEFAULT_WEEKLY_START)
        end = ctrl.config_entry.data.get(CONF_WEEKLY_END, DEFAULT_WEEKLY_END)
        cycle = active_cycle_date(
            now, start=start, end=end,
            weekday=WEEKDAY_MAP[ctrl.weekly_full_charge_day],
        )
        if cycle is None:
            return None
        first, last = parse_clock(start), parse_clock(end)
        end_day = cycle + timedelta(days=1) if first > last else cycle
        return datetime.combine(end_day, last, tzinfo=now.tzinfo)

    def in_overnight_extension(self, now: datetime) -> bool:
        """True after midnight while the preceding day's configured run continues."""
        ctrl = self._controller
        cycle = active_cycle_date(
            now,
            start=ctrl.config_entry.data.get(CONF_WEEKLY_START, DEFAULT_WEEKLY_START),
            end=ctrl.config_entry.data.get(CONF_WEEKLY_END, DEFAULT_WEEKLY_END),
            weekday=WEEKDAY_MAP[ctrl.weekly_full_charge_day],
        )
        return cycle is not None and cycle < now.date()

    def is_active(self) -> bool:
        """Check if weekly full charge is currently active.

        Returns True if:
        - Feature is enabled
        - It is within the configured window, including its overnight portion
        Reaching full does not release a scheduled window: each battery then
        maintains its achieved SOC with its own hysteresis until the finish.

        Also handles the end of that window to reset the flags.
        """
        ctrl = self._controller
        if not ctrl.weekly_full_charge_enabled:
            self._end_cycle()
            return False

        # Re-arm the "already completed" edge-trigger log whenever completion clears
        # (day boundary, feature toggle, force-charge reset — wherever it happens).
        if not ctrl.weekly_full_charge_complete:
            self._already_complete_logged = False

        now = dt_util.now()
        current_weekday = now.weekday()
        target_weekday = WEEKDAY_MAP[ctrl.weekly_full_charge_day]

        # The weekday names the START of a cycle, which may continue into
        # the following morning. Never reset just because midnight passed.
        start = ctrl.config_entry.data.get(CONF_WEEKLY_START, DEFAULT_WEEKLY_START)
        end = ctrl.config_entry.data.get(CONF_WEEKLY_END, DEFAULT_WEEKLY_END)
        try:
            active_date = active_cycle_date(
                now, start=start, end=end, weekday=target_weekday
            )
        except ValueError:
            _LOGGER.error(
                "Weekly Full Charge: invalid window %r–%r", start, end
            )
            active_date = None

        ctrl.last_checked_weekday = current_weekday
        if ctrl._force_full_charge:
            return not ctrl.weekly_full_charge_complete

        # Between windows clear stale completion once. In the next session,
        # mark the actual anchor date to ensure completion survives a reload.
        last_cycle = getattr(ctrl, "_weekly_active_cycle_date", None)
        if active_date is None:
            self._end_cycle()
            return False

        if last_cycle is not None and last_cycle != active_date:
            self._end_cycle()
            self._already_complete_logged = False
        ctrl._weekly_active_cycle_date = active_date

        if ctrl.weekly_full_charge_complete:
            if not self._already_complete_logged:
                _LOGGER.debug("Weekly Full Charge: full charge reached; maintaining until the scheduled finish")
                self._already_complete_logged = True

        # The scheduled owner remains active through maintenance and top-ups.
        return True

    def update_solar_outlook(self, *, now: datetime | None = None) -> dict:
        """Publish a solar energy estimate without advancing weekly control.

        The horizon is this fork's exact weekly window, not the rest of the
        civil day. Dated zero production is evidence; an absent or partial
        forecast is not. A fleet energy surplus cannot prove that independent
        phases can each reach full, so the global estimate and that verdict
        stay separate. No power, blocker, completion or hold state is changed.
        """
        ctrl = self._controller
        outlook = {
            "state": "unknown",
            "reason": "not_evaluated",
            "diagnostic_only": True,
            "scope": "automatic_batteries",
            "solar_sufficient": None,
            "global_solar_sufficient": None,
            "energy_needed_kwh": None,
            "solar_kwh": None,
            "net_solar_kwh": None,
            "consumption_kwh": None,
            "consumption_source": None,
            "consumption_mature": False,
            "forecast_source": None,
            "forecast_coverage": "unknown",
            "window_start": None,
            "window_end": None,
            "horizon_start": None,
            "updated_at": None,
            "batteries": {},
            "phases": {},
            "excluded_batteries": [],
            "limitations": [
                "energy_estimate_not_charge_authorization",
                "conversion_losses_and_charge_limits_not_modelled",
            ],
        }
        try:
            self._calculate_solar_outlook(outlook, now=now or dt_util.now())
        except Exception as exc:  # noqa: BLE001 - diagnostics must never abort control
            # Do not keep a formerly positive verdict if an input disappears
            # or a provider/profile cannot currently be read.
            outlook.update(
                state="unknown", reason="calculation_unavailable",
                solar_sufficient=None, global_solar_sufficient=None,
                solar_kwh=None, net_solar_kwh=None,
            )
            _LOGGER.debug("Weekly solar outlook unavailable: %s", exc)
        status = getattr(ctrl, "_weekly_charge_status", None)
        if not isinstance(status, dict):
            status = ctrl._weekly_charge_status = {}
        status.update(
            solar_outlook=outlook,
            solar_sufficient=outlook["solar_sufficient"],
            energy_needed_kwh=outlook["energy_needed_kwh"],
            net_solar_kwh=outlook["net_solar_kwh"],
        )
        return deepcopy(outlook)

    def _calculate_solar_outlook(self, result: dict, *, now: datetime) -> None:
        """Read schedule, battery and forecast evidence for the diagnostic."""
        ctrl = self._controller
        hass = getattr(ctrl, "hass", None) or getattr(self, "_hass", None)
        zone = solar_forecast_local_timezone(hass, ctrl, now)
        now = now.replace(tzinfo=zone) if now.tzinfo is None else now.astimezone(zone)
        result.update(updated_at=now.isoformat(), horizon_start=now.isoformat())
        data = getattr(getattr(ctrl, "config_entry", None), "data", {}) or {}
        if not getattr(ctrl, "weekly_full_charge_enabled", False):
            result.update(state="inactive", reason="feature_disabled")
            return
        if (getattr(ctrl, "_force_full_charge", False)
                and getattr(ctrl, "weekly_full_charge_complete", False)):
            result.update(state="inactive", reason="one_shot_complete")
            return
        start = data.get(CONF_WEEKLY_START, DEFAULT_WEEKLY_START)
        end = data.get(CONF_WEEKLY_END, DEFAULT_WEEKLY_END)
        try:
            cycle = active_cycle_date(
                now, start=start, end=end,
                weekday=WEEKDAY_MAP[getattr(ctrl, "weekly_full_charge_day", None)],
            )
            first, last = parse_clock(start), parse_clock(end)
        except (KeyError, TypeError, ValueError):
            result["reason"] = "invalid_weekly_window"
            return
        if cycle is None:
            if getattr(ctrl, "_force_full_charge", False):
                result["reason"] = "one_shot_without_scheduled_deadline"
            else:
                result.update(state="inactive", reason="outside_weekly_window")
            return
        deadline = datetime.combine(
            cycle + timedelta(days=1) if first > last else cycle,
            last, tzinfo=zone,
        )
        result.update(
            window_start=datetime.combine(cycle, first, tzinfo=zone).isoformat(),
            window_end=deadline.isoformat(),
        )
        if getattr(ctrl, "ev_charging_pause_enabled", False):
            result.update(state="paused", reason="ev_pause")
            return
        if getattr(ctrl, "manual_mode_enabled", False):
            result.update(state="paused", reason="manual_mode")
            return

        batteries = result["batteries"]
        battery_needs = []
        for coordinator in getattr(ctrl, "coordinators", ()) or ():
            name = getattr(coordinator, "name", None)
            if not isinstance(name, str) or not name:
                result["reason"] = "invalid_battery_identity"
                return
            if self._other_owner(coordinator) or getattr(coordinator, "rs485_user_disabled", False):
                result["excluded_batteries"].append(name)
                continue
            values = getattr(coordinator, "data", None) or {}
            soc = _finite_number(values.get("battery_soc"))
            capacity = _finite_number(values.get("battery_total_energy"))
            pack_keys = [key for key in values if key.startswith("battery_soc_pack_")]
            packs_valid = all(
                (value := _finite_number(values[key])) is not None and value <= 100
                for key in pack_keys
            )
            soc_fresh = _outlook_soc_fresh(coordinator, ["battery_soc", *pack_keys], now)
            usable = (
                getattr(coordinator, "is_available", True)
                and soc is not None and soc <= 100
                and capacity is not None and capacity > 0
                and soc_fresh and packs_valid
            )
            # The aggregate may say 100 while a coupled pack is still filling.
            # Do not turn its least-full SOC into a made-up fleet energy gap.
            pack_full = soc is not None and soc_vs_ceiling(coordinator, soc) >= 100
            needed = capacity * (100.0 - soc) / 100.0 if usable else None
            if usable and needed == 0 and not pack_full:
                needed = None
            battery_needs.append(needed)
            batteries[name] = {
                "soc": soc,
                "soc_fresh": soc_fresh,
                "capacity_kwh": capacity,
                "energy_needed_kwh": round(needed, 3) if needed is not None else None,
                "reported_full": bool(usable and soc == 100 and pack_full),
            }
        if not batteries:
            result.update(state="inactive", reason="no_automatic_battery")
            return
        self._solar_outlook_phases(result, data)
        if any(value is None for value in battery_needs):
            result["reason"] = "battery_data_unavailable"
            return
        needed = sum(battery_needs)
        result["energy_needed_kwh"] = round(needed, 3)
        if all(value["reported_full"] for value in batteries.values()):
            result.update(
                state="already_full", reason="reported_soc_full",
                solar_sufficient=True, global_solar_sufficient=True,
            )
            return

        forecast = read_remaining_solar_kwh(hass, ctrl, now=now, update_controller=False)
        result["forecast_source"] = forecast.source
        if forecast.source == "fallback" or forecast.conversion == "unsafe_zero":
            result.update(reason="forecast_unavailable", forecast_coverage="missing")
            return
        periods = tuple(forecast.periods or ())
        if not periods:
            # A daily total cannot tell how much sun falls before a 06:00 or
            # midday finish. Keep it separate from an energy budget in-window.
            result.update(reason="dated_forecast_required", forecast_coverage="undated")
            return
        if not _outlook_periods_cover(periods, now, deadline):
            result.update(reason="forecast_window_incomplete", forecast_coverage="partial")
            return
        solar = solar_forecast_period_energy_between(periods, now, deadline, timezone=zone)
        result.update(solar_kwh=round(solar, 3), forecast_coverage="complete")

        tracker = getattr(ctrl, "_consumption_tracker", None)
        predict = getattr(tracker, "forecast_consumption_between", None)
        consumption = None
        if callable(predict):
            try:
                demand = predict(now, deadline, fallback="legacy_daily")
                consumption = _finite_number(demand.energy_kwh)
                if consumption is not None:
                    result.update(
                        consumption_kwh=round(consumption, 3),
                        consumption_source=getattr(demand, "source", None),
                        consumption_mature=bool(getattr(demand, "mature", False)),
                    )
            except Exception as exc:  # noqa: BLE001 - missing profile remains unknown
                _LOGGER.debug("Weekly solar outlook consumption unavailable: %s", exc)
        if consumption is not None:
            net_solar = solar - consumption
            result.update(
                net_solar_kwh=round(net_solar, 3),
                global_solar_sufficient=net_solar + 1e-9 >= needed,
            )
        # A complete zero/night forecast or a total below the battery gap is
        # already decisive, even when the household profile is unavailable.
        if solar + 1e-9 < needed:
            result.update(
                state="insufficient", reason="solar_energy_below_battery_need",
                solar_sufficient=False, global_solar_sufficient=False,
            )
        elif consumption is None:
            result["reason"] = "consumption_forecast_unavailable"
        elif not result["consumption_mature"]:
            result["reason"] = "consumption_forecast_not_mature"
        elif not result["global_solar_sufficient"]:
            result.update(
                state="insufficient", reason="solar_energy_below_total_need",
                solar_sufficient=False,
            )
        else:
            # This is deliberately not a charge promise: losses, electrical
            # limits and permissions are outside this diagnostic. In phase PD
            # even a good global balance leaves local PV attribution unknown.
            result.update(
                state="estimate",
                reason="phase_solar_distribution_unknown" if result["phases"] else "global_energy_estimate_only",
            )

    def _solar_outlook_phases(self, result: dict, data: dict) -> None:
        """Expose local deficits without assigning a fraction of global PV."""
        runtime = getattr(self._controller, "_phase_runtime", None)
        channels = getattr(runtime, "channels", None)
        if channels is None:
            channels = data.get("phase_pd_channels", ())
        for channel in channels or ():
            if isinstance(channel, dict):
                phase, name = channel.get("phase"), channel.get("battery")
                enabled = channel.get("enabled", False)
            else:
                phase = getattr(channel, "phase", None)
                name = getattr(channel, "battery_key", None)
                enabled = getattr(channel, "enabled", False)
            if not enabled or phase not in {"L1", "L2", "L3"}:
                continue
            battery = result["batteries"].get(name)
            if battery is None:
                continue
            full = battery["reported_full"]
            result["phases"][phase] = {
                "battery": name,
                "energy_needed_kwh": battery["energy_needed_kwh"],
                "solar_kwh": None,
                "solar_sufficient": True if full else None,
                "reason": "reported_soc_full" if full else "phase_solar_forecast_unavailable",
            }

    async def load_state(self) -> None:
        """Load persisted weekly charge state from storage.

        This ensures that if Home Assistant is reloaded after the weekly charge
        reaches full, its per-battery maintenance hysteresis is not lost.
        """
        ctrl = self._controller
        self._hold_state = {}

        try:
            data = await self._store.async_load()
            if data is None:
                _LOGGER.debug("Weekly Full Charge: No persisted state found")
                return

            now = dt_util.now()
            start = ctrl.config_entry.data.get(CONF_WEEKLY_START, DEFAULT_WEEKLY_START)
            end = ctrl.config_entry.data.get(CONF_WEEKLY_END, DEFAULT_WEEKLY_END)
            cycle = active_cycle_date(
                now, start=start, end=end,
                weekday=WEEKDAY_MAP[ctrl.weekly_full_charge_day],
            ) if ctrl.weekly_full_charge_enabled else None
            saved_cycle = data.get("cycle_date") or data.get("date")
            # Sunday 22:30 and Monday 04:00 share the same Sunday cycle date.
            if cycle is not None and saved_cycle == cycle.isoformat():
                ctrl._weekly_active_cycle_date = cycle
                ctrl.weekly_full_charge_complete = bool(data.get("complete", False))
                ctrl.weekly_full_charge_registers_written = bool(data.get("registers_written", False))
                ctrl._weekly_charge_needs_restore = bool(data.get("restore_pending", False))
                self._restore_saved_max_soc(data.get("saved_max_soc"))
                self._restore_hold_state(data.get("hold_state"))
                getattr(self, "_cutoff_applied_names", set()).clear()
                ctrl._weekly_charge_status["state"] = data.get("state", "Idle")
                ctrl._charge_delay_unlocked = data.get("delay_unlocked", False)
                ctrl._solar_t_start = data.get("solar_t_start")
                _LOGGER.info("Weekly Full Charge: restored active cycle %s", saved_cycle)
            else:
                # The last cycle ended while HA was offline: restore interrupted
                # hardware cutoffs before the next weekly evaluation.
                self._restore_saved_max_soc(data.get("saved_max_soc"))
                unfinished = bool(data.get("registers_written") or ctrl._weekly_charge_saved_max_soc)
                if bool(data.get("restore_pending")) or unfinished:
                    ctrl._weekly_charge_needs_restore = True
                    ctrl.weekly_full_charge_registers_written = False
                    _LOGGER.info(
                        "Weekly Full Charge: expired cycle %s; cutoff restoration pending",
                        saved_cycle,
                    )

        except Exception as e:
            _LOGGER.error("Weekly Full Charge: Failed to load persisted state: %s", e)

    async def save_state(self) -> None:
        """Save weekly charge state to persistent storage."""
        ctrl = self._controller

        try:
            # Cleanup must survive a reload even after the user disables the
            # feature. An unsuccessful hardware restore remains retryable.
            now = dt_util.now()
            data = {
                "complete": ctrl.weekly_full_charge_complete,
                "registers_written": ctrl.weekly_full_charge_registers_written,
                "state": ctrl._weekly_charge_status.get("state", "Idle"),
                "restore_pending": bool(getattr(ctrl, "_weekly_charge_needs_restore", False)),
                "saved_max_soc": dict(getattr(ctrl, "_weekly_charge_saved_max_soc", {})),
                "hold_state": {
                    name: dict(state) for name, state in getattr(self, "_hold_state", {}).items()
                },
                "date": now.date().isoformat(),
                "cycle_date": (
                    ctrl._weekly_active_cycle_date.isoformat()
                    if getattr(ctrl, "_weekly_active_cycle_date", None) else None
                ),
                "timestamp": now.isoformat(),
                # Delay state (bundled in the same store for legacy reasons)
                "delay_unlocked": ctrl._charge_delay_unlocked,
                "solar_t_start": ctrl._solar_t_start,
            }
            await self._store.async_save(data)
            _LOGGER.debug("Weekly Full Charge: Saved state to storage")
        except Exception as e:
            _LOGGER.error("Weekly Full Charge: Failed to save state: %s", e)

    async def async_flush_state(self) -> None:
        """Persist the coherent weekly state during config-entry unload."""
        await self.save_state()

    def _restore_saved_max_soc(self, stored: Any) -> None:
        """Restore per-battery SOC values saved before a 100% override."""
        saved = getattr(self._controller, "_weekly_charge_saved_max_soc", None)
        if saved is None:
            return
        saved.clear()
        if not isinstance(stored, dict):
            return
        for name, value in stored.items():
            try:
                value_int = int(value)
            except (TypeError, ValueError):
                continue
            if 0 <= value_int <= 100:
                saved[str(name)] = value_int

    def _restore_hold_state(self, stored: Any) -> None:
        """Load valid maintenance records for batteries still in this entry."""
        self._hold_state = {}
        if not isinstance(stored, dict):
            return
        current_names = {c.name for c in self._controller.coordinators}
        for name, state in stored.items():
            if name not in current_names or not isinstance(state, dict):
                continue
            try:
                soc = float(state["soc_at_full"])
            except (KeyError, TypeError, ValueError):
                continue
            if isfinite(soc) and 0 <= soc <= 100:
                self._hold_state[name] = {
                    "soc_at_full": soc, "recharging": state.get("recharging") is True,
                }

    @staticmethod
    def _original_max_soc(coordinator: Any) -> int:
        """The ceiling to restore after the run.

        A battery that reports its own Target SOC (Zendure: ``socSet``) is
        restored to what it reported before the raise. The integration's stored
        config may be older, because the device's own Target SOC entity writes
        only the device.
        """
        if "soc_set" in (getattr(coordinator, "data", None) or {}):
            try:
                live = int(getattr(coordinator, "max_soc", 100))
            except (TypeError, ValueError):
                live = 100
            if 0 < live < 100:
                return live
        return WeeklyFullChargeManager._get_configured_max_soc(coordinator)

    @staticmethod
    def _get_configured_max_soc(coordinator: Any) -> int:
        """Return the persisted user ceiling before falling back to live telemetry."""
        fallback = getattr(coordinator, "max_soc", 100)
        config_entry = getattr(coordinator, "_config_entry", None)
        entry_data = getattr(config_entry, "data", {})
        battery_configs = entry_data.get("batteries", []) if isinstance(entry_data, dict) else []
        for battery_config in battery_configs:
            if battery_config.get("name") == getattr(coordinator, "name", None):
                fallback = battery_config.get("max_soc", fallback)
                break
        try:
            return max(0, min(100, int(fallback)))
        except (TypeError, ValueError):
            return 100

    async def _restore_hardware_cutoffs(self, reason: str) -> bool:
        """Restore available batteries, retaining owned/failed writes for retry."""
        ctrl = self._controller
        saved = getattr(ctrl, "_weekly_charge_saved_max_soc", {})
        if not saved:
            # Legacy state may only say that registers were written. Capture
            # its configured fallbacks once so successful writes can be
            # removed individually while another battery remains user-owned.
            saved.update({
                c.name: self._get_configured_max_soc(c)
                for c in ctrl.coordinators
                if c.capabilities.hardware_soc_cutoff
            })
        current_names = {c.name for c in ctrl.coordinators}
        for name in set(saved) - current_names:
            saved.pop(name, None)
        for coordinator in ctrl.coordinators:
            if coordinator.name not in saved:
                continue
            if self._other_owner(coordinator):
                # A skipped restore is still pending, not a successful write.
                # Preserve the original cutoff until that owner releases it.
                continue
            if not coordinator.capabilities.hardware_soc_cutoff:
                _LOGGER.debug(
                    "%s: No hardware cutoff to restore (software-enforced battery)",
                    coordinator.name,
                )
                saved.pop(coordinator.name, None)
                continue
            if getattr(ctrl, "_tempo_charge_active", False):
                # Tempo still requires 100% after this weekly window ends.
                # A successful cutoff write does not refresh telemetry, so
                # lowering it now could go unnoticed by Tempo's reconciler.
                # Retain the original and pending restore through its window.
                continue

            original_max_soc = saved[coordinator.name]
            try:
                ok = await coordinator.set_charge_cutoff(original_max_soc)
            except Exception as e:
                ok = False
                _LOGGER.error(
                    "%s: Failed to restore charging cutoff to %d%% after %s: %s",
                    coordinator.name,
                    original_max_soc,
                    reason,
                    e,
                )
            if ok:
                saved.pop(coordinator.name, None)
                getattr(self, "_cutoff_applied_names", set()).discard(coordinator.name)
                _LOGGER.info(
                    "%s: Restored hardware cutoff to %d%% after %s",
                    coordinator.name,
                    original_max_soc,
                    reason,
                )
            else:
                _LOGGER.error(
                    "%s: Charging cutoff restore to %d%% was rejected after %s; will retry",
                    coordinator.name,
                    original_max_soc,
                    reason,
                )
        return not saved

    async def handle_registers(self) -> None:
        """Manage weekly full charge register writes and completion detection.

        Runs independently of control mode (predictive/normal) to ensure
        hardware registers are properly configured when weekly charge is active.

        Responsibilities:
        - Write register 44000 to 100% on first activation (v2 only)
        - Detect completion (all batteries at 100% or BMS cutoff at 99%)
        - Hold each full battery independently until a hysteretic top-up is due
        - Restore the configured ceiling at the end of the scheduled window
        """
        ctrl = self._controller

        # Always tick BMS-cutoff counters unconditionally — _get_available_batteries()
        # reads is_battery_full() later in the same cycle for the normal max_soc=100% case.
        self.tick_bms_cutoff()

        # Mid-charge abort: day changed (or feature disabled) while registers were already at 100%.
        # Restore hardware cutoff to max_soc before anything else.
        if ctrl._weekly_charge_needs_restore:
            _LOGGER.info("Weekly Full Charge: Restoring hardware cutoff registers after mid-charge abort")
            was_complete = ctrl.weekly_full_charge_complete
            restored = await self._restore_hardware_cutoffs("mid-charge abort")
            if not restored:
                await self.save_state()
                return
            ctrl._weekly_charge_saved_max_soc.clear()
            getattr(self, "_cutoff_applied_names", set()).clear()
            ctrl._weekly_charge_needs_restore = False
            ctrl.weekly_full_charge_registers_written = False
            if not was_complete:
                ctrl._weekly_charge_status["state"] = "Idle"
                ctrl._weekly_charge_status.pop("completion_reason", None)
            await self.save_state()

        if not ctrl.weekly_full_charge_enabled and not ctrl._force_full_charge:
            return
        if not self.is_active():
            return

        automatic_batteries = [
            coordinator
            for coordinator in ctrl.coordinators
            if not self._other_owner(coordinator)
        ]
        if not automatic_batteries:
            # Do not mark a weekly run as active when every battery is owned by
            # individual manual mode. Nothing may be written until a battery
            # returns to the automatic pool.
            ctrl._weekly_charge_status["state"] = "Idle"
            ctrl._weekly_charge_status.pop("completion_reason", None)
            return

        # Check if unified charge delay is active - if so, don't write registers yet
        # Skip delay logic when force button was pressed
        if (ctrl.charge_delay_enabled and not ctrl._charge_delay_unlocked
                and not ctrl._force_full_charge and not ctrl._balance_monitor_overrides_delay()):
            return  # Delay is handled by _is_charge_delayed() in _is_operation_allowed()

        # Write register 44000 to 100% on first activation (v2 only - v3 uses software enforcement).
        # Also re-write after HA restart: registers_written may be True (from persisted state)
        # but async_setup_entry wrote max_soc back to the hardware register.  The
        # in-memory _cutoff_applied_names set starts empty on every restart, so the
        # persisted original SOC can be retained while 100% is re-applied.
        applied_names = getattr(self, "_cutoff_applied_names", set())
        # Do not keep reconfiguring healthy phases while a peer is offline.
        # Its name becomes pending automatically on the first successful poll.
        online = [
            c for c in automatic_batteries if getattr(c, "is_available", True) and c.data
        ]
        # A disconnected unit may reboot with its configured SOC ceiling.
        applied_names.difference_update(
            c.name for c in automatic_batteries if not getattr(c, "is_available", True) or not c.data
        )
        if not online:
            return
        pending_hardware = {
            c.name for c in online if c.capabilities.hardware_soc_cutoff
        }
        need_write = (
            not ctrl.weekly_full_charge_registers_written
            or not ctrl._weekly_charge_saved_max_soc
            or bool(pending_hardware - applied_names)
        )
        if need_write:
            is_restart_reapply = ctrl.weekly_full_charge_registers_written
            if is_restart_reapply:
                _LOGGER.info("Weekly Full Charge: Re-applying 100%% cutoff after HA restart")
            else:
                _LOGGER.info("Weekly Full Charge: Activating for compatible batteries")
            for coordinator in ctrl.coordinators:
                if self._other_owner(coordinator):
                    applied_names.discard(coordinator.name)
                    continue
                if not getattr(coordinator, "is_available", True) or not coordinator.data:
                    continue
                if is_restart_reapply and coordinator.name in applied_names:
                    continue

                if not coordinator.capabilities.hardware_soc_cutoff:
                    _LOGGER.debug(
                        "%s: Weekly full charge - no hardware cutoff register (v3 battery). "
                        "Using software enforcement to 100%%.",
                        coordinator.name
                    )
                    # v3 batteries: mark as verified so the restart-proxy check doesn't
                    # loop forever when all coordinators are v3.
                    ctrl._weekly_charge_saved_max_soc.setdefault(
                        coordinator.name, int(coordinator.max_soc)
                    )
                    applied_names.add(coordinator.name)
                    continue

                # v2 batteries: write hardware register
                try:
                    # Save original max_soc before overwriting the hardware register.
                    # setdefault preserves the value restored from storage after HA
                    # restarts, when the live poll already reports 100%.
                    ctrl._weekly_charge_saved_max_soc.setdefault(
                        coordinator.name, self._original_max_soc(coordinator)
                    )
                    # Raise the hardware charging cutoff to 100%
                    ok = await coordinator.set_charge_cutoff(100)
                    if ok:
                        applied_names.add(coordinator.name)
                        _LOGGER.debug(
                            "%s: Set hardware charging cutoff to 100%% (saved original max_soc=%d%%)",
                            coordinator.name,
                            ctrl._weekly_charge_saved_max_soc[coordinator.name],
                        )
                    else:
                        _LOGGER.error(
                            "%s: Failed to set hardware charging cutoff to 100%%; will retry",
                            coordinator.name,
                        )
                except Exception as e:
                    _LOGGER.error("%s: Failed to write charging cutoff register: %s", coordinator.name, e)

            ctrl.weekly_full_charge_registers_written = True
            ctrl._weekly_charge_status["state"] = "Charging to 100%"
            ctrl._weekly_charge_status.pop("completion_reason", None)
            # Persist state so that the next restart can restore both registers_written
            # and the status field immediately.
            self._create_background_task(
                self.save_state(), "omnibattery_weekly_charge_state_save"
            )

        if hasattr(ctrl, "_normal_balance_reset_if_new_day"):
            ctrl._normal_balance_reset_if_new_day()

        # A scheduled run must never declare the fleet full on stale data
        # or because a phase has disappeared. One-shot requests still finish
        # with the responding batteries instead of waiting indefinitely.
        requests = {c.name: self.charge_requested(c) for c in online}
        participants = online if ctrl._force_full_charge else automatic_batteries
        all_batteries_full = all(self.is_battery_full(c) for c in participants)

        ctrl._weekly_charge_status["batteries"] = {
            c.name: {
                "soc": (c.data or {}).get("battery_soc"),
                "bms_cutoff_cycles": self._bms_cutoff_counts.get(c.name, 0),
                "is_full": self.is_battery_full(c),
                "cutoff_confirmed": (
                    not c.capabilities.hardware_soc_cutoff or c.name in applied_names
                ),
            }
            for c in ctrl.coordinators
            if c.data
            and not self._other_owner(c)
        }

        if all_batteries_full and not ctrl.weekly_full_charge_complete:
            await self._complete_weekly_charge("all_batteries_full")
        elif not any(requests.values()) and any(
            not state["cutoff_confirmed"] and not state["is_full"]
            for state in ctrl._weekly_charge_status["batteries"].values()
        ):
            ctrl._weekly_charge_status["state"] = "Waiting for 100% cutoff"
        elif ctrl.weekly_full_charge_complete:
            ctrl._weekly_charge_status["state"] = (
                "Charging to 100%" if any(requests.values()) else "Maintaining 100%"
            )

    async def _complete_weekly_charge(self, reason: str) -> None:
        """Record the full-charge milestone while keeping a scheduled hold."""
        ctrl = self._controller
        one_shot = bool(getattr(ctrl, "_force_full_charge", False))
        _LOGGER.info("Weekly Full Charge: Complete (%s)%s", reason,
                     " - reverting to configured limits" if one_shot else " - maintaining until scheduled finish")
        ctrl.weekly_full_charge_complete = True
        ctrl._weekly_charge_status["state"] = "Complete" if one_shot else "Maintaining 100%"
        ctrl._weekly_charge_status["completion_reason"] = reason
        completion_batteries: dict = {}
        for coordinator in ctrl.coordinators:
            if self._other_owner(coordinator):
                continue
            data = coordinator.data or {}
            soc = _finite_number(data.get("battery_soc")) if getattr(coordinator, "is_available", True) else None
            bms_cutoff_confirmed = self.is_battery_full(coordinator)
            if not one_shot and soc is not None and bms_cutoff_confirmed:
                self._set_hold_state(coordinator.name, float(soc), False)
            if soc is not None and soc >= 100:
                per_battery_reason = "soc_100"
            elif bms_cutoff_confirmed:
                per_battery_reason = "bms_cutoff"
            else:
                per_battery_reason = "not_confirmed"
            completion_batteries[coordinator.name] = {
                "soc_at_completion": soc,
                "max_cell_voltage_at_completion": data.get("max_cell_voltage"),
                "completion_reason": per_battery_reason,
                "bms_cutoff_cycles": self._bms_cutoff_counts.get(coordinator.name, 0),
            }
        ctrl._weekly_charge_status["batteries"] = completion_batteries

        # Preserve the post-cutoff measurement request while clearing the
        # debounce counters used by the weekly completion detector. A Venus E
        # pack may be cut by its BMS below 3.60 V, so this is not exclusive to
        # the coupled Venus A/D path.
        measurement_state = getattr(
            ctrl, "_normal_balance_bms_cutoff_measurement", None
        )
        if measurement_state is not None:
            for coordinator in ctrl.coordinators:
                if self._other_owner(coordinator):
                    continue
                data = coordinator.data or {}
                try:
                    vmax = float(data.get("max_cell_voltage"))
                except (TypeError, ValueError):
                    vmax = None
                taper_latched = getattr(
                    ctrl, "_normal_balance_voltage_tapered", {}
                ).get(coordinator, False)
                in_taper_zone = (
                    vmax is not None
                    and vmax >= NORMAL_BALANCE_TAPER_CELL_VOLTAGE
                )
                if (
                    self._bms_cutoff_counts.get(coordinator.name, 0)
                    >= _BMS_CUTOFF_REQUIRED_CYCLES
                    and (
                        getattr(coordinator, "battery_version", None)
                        in NORMAL_BALANCE_BMS_CUTOFF_VERSIONS
                        or in_taper_zone
                        or taper_latched
                    )
                ):
                    measurement_state[coordinator] = "pending"
        self._bms_cutoff_counts.clear()

        # Only a one-shot forced charge restores immediately. A scheduled run
        # retains its ceiling and original values through the holding window.
        if one_shot:
            restored = await self._restore_hardware_cutoffs("weekly charge completion")
            if restored:
                ctrl._weekly_charge_saved_max_soc.clear()
                getattr(self, "_cutoff_applied_names", set()).clear()
                ctrl._weekly_charge_needs_restore = False
            else:
                ctrl._weekly_charge_needs_restore = True

        # Clear the normal top-charge pause so next week starts fresh.

        # Fire a one-shot delta-V capture for batteries that did not complete
        # the 60-second diagnostic measurement (measurement is best-effort).
        measured = getattr(ctrl, "_normal_balance_last_delta_v", {})
        for coordinator in ctrl.coordinators:
            if self._other_owner(coordinator):
                continue
            if (
                measurement_state is not None
                and measurement_state.get(coordinator) == "pending"
            ):
                # A BMS cutoff measurement gets its 60 s rest window in the
                # normal measurement handler; do not replace it with the
                # immediate completion snapshot.
                continue
            if coordinator in measured:
                continue
            if not coordinator.data:
                continue
            try:
                vmax = float(coordinator.data.get("max_cell_voltage"))
                vmin = float(coordinator.data.get("min_cell_voltage"))
            except (TypeError, ValueError):
                continue
            soc = coordinator.data.get("battery_soc")
            _LOGGER.info(
                "%s: Recording top-balance snapshot at completion: vmax=%.3f vmin=%.3f delta=%.4f V",
                coordinator.name, vmax, vmin, round(vmax - vmin, 4),
            )
            ctrl._normal_balance_last_delta_v[coordinator] = round(vmax - vmin, 4)
            if ctrl._balance_monitor is not None:
                await ctrl._balance_monitor.async_record_top_balance_measurement(
                    coordinator,
                    vmax,
                    vmin,
                    soc,
                    phase="top_charge_taper_complete",
                )

        # The scheduled owner has its own persisted maintenance latch. Only a
        # one-shot charge hands back to normal configured-ceiling hysteresis.
        for coordinator in ctrl.coordinators if one_shot else ():
            if (self._other_owner(coordinator)
                    or not getattr(coordinator, "is_available", True)
                    or not coordinator.data):
                continue
            if coordinator.enable_charge_hysteresis:
                coordinator._hysteresis_active = True
                current_soc = coordinator.data.get("battery_soc", 100) if coordinator.data else 100
                coordinator._hysteresis_base_soc = current_soc
                coordinator._hysteresis_latch_max_soc = coordinator.max_soc
                _LOGGER.debug(
                    "%s: Re-enabled hysteresis after weekly full charge (base SOC: %.1f%%)",
                    coordinator.name,
                    coordinator._hysteresis_base_soc,
                )

        await self.save_state()
