"""Opt-in, single-entry per-phase runtime.

Phase control is disabled unless explicitly configured. All commands are sent
through ChargeDischargeController._set_battery_power under its existing lock,
so hardware blockers, SOC and power ceilings remain authoritative.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite
from time import monotonic

from ..drivers import DELIVERED_AC_POWER_KEY
from .phase_channels import PhaseChannel, PhaseChannelManager
from .phase_meter_fallback import select_phase_meter

_LOGGER = logging.getLogger(__name__)
KEY = "phase_pd_channels"


@dataclass
class _GridChargeAttempt:
    requested_w: float
    reserved_w: float
    at: datetime
    last_attempt_at: float
    accepted: bool


@dataclass
class _DirectionTransition:
    """Accepted idle command and the meter horizon for one phase's reversal."""

    accepted_at: float | None = None
    meter_after: datetime | None = None


@dataclass
class _PhaseCommandReceipt:
    """Evidence from the final guarded writer for this one awaited call."""

    requested_w: float
    accepted_w: float | None = None


def configured_channels(entry, coordinators):
    """Resolve user-configured battery names and HA power sensors strictly."""
    raw = entry.data.get(KEY, [])
    if not isinstance(raw, list):
        raise ValueError("phase_pd_channels must be a list")
    names = {c.name: c for c in coordinators}
    if len(names) != len(coordinators):
        raise ValueError("Battery names must be unique for phase control")
    channels = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("Invalid phase channel")
        name = item.get("battery", "")
        if not item.get("enabled", False):
            continue
        if name not in names:
            raise ValueError(f"Unknown battery: {name}")
        channels.append(PhaseChannel(
            phase=item["phase"],
            battery_key=name,
            grid_sensor=item["grid_sensor"],
            enabled=bool(item.get("enabled", False)),
            target_w=float(item.get("target_w", 0)),
            deadband_w=float(item.get("deadband_w", 50)),
            min_command_interval_s=float(item.get("min_command_interval_s", 5)),
            max_step_w=float(item.get("max_step_w", 800)),
            kp=float(item.get("kp", 1)),
            kd=float(item.get("kd", 0)),
        ))
    return tuple(channels)


class PhaseRuntime:
    """Phase dispatcher and fail-safe for loss of both meter sources.

    A successful write means the driver accepted the request, not necessarily
    that AC power has already reached zero. Driver/poll telemetry must be
    checked separately before claiming the battery physically stopped.
    """

    STOP_RETRY_S = 5.0
    STOP_REASSERT_S = 30.0
    METER_RECOVERY_S = 10.0
    GRID_FEEDBACK_SETTLE_S = 4.0
    IDLE_RECHECK_S = 15.0

    def __init__(self, controller):
        self.controller = controller
        self.channels = configured_channels(
            controller.config_entry, controller.coordinators
        )
        self.manager = PhaseChannelManager(self.channels)
        self.by_name = {c.name: c for c in controller.coordinators}
        self.by_phase = {channel.phase: channel for channel in self.channels}
        self._initialized = set()
        self._fallback_by_phase = {
            item["phase"]: item.get("fallback_grid_sensor") or None
            for item in controller.config_entry.data.get(KEY, [])
            if isinstance(item, dict) and item.get("phase") in ("L1", "L2", "L3")
        }
        self.active_batteries = frozenset(
            c.battery_key for c in self.channels if c.enabled
        )
        # Only normal PD consumes these, never safety or grid-charge owners.
        self._pd_readings: dict[str, tuple[str, float]] = {}
        self._starting: dict[str, float] = {}
        self._meter_faulted = set()
        self._stop_confirmed = set()
        self._last_stop_attempt = {}
        self._last_stop_ack = {}
        self._recovery_started = {}
        self.safety_status = {}
        self._last_grid_charge_owner: dict[str, str] = {}
        self._soc_recovery = None
        self._predictive_soc_hold = None
        self._grid_charge_attempts: dict[str, _GridChargeAttempt] = {}
        self._grid_charge_feedback_w: dict[str, float] = {}
        self._grid_charge_pending_w: dict[str, float] = {}
        self._grid_charge_observed_raise: dict[str, tuple[float, datetime]] = {}
        self._direction_transitions: dict[str, _DirectionTransition] = {}
        self._idle_seen: dict[str, datetime] = {}
        self._idle_retried: set[str] = set()
        # Optional system limits are two independent budgets. Opposite flows
        # on different phases must never cancel each other's reservation.
        self._system_power_reserved: dict[str, tuple[float, float]] = {}
        self._command_receipts: dict[str, _PhaseCommandReceipt] = {}

    def record_accepted_command(self, owner, battery, net_power):
        """Receive the final, clamped setpoint only after the writer accepts it.

        The coordinator's commanded fields describe intent even on lost ACKs.
        They are therefore not sufficient evidence for acknowledging a lower
        request in the phase planner or freeing another phase's system budget.
        """
        if not isinstance(owner, str) or not owner.startswith("phase:"):
            return
        phase = owner[6:]
        receipt = self._command_receipts.get(phase)
        channel = self.by_phase.get(phase)
        if receipt is None or channel is None or channel.battery_key != battery.name:
            return
        try:
            value = float(net_power)
        except (TypeError, ValueError):
            return
        if (
            isinstance(net_power, bool) or not isfinite(value)
            or abs(value) > abs(receipt.requested_w)
            or value * receipt.requested_w < 0
        ):
            return
        receipt.accepted_w = value

    async def _write_phase_power(self, phase, battery, requested_w, *, force_write=False):
        """Write once and reserve the actual accepted or uncertain setpoint."""
        receipt = _PhaseCommandReceipt(requested_w)
        self._command_receipts[phase] = receipt
        try:
            accepted = await self.controller._set_battery_power(
                battery, max(0, requested_w), max(0, -requested_w),
                owner=f"phase:{phase}", force_write=force_write,
            )
        except Exception:
            self._reserve_grid_charge_attempt(phase, requested_w, accepted=False)
            raise
        finally:
            self._command_receipts.pop(phase, None)
        if (
            getattr(self.controller, "_phase_command_receipts_supported", False)
            and receipt.accepted_w is None
        ):
            # A recovery/wake can return True without accepting the original
            # request. Only an explicit final-writer receipt acknowledges it.
            accepted = False
        # Lightweight third-party/test writers may only implement the bool
        # contract; absent an explicit receipt, reserve the original request.
        actual = (
            receipt.accepted_w if accepted and receipt.accepted_w is not None
            else requested_w
        )
        self._reserve_grid_charge_attempt(phase, actual, accepted=bool(accepted))
        return bool(accepted), actual

    def _refresh_grid_charge_feedback(self, wall_now):
        """Reserve attempted watts until AC and both meters have caught up.

        A write ACK is never a measurement. In particular Zendure's HTTP 200
        does not prove its inverter accepted the command. AC feedback may also
        arrive before the grid meter; credit an increase only after all three
        have reported beyond the command's settling window.
        """
        ctl = self.controller
        global_state = ctl.hass.states.get(getattr(ctl, "consumption_sensor", ""))
        global_stamp = getattr(global_state, "last_reported", None)
        pending = {}
        for channel in self.channels:
            phase = channel.phase
            battery = self.by_name[channel.battery_key]
            data = battery.data or {}
            # A known AC key with missing data must not fall back to DC cell
            # charging: the MIX PRO can absorb solar without importing AC.
            if "ac_power" in data:
                key, sign = "ac_power", -1
            elif DELIVERED_AC_POWER_KEY in data:
                key, sign = DELIVERED_AC_POWER_KEY, 1
            else:
                key, sign = "battery_power", 1
            try:
                measured = float(data[key]) * sign
                if not isfinite(measured):
                    measured = None
            except (KeyError, TypeError, ValueError):
                measured = None
            times = getattr(battery, "_key_update_times", None)
            sample_stamp = times.get(key) if times is not None else wall_now
            if times is not None and (
                sample_stamp is None
                or not 0 <= (wall_now - sample_stamp).total_seconds() <= 15
            ):
                measured = None
            selected = select_phase_meter(
                ctl.hass.states, phase=phase,
                primary_entity_id=channel.grid_sensor,
                fallback_entity_id=self._fallback_by_phase.get(phase),
                max_age_s=15,
            )
            phase_state = ctl.hass.states.get(selected.entity_id) if selected.entity_id else None
            phase_stamp = getattr(phase_state, "last_reported", None)
            attempt = self._grid_charge_attempts.get(phase)
            other_owner = (
                ctl._is_battery_manual_owned(battery)
                or ctl._is_backup_function_active(battery)
                or ctl._is_manual_slot_owned(battery)
            )
            if other_owner:
                try:
                    owned_request = float(getattr(battery, "commanded_charge_power", 0) or 0)
                    owned_request -= float(getattr(battery, "commanded_discharge_power", 0) or 0)
                except (TypeError, ValueError):
                    owned_request = None
                if (owned_request is not None and isfinite(owned_request)
                        and (attempt is None or attempt.requested_w != owned_request)):
                    # Observe the current owner's new intent without writing.
                    # Reserve increases now; confirm reductions by the same
                    # post-command feedback required for automatic requests.
                    self._reserve_grid_charge_attempt(phase, owned_request)
                    attempt = self._grid_charge_attempts[phase]
            settled_after = (
                attempt.at + timedelta(seconds=self.GRID_FEEDBACK_SETTLE_S)
                if attempt is not None else sample_stamp
            )
            settled = (
                measured is not None and settled_after is not None
                and selected.reading.power_w is not None
                and all(stamp is not None and stamp >= settled_after
                        for stamp in (sample_stamp, phase_stamp, global_stamp))
            )
            self._refresh_system_power_reservation(
                phase, battery, measured, attempt, settled,
            )
            previous = self._grid_charge_feedback_w.get(phase, 0.0)
            prior = self.manager.planner.states[channel.battery_key]
            if measured is None:
                # Unknown delivery grants no charging credit, and cannot hide
                # the import cost of stopping a previously commanded discharge.
                credit = min(previous, 0.0, prior.last_command_w)
                self._grid_charge_observed_raise.pop(phase, None)
            elif measured <= previous:
                credit = measured
                self._grid_charge_observed_raise.pop(phase, None)
            else:
                # The inverter may finally start an hour after an accepted
                # command. Old-but-fresh meters can then predate the real AC
                # increase despite being well past the original settle timer.
                # Keep the minimum sustained increase and its first sample;
                # repeated/noisy samples must not postpone that timestamp.
                raised = self._grid_charge_observed_raise.get(phase)
                if raised is None:
                    raised = (measured, sample_stamp)
                else:
                    raised = (min(raised[0], measured), raised[1])
                self._grid_charge_observed_raise[phase] = raised
                meters_saw_raise = all(
                    stamp is not None and stamp >= raised[1]
                    for stamp in (phase_stamp, global_stamp)
                )
                if settled and meters_saw_raise:
                    credit = raised[0]
                    self._grid_charge_observed_raise.pop(phase, None)
                else:
                    credit = previous
            self._grid_charge_feedback_w[phase] = credit
            if (
                settled and measured == 0 and credit == 0
                and phase in self._stop_confirmed
                and attempt is not None and attempt.accepted
                and attempt.requested_w == 0 and prior.last_command_w < 0
            ):
                # A confirmed stop plus settled AC/grid feedback supersedes
                # an obsolete discharge in the PD history. Otherwise the SOC
                # hold repeatedly stops that historical command and prevents
                # a new charge, even though the inverter is already idle.
                # An ACK alone, or a later nonzero attempt, cannot do this.
                prior.last_command_w = 0.0
            if attempt is not None:
                if settled:
                    attempt.reserved_w = attempt.requested_w
                reserved = attempt.reserved_w
            else:
                reserved = 0.0
            # A delayed older command can arrive after a later stop. Its
            # observed AC rise still needs room until both meters include it.
            pending[phase] = max(0.0, max(reserved, measured if measured is not None else credit) - credit)
        self._grid_charge_pending_w = pending
        self._tempo_reserved_increment_w = sum(pending.values())

    def _reserve_grid_charge_attempt(self, phase, command_w, *, accepted=True):
        """Keep unmeasured increases, including uncertain writes, reserved."""
        from homeassistant.util import dt as dt_util
        old = self._grid_charge_attempts.get(phase)
        reserved = max(command_w, old.reserved_w if old is not None else command_w)
        # Revalidation is often a no-op at the driver. Do not keep moving the
        # settling deadline ahead of a slower (but still fresh) grid meter.
        started = (
            old.at if old is not None and old.requested_w == command_w
            and (old.accepted or not accepted) else dt_util.utcnow()
        )
        self._grid_charge_attempts[phase] = _GridChargeAttempt(
            command_w, reserved, started, monotonic(), accepted,
        )
        before = self._grid_charge_pending_w.get(phase, 0.0)
        after = max(0.0, reserved - self._grid_charge_feedback_w.get(phase, 0.0))
        # Never make room for another phase based on a reduction's ACK alone.
        self._tempo_reserved_increment_w = (
            getattr(self, "_tempo_reserved_increment_w", 0.0)
            + max(0.0, after - before)
        )
        self._grid_charge_pending_w[phase] = max(before, after)
        charge, discharge = self._system_power_reserved.get(phase, (0.0, 0.0))
        self._system_power_reserved[phase] = (
            max(charge, command_w, 0.0), max(discharge, -command_w, 0.0),
        )

    @staticmethod
    def _nonnegative_power(value):
        """Treat malformed optional telemetry as absent, never as spare watts."""
        if isinstance(value, bool):
            return None
        try:
            value = float(value)
        except (TypeError, ValueError):
            return None
        return max(0.0, value) if isfinite(value) else None

    def _configured_system_cap(self, charging):
        getter = getattr(self.controller, "_configured_system_limit", None)
        return self._nonnegative_power(getter(charging)) if callable(getter) else 0.0

    def _unknown_system_power(self, battery, charging):
        """No AC sample at startup cannot establish an idle peer battery."""
        key = "charge" if charging else "discharge"
        ceiling = self._nonnegative_power(getattr(
            battery, f"effective_max_{key}_power",
            getattr(battery, f"max_{key}_power", None),
        ))
        return ceiling if ceiling is not None else (self._configured_system_cap(charging) or 0.0)

    def _refresh_system_power_reservation(self, phase, battery, measured, attempt, settled):
        """Release directional watts only after accepted, settled feedback.

        A failed ACK or an old AC reading cannot fund a new command on another
        phase. A positive charging request and a negative discharge request
        use separate totals, even when their net grid power would be zero.
        """
        if not any(self._configured_system_cap(direction) for direction in (True, False)):
            return
        previous = self._system_power_reserved.get(phase)
        if previous is None:
            previous = (
                self._unknown_system_power(battery, True),
                self._unknown_system_power(battery, False),
            ) if measured is None else (max(0.0, measured), max(0.0, -measured))
        requested = attempt.requested_w if attempt is not None else 0.0
        current = (
            max(0.0, measured or 0.0, requested,
                self._nonnegative_power(getattr(battery, "commanded_charge_power", 0)) or 0.0),
            max(0.0, -(measured or 0.0), -requested,
                self._nonnegative_power(getattr(battery, "commanded_discharge_power", 0)) or 0.0),
        )
        if attempt is not None and attempt.accepted and settled:
            self._system_power_reserved[phase] = current
        else:
            self._system_power_reserved[phase] = tuple(
                max(old, new) for old, new in zip(previous, current, strict=True)
            )

    def _system_power_limits(self, phase, charge_limit, discharge_limit):
        """Bound one phase by the remaining same-direction system capacity.

        Preserve existing phase orders before spending spare capacity, in the
        configured dispatch order. This never redistributes a local PD error
        or permits importing on one phase to enlarge another's discharge cap.
        """
        from homeassistant.util import dt as dt_util
        wall_now = dt_util.utcnow()
        for charging, limit in ((True, charge_limit), (False, discharge_limit)):
            cap = self._configured_system_cap(charging)
            if not cap:
                continue
            index = 0 if charging else 1
            reserved = sum(
                watts[index] for other, watts in self._system_power_reserved.items()
                if other != phase
            )
            # Batteries outside this runtime still consume the optional
            # system budget. Their owner remains authoritative: observe them,
            # but never issue a command on their behalf.
            for other in self.controller.coordinators:
                if other.name in self.active_batteries:
                    continue
                data = other.data or {}
                if "ac_power" in data:
                    key, sign = "ac_power", -1
                elif DELIVERED_AC_POWER_KEY in data:
                    key, sign = DELIVERED_AC_POWER_KEY, 1
                else:
                    key, sign = "battery_power", 1
                raw = data.get(key)
                try:
                    measured = float(raw) * sign
                    if isinstance(raw, bool) or not isfinite(measured):
                        raise ValueError
                except (TypeError, ValueError):
                    measured = None
                times = getattr(other, "_key_update_times", None)
                if times is not None:
                    stamp = times.get(key)
                    try:
                        fresh = stamp is not None and 0 <= (wall_now - stamp).total_seconds() <= 15
                    except (TypeError, AttributeError):
                        fresh = False
                    if not fresh:
                        measured = None
                commanded = self._nonnegative_power(getattr(
                    other, "commanded_charge_power" if charging else "commanded_discharge_power", None,
                ))
                observed = (
                    max(0.0, measured if charging else -measured)
                    if measured is not None else self._unknown_system_power(other, charging)
                )
                reserved += max(observed, commanded or 0.0)
            allowed = min(limit, max(0.0, cap - reserved))
            if charging:
                charge_limit = allowed
            else:
                discharge_limit = allowed
        return charge_limit, discharge_limit

    def _performance(self, phase):
        """Return optional instrumentation without affecting battery control."""
        from ..const import DOMAIN
        data = getattr(self.controller.hass, "data", {}).get(DOMAIN, {}).get(
            getattr(self.controller.config_entry, "entry_id", ""), {}
        )
        tracker = data.get("phase_performance")
        return tracker.phase(phase) if tracker is not None else None

    def _invalidate_stop_ack(self, phase):
        """A nonzero attempt invalidates a previous stop, even if its ACK fails.

        A failed acknowledgement does not prove the request never reached the
        inverter. The next safety stop must be an actual write, not reuse the
        startup stop or wait for its 30-second reassertion interval.
        """
        phase = phase
        self._stop_confirmed.discard(phase)
        self._last_stop_attempt.pop(phase, None)
        self._last_stop_ack.pop(phase, None)

    def _invalidate_direction_stop(self, phase):
        """An intervening owner may have changed power since our idle ACK."""
        transition = self._direction_transitions.get(phase)
        if transition is not None:
            transition.accepted_at = None
            transition.meter_after = None
            self._invalidate_stop_ack(phase)

    async def _force_zero(self, channel, battery, *, now):
        """Demand 0W/0W at the existing guarded, serialized write boundary.

        Never infer an ACK from the planner's last command (it may be zero
        while the physical battery still has a nonzero setpoint).
        """
        phase = channel.phase
        last_attempt = self._last_stop_attempt.get(phase)
        interval = (
            self.STOP_REASSERT_S if phase in self._stop_confirmed
            else self.STOP_RETRY_S
        )
        if last_attempt is not None and now - last_attempt < interval:
            return phase in self._stop_confirmed
        self._last_stop_attempt[phase] = now
        try:
            ok, _actual = await self._write_phase_power(
                phase, battery, 0, force_write=True,
            )
        except Exception:
            _LOGGER.exception(
                "Phase %s: 0W safety command failed unexpectedly", phase
            )
            ok = False
        perf = self._performance(phase)
        if perf is not None:
            perf.command(accepted=ok, standby=True)
        if ok:
            self._forget_phase_sample(phase)
            self.manager.acknowledge(phase, 0, now=now)
            self._idle_seen.pop(phase, None)
            self._idle_retried.discard(phase)
            self._initialized.add(phase)
            self._stop_confirmed.add(phase)
            self._last_stop_ack[phase] = now
            transition = self._direction_transitions.get(phase)
            if transition is not None and transition.accepted_at is None:
                from homeassistant.util import dt as dt_util
                transition.accepted_at = now
                transition.meter_after = dt_util.utcnow() + timedelta(
                    seconds=self._direction_settle_s(battery)
                )
                # The idle handoff changes the PD baseline. An old derivative
                # must not kick the opposite command when this phase resumes.
                prior = self.manager.planner.states[channel.battery_key]
                prior.previous_error = None
                prior.pending_error = None
        else:
            self._stop_confirmed.discard(phase)
            _LOGGER.error(
                "Phase %s: FAILED to command charge=0W discharge=0W; "
                "battery may still be operating, check it immediately", phase
            )
        return ok

    @staticmethod
    def _direction_settle_s(battery):
        """Use this inverter's latency; another phase must not pace it."""
        from ..const import PD_ZERO_CROSS_MIN_HOLD_S
        capabilities = getattr(battery, "capabilities", None)
        latency = getattr(capabilities, "actuator_latency_s", 0.0)
        try:
            latency = float(latency)
        except (TypeError, ValueError):
            latency = 0.0
        if not isfinite(latency):
            latency = 0.0
        return max(PD_ZERO_CROSS_MIN_HOLD_S, 2.0 * latency)

    async def _wait_direction_transition(self, channel, battery, selected, *, now):
        """Keep an accepted idle handoff through a fresh post-settle sample.

        This confirms a command and waits for the actuator/meter to settle;
        it never claims that a write ACK measured physical AC power at zero.
        The next cycle recomputes the request, so a transient reversal is not
        replayed after the wait. Protective reductions run before this gate.
        """
        phase = channel.phase
        transition = self._direction_transitions.get(phase)
        if transition is None:
            return False
        if transition.accepted_at is None:
            ok = await self._force_zero(channel, battery, now=now)
            self.safety_status[phase] = (
                "direction_change_stop_command_accepted" if ok
                else "direction_change_stop_unconfirmed"
            )
            return True
        if now - transition.accepted_at < self._direction_settle_s(battery):
            self.safety_status[phase] = "direction_change_settling"
            return True
        state = self.controller.hass.states.get(selected.entity_id)
        stamp = (getattr(state, "last_reported", None)
                 or getattr(state, "last_updated", None))
        if stamp is None or stamp < transition.meter_after:
            self.safety_status[phase] = "direction_change_waiting_fresh_meter"
            return True
        self._direction_transitions.pop(phase, None)
        return False

    def _forget_phase_sample(self, phase):
        self._pd_readings.pop(phase, None)
        self._starting.pop(phase, None)

    def _confirmed_increase(self, channel, battery, selected, previous, proposed, wall_now):
        """A phase can still ramp on equal watts after a confirmed step.

        A new meter timestamp alone can be a republished value. Require
        independent AC evidence of the last order and a subsequent meter
        report past settling. Never repeat a reduction on unchanged watts.
        """
        if not previous or proposed is None or (proposed - previous) * previous <= 0:
            return False
        attempt = self._grid_charge_attempts.get(channel.phase)
        if not attempt or not attempt.accepted or attempt.requested_w != previous:
            return False
        key = DELIVERED_AC_POWER_KEY if DELIVERED_AC_POWER_KEY in battery.data else "ac_power"
        ac_at = getattr(battery, "_key_update_times", {}).get(key)
        meter = self.controller.hass.states.get(selected.entity_id)
        meter_at = getattr(meter, "last_reported", None)
        delay = max(self.GRID_FEEDBACK_SETTLE_S, self._direction_settle_s(battery))
        try:
            measured = float(battery.data[key]) * (1 if key == DELIVERED_AC_POWER_KEY else -1)
            return (
                isfinite(measured) and abs(measured - previous) <= 0.1 * abs(previous)
                and attempt.at + timedelta(seconds=delay) <= ac_at <= meter_at <= wall_now
            )
        except (KeyError, TypeError, ValueError):
            return False

    def _limit_start(self, channel, battery, error, previous, proposed, now, wall_now):
        """Do not stack a new increase on a slow, still silent inverter.

        A changing meter can otherwise wind the order up while the relay
        engages. Never take power away from an already running battery on
        the strength of a late AC reading, nor use a neighbouring phase.
        """
        from ..const import DISCHARGE_ENGAGE_GRACE_S, ENGAGE_STARTED_W

        phase = channel.phase
        since = self._starting.get(phase)
        if since is None or not previous:
            return proposed
        caps = getattr(battery, "capabilities", None)
        grace = getattr(caps, "engage_grace_s", None) or DISCHARGE_ENGAGE_GRACE_S
        if now - since >= grace:
            self._starting.pop(phase, None)
            return proposed
        data = battery.data
        key = DELIVERED_AC_POWER_KEY if DELIVERED_AC_POWER_KEY in data else "ac_power"
        try:
            measured = float(data[key]) * (1 if key == DELIVERED_AC_POWER_KEY else -1)
        except (KeyError, TypeError, ValueError):
            return proposed
        times = getattr(battery, "_key_update_times", None)
        if times is not None:
            stamp = times.get(key)
            attempt = self._grid_charge_attempts.get(phase)
            if (stamp is None or attempt is None or stamp <= attempt.at
                    or not 0 <= (wall_now - stamp).total_seconds() <= 15):
                measured = 0.0
        sign = 1 if previous > 0 else -1
        if isfinite(measured) and sign * measured >= min(ENGAGE_STARTED_W, abs(previous) / 2):
            self._starting.pop(phase, None)
            return proposed
        if proposed is None or sign * proposed <= abs(previous):
            return proposed
        # While AC trails, at most the uncompensated demand. A lost
        # setpoint on the MIX AC+ is handled separately by the retry gate.
        ceiling = max(abs(previous), -sign * error)
        return sign * min(abs(proposed), ceiling) if ceiling > abs(previous) else None

    def _check_idle_setpoint(self, channel, battery, selected, prior, proposed, wall_now):
        """Bound normal PD after an accepted order with no AC or cell movement.

        Only the 4000 MIX AC+ supplies this coherent poll marker. A sleeping
        inverter can need several seconds to respond. Do not accumulate the
        same grid error each cycle or leave a dropped order stuck at the cap.
        """
        phase = channel.phase
        data = battery.data
        feedback = data.get("mix_ac_feedback")
        previous = prior.last_command_w
        if feedback is None or not previous:
            return proposed, None
        attempt = self._grid_charge_attempts.get(phase)
        times = getattr(battery, "_key_update_times", {})
        stamp = times.get("mix_ac_feedback")
        fresh = (
            attempt is not None and stamp is not None and stamp > attempt.at
            and 0 <= (wall_now - stamp).total_seconds() <= 15
        )
        if not fresh:
            self._idle_seen.pop(phase, None)
            if proposed is not None and (proposed - previous) * previous > 0:
                return None, "idle_waiting_feedback"
            return proposed, None
        if feedback == "moving":
            self._idle_seen.pop(phase, None)
            if (data.get(DELIVERED_AC_POWER_KEY) or 0) * previous > 0:
                self._idle_retried.discard(phase)
            return proposed, None

        error = selected.reading.power_w - channel.target_w
        if feedback not in ("reset", "held"):
            self._idle_seen.pop(phase, None)
            if proposed is not None and (proposed - previous) * previous > 0:
                return None, "idle_feedback_" + feedback
            return proposed, None
        # If the load vanished, cancel the pending order via the existing
        # zero-before-reversal interlock. Never subtract from fictional watts.
        if abs(error) <= channel.deadband_w or error * previous >= 0:
            if proposed is None and (stamp - attempt.at).total_seconds() < self.IDLE_RECHECK_S:
                return None, "idle_waiting_feedback"
            return 0, None
        # A retained nonzero limit with no movement may be a device-side hold.
        # Only a confirmed *lost* setpoint qualifies for a replacement.
        if feedback == "held":
            self._idle_seen.pop(phase, None)
            return None, "idle_limit_retained"
        if phase in self._idle_retried:
            return None, "idle_setpoint_not_applied"
        first = self._idle_seen.setdefault(phase, stamp)
        after = attempt.at + timedelta(
            seconds=max(self.IDLE_RECHECK_S, channel.min_command_interval_s)
        )
        meter = self.controller.hass.states.get(selected.entity_id)
        meter_stamp = getattr(meter, "last_reported", None)
        if (stamp <= first or stamp < after or meter_stamp is None
                or not max(first, after) <= meter_stamp <= wall_now
                or not attempt.accepted or attempt.requested_w != previous):
            return None, "idle_waiting_feedback"

        # Never fight a different active order or an SOC cutoff. The guarded
        # writer still applies all live power limits and ownership checks.
        native = battery.driver.net_power_from_data(data)
        soc = data.get("battery_soc")
        cutoff_key = "min_soc" if previous < 0 else "soc_set"
        cutoff = data.get(cutoff_key)
        if (native != 0 or times.get("battery_soc") != stamp or times.get(cutoff_key) != stamp
                or soc is None or not isfinite(soc) or cutoff is None or not isfinite(cutoff)
                or (previous < 0 and soc <= max(battery.min_soc, cutoff))
                or (previous > 0 and soc >= min(battery.max_soc, cutoff))):
            return None, "idle_setpoint_blocked"
        retry = int(min(abs(previous), channel.max_step_w, abs(error) * min(1.0, channel.kp)))
        if not retry:
            return None, "idle_setpoint_blocked"
        self._idle_retried.add(phase)
        return (retry if previous > 0 else -retry), "idle_retry"

    def _hold_safety_override(self, channel, battery, phase_grid_w):
        """Economic SOC retention must not prevent protective discharge.

        Also consider the import increase caused by STOPPING a discharge, not
        just the meter reading that already benefits from that discharge.
        """
        from math import isfinite
        ctl = self.controller
        try:
            override = getattr(ctl, "_capacity_protection_overrides_curtailment", None)
            capacity_action = getattr(ctl, "_capacity_protection_status", {}).get("action")
            if (callable(override) and override()
                    and capacity_action not in {"conserving", "charging"}):
                return True
            if getattr(ctl, "_predictive_demand_state", None) in {
                "peak_shaving", "emergency_discharge",
            }:
                return True
            prior = self.manager.planner.states[channel.battery_key]
            release_w = max(0.0, -float(prior.last_command_w))
            delivered = getattr(ctl, "_coordinator_delivered_power", None)
            if callable(delivered):
                measured = delivered(battery)
                if measured is not None and isfinite(float(measured)):
                    release_w = max(release_w, -float(measured))
            margin = max(50.0, channel.deadband_w)
            # Retaining SOC may not stop a discharge that currently keeps the
            # phase inside its contractual envelope. This is the real grid
            # allowance, not the historical small Tempo charging budget.
            from .grid_charge_limits import phase_grid_import_limit_w
            phase_limit = phase_grid_import_limit_w(ctl)
            if (phase_limit <= 0 or not isfinite(float(phase_grid_w))
                    or float(phase_grid_w) + release_w >= phase_limit - margin):
                return True
            # Configured current/fuse protection remains an independent,
            # potentially tighter bound than the contractual watt ceiling.
            limiter = getattr(ctl, "_phase_power_limiter", None)
            if limiter is not None and getattr(limiter, "enabled", False):
                physical_phase = limiter._battery_phase(battery)
                if physical_phase is not None:
                    snapshot = limiter.phase_snapshot(physical_phase)
                    if snapshot.get("reason") != "not_configured":
                        if snapshot.get("degraded"):
                            return True
                        from ..const import (
                            PHASE_BATTERY_POWER_FACTOR, PHASE_NOMINAL_VOLTAGE_V,
                        )
                        watts_per_amp = (
                            PHASE_NOMINAL_VOLTAGE_V * PHASE_BATTERY_POWER_FACTOR
                        )
                        reading_a = float(snapshot["reading_a"])
                        limit_a = float(snapshot["limit_a"])
                        if not (isfinite(reading_a) and isfinite(limit_a) and limit_a > 0):
                            return True
                        if reading_a + release_w / watts_per_amp >= limit_a - margin / watts_per_amp:
                            return True
            global_state = ctl.hass.states.get(ctl.consumption_sensor)
            global_power = ctl._apply_meter_transform(global_state)
            report = (getattr(global_state, "last_reported", None)
                      or getattr(global_state, "last_updated", None))
            if (global_power is None or not isfinite(float(global_power))
                    or report is None or not ctl._sensor_is_within_stale_tolerance(report)):
                return True
            global_limit = float(ctl._predictive_charge_ceiling())
            if not isfinite(global_limit) or global_limit <= 0:
                return True
            reserved = getattr(self, "_tempo_reserved_increment_w", 0.0)
            return float(global_power) + release_w + reserved >= global_limit - margin
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            # An uncertain safety envelope must not impose a new stop on the
            # protection/regulation path. It never authorizes extra charging.
            return True

    def _capacity_reserve_limit(self, channel, battery, phase_grid_w, maximum):
        """Keep this battery's SOC reserve without stopping protective discharge.

        The upstream reserve uses fleet SOC and a global stop. Independent PD
        instead gates this battery's discharge only. Local contract/current
        excess may still be covered; a global peak must never become another
        phase's PD error. Preserve an existing discharge when stopping it would
        exhaust aggregate headroom, without allocating a new global shave.
        """
        ctl = self.controller
        if not getattr(ctl, "capacity_protection_enabled", False):
            return maximum, False, False, None
        try:
            soc = float((battery.data or {}).get("battery_soc"))
            threshold = float(ctl.capacity_protection_soc_threshold)
        except (AttributeError, TypeError, ValueError, OverflowError):
            return maximum, False, False, None
        if not (isfinite(soc) and isfinite(threshold) and soc < threshold):
            return maximum, False, False, None

        prior = self.manager.planner.states[channel.battery_key]
        release_w = max(0.0, -prior.last_command_w)
        delivered = getattr(ctl, "_coordinator_delivered_power", None)
        measured = delivered(battery) if callable(delivered) else None
        if measured is None:
            measured = (battery.data or {}).get(DELIVERED_AC_POWER_KEY)
        try:
            measured = float(measured)
            if not isfinite(measured):
                measured = None
        except (TypeError, ValueError, OverflowError):
            measured = None
        possible_release_w = max(release_w, -measured if measured is not None else 0.0)
        times = getattr(battery, "_key_update_times", None)
        if times is not None:
            from homeassistant.util import dt as dt_util
            data = battery.data or {}
            key = (
                "ac_power" if data.get("ac_power") is not None
                else DELIVERED_AC_POWER_KEY if data.get(DELIVERED_AC_POWER_KEY) is not None
                else "battery_power"
            )
            sampled_at = times.get(key)
            attempt = self._grid_charge_attempts.get(channel.phase)
            if (sampled_at is None
                    or not 0 <= (dt_util.utcnow() - sampled_at).total_seconds() <= 15
                    or (attempt is not None and sampled_at < attempt.at)):
                # Old delivery may still justify repeating a stop, but cannot
                # authorize a new protective discharge beyond the current order.
                measured = None
        if measured is not None:
            release_w = max(release_w, -measured)
        uncertain_release = possible_release_w > release_w

        # A zero command raises import by the existing discharge. Reconstruct
        # that release conservatively; a delayed charge sample cannot authorize
        # a discharge simply by making the estimated home load look negative.
        from .grid_charge_limits import phase_grid_import_limit_w
        margin = max(50.0, channel.deadband_w)
        phase_limit = phase_grid_import_limit_w(ctl)
        required = (
            max(0.0, phase_grid_w + release_w - phase_limit + margin)
            if phase_limit > 0 else release_w
        )
        wait_for_ac = uncertain_release and (
            phase_limit <= 0 or phase_grid_w + possible_release_w >= phase_limit - margin
        )

        # Current protection may be tighter than the contractual watts. Missing
        # safety data must not impose a new stop on a discharge already running.
        limiter = getattr(ctl, "_phase_power_limiter", None)
        if limiter is not None and getattr(limiter, "enabled", False):
            physical_phase = limiter._battery_phase(battery)
            if physical_phase is not None:
                snapshot = limiter.phase_snapshot(physical_phase)
                if snapshot.get("reason") != "not_configured":
                    try:
                        from ..const import PHASE_BATTERY_POWER_FACTOR, PHASE_NOMINAL_VOLTAGE_V
                        watts_per_amp = PHASE_NOMINAL_VOLTAGE_V * PHASE_BATTERY_POWER_FACTOR
                        reading_a = float(snapshot["reading_a"])
                        limit_a = float(snapshot["limit_a"])
                        if snapshot.get("degraded") or not (
                            isfinite(reading_a) and isfinite(limit_a) and limit_a > 0
                        ):
                            raise ValueError("Uncertain phase current envelope")
                        required = max(
                            required,
                            release_w + (reading_a - limit_a) * watts_per_amp + margin,
                        )
                        wait_for_ac |= uncertain_release and (
                            possible_release_w + (reading_a - limit_a) * watts_per_amp + margin > 0
                        )
                    except (KeyError, TypeError, ValueError, OverflowError):
                        required = max(required, release_w)
                        wait_for_ac |= uncertain_release

        if possible_release_w > 0:
            # Only keep discharge already needed by the aggregate envelope.
            # Earlier reductions in this same pass reserve their import rise,
            # so the following phases cannot spend the same headroom twice.
            try:
                state = ctl.hass.states.get(ctl.consumption_sensor)
                grid = ctl._apply_meter_transform(state)
                report = (getattr(state, "last_reported", None)
                          or getattr(state, "last_updated", None))
                limit = float(ctl._predictive_charge_ceiling())
                if (grid is None or not isfinite(float(grid)) or report is None
                        or not ctl._sensor_is_within_stale_tolerance(report)
                        or not isfinite(limit) or limit <= 0):
                    raise ValueError("Uncertain aggregate envelope")
                pending = max(
                    0.0,
                    getattr(self, "_tempo_reserved_increment_w", 0.0)
                    - self._grid_charge_pending_w.get(channel.phase, 0.0),
                )
                global_required = min(
                    release_w, max(0.0, float(grid) + release_w + pending - limit + margin),
                )
                required = max(required, global_required)
                wait_for_ac |= uncertain_release and (
                    float(grid) + possible_release_w + pending >= limit - margin
                )
            except (AttributeError, TypeError, ValueError, OverflowError):
                required = max(required, release_w)
                wait_for_ac |= uncertain_release

        # An old discharge may still be physically running after a zero ACK.
        # If stopping it might overload a meter, wait for real AC feedback:
        # neither re-start a discharge from stale data nor repeat that stop.
        # Absolute discharge ceilings/blockers retain their stop priority.
        wait_for_ac &= maximum > 0 and max(0.0, -prior.last_command_w) <= maximum
        return min(maximum, max(0.0, required)), True, wait_for_ac, measured

    @property
    def predictive_soc_hold_status(self):
        """Read-only per-phase retention diagnostics for the preview sensor."""
        return self._predictive_soc_hold.snapshot() if self._predictive_soc_hold else {}

    @property
    def predictive_reserve_recharge_status(self):
        """Current eligible reserve requests, never evidence of delivered W."""
        hold = self._predictive_soc_hold
        if hold is None:
            return {}
        from homeassistant.util import dt as dt_util
        now = dt_util.now()
        requests = {}
        for channel in self.channels:
            phase = channel.phase
            if hold.status.get(phase, {}).get("state") == "suspended_for_safety":
                continue
            battery = self.by_name[channel.battery_key]
            target = hold.recharge_target(phase, battery, now=now)
            if target is not None:
                requests[phase] = {
                    "battery": battery.name,
                    "target_soc": target,
                    "until": hold.records[phase]["until"],
                }
        return requests

    async def run(self):
        ctl = self.controller
        from homeassistant.util import dt as dt_util
        wall_now = dt_util.now()
        # Refresh even on a manual/EV early return: manual/disable cancels its
        # reservation; EV pause suspends it. Neither grants new power writes.
        if self.active_batteries and (
            self._predictive_soc_hold is not None
            or getattr(ctl, "predictive_charging_enabled", False)
        ):
            if self._predictive_soc_hold is None:
                from .predictive_soc_hold import PredictiveSocHold
                self._predictive_soc_hold = PredictiveSocHold(ctl, self.channels)
            await self._predictive_soc_hold.async_refresh(wall_now)
        if not self.active_batteries or ctl.manual_mode_enabled or ctl.ev_charging_pause_enabled:
            self._pd_readings.clear()
            self._starting.clear()
            for phase in self._direction_transitions:
                self._invalidate_direction_stop(phase)
            if any(self._configured_system_cap(direction) for direction in (True, False)):
                # The manual/pause handler may have stopped the hardware
                # outside this runtime. On resumption establish fresh accepted
                # zero orders before reconciling its old system reservations.
                # This issues no writes while another owner is active.
                for phase in self.by_phase:
                    self._initialized.discard(phase)
                    self._invalidate_stop_ack(phase)
            return
        # Lazy restoration keeps this optional feature inert when disabled.
        # It does not depend on the dashboard being open or the sensor enabled.
        from .phase_soc_recovery import settings_for
        if self._soc_recovery is not None or any(
            settings_for(ctl.config_entry, c.phase).enabled for c in self.channels
        ):
            if self._soc_recovery is None:
                from ..phase_recovery_config import get_manager
                self._soc_recovery = get_manager(ctl.hass, ctl.config_entry)
            await self._soc_recovery.async_load()
        self._refresh_grid_charge_feedback(wall_now)
        for channel in self.channels:
            if not channel.enabled:
                continue
            phase = channel.phase
            battery = self.by_name[channel.battery_key]
            now = monotonic()
            # Respect other owner modes: no unsolicited commands while a
            # manual operator / backup / manual slot owns the battery.
            if (
                not battery.is_available
                or battery.data is None
                or ctl._is_battery_manual_owned(battery)
                or ctl._is_backup_function_active(battery)
                or battery.rs485_user_disabled
                or ctl._is_manual_slot_owned(battery)
            ):
                self._invalidate_direction_stop(phase)
                self._forget_phase_sample(phase)
                self.safety_status[phase] = "battery_unavailable_or_other_owner"
                continue

            selected = select_phase_meter(
                ctl.hass.states,
                phase=phase,
                primary_entity_id=channel.grid_sensor,
                fallback_entity_id=self._fallback_by_phase.get(phase),
                max_age_s=15,
            )
            if selected.reading.power_w is None:
                self._forget_phase_sample(phase)
                # Both sensors invalid: never plan or write a nonzero command.
                # Force a standby command even if the planner *believes* the
                # last command was zero; retry failures and reassert on a timer.
                if phase not in self._meter_faulted:
                    # A new meter fault always demands a fresh real standby
                    # write, even when startup previously ACKed 0W.
                    self._stop_confirmed.discard(phase)
                    self._last_stop_attempt.pop(phase, None)
                    _LOGGER.error(
                        "Phase %s lost all grid power sensors "
                        "(primary=%s, secondary=%s): forcing battery standby",
                        phase, selected.primary_reason, selected.fallback_reason,
                    )
                self._meter_faulted.add(phase)
                self._recovery_started.pop(phase, None)
                await self._force_zero(channel, battery, now=now)
                self.safety_status[phase] = (
                    "meter_lost_stop_command_accepted" if phase in self._stop_confirmed
                    else "meter_lost_stop_unconfirmed"
                )
                continue

            if selected.source == "fallback":
                _LOGGER.debug(
                    "Phase %s: using fallback sensor %s (primary: %s)",
                    phase, selected.entity_id, selected.primary_reason,
                )

            if phase in self._meter_faulted:
                # Do not jump directly from sensor recovery into discharge:
                # insist on a confirmed standby and 10s continuous freshness.
                if phase not in self._stop_confirmed:
                    await self._force_zero(channel, battery, now=now)
                    self.safety_status[phase] = "meter_recovered_stop_unconfirmed"
                    continue
                since = self._recovery_started.setdefault(phase, now)
                if now - since < self.METER_RECOVERY_S:
                    self.safety_status[phase] = "meter_recovery_wait"
                    continue
                self._meter_faulted.remove(phase)
                self._recovery_started.pop(phase, None)
                self._stop_confirmed.discard(phase)
                self.manager.planner.states[channel.battery_key].previous_error = None
                _LOGGER.info("Phase %s: meters recovered; standby confirmed", phase)

            if phase not in self._initialized:
                await self._force_zero(channel, battery, now=now)
                self.safety_status[phase] = (
                    "startup_zero_command_accepted" if phase in self._initialized
                    else "startup_zero_unconfirmed"
                )
                continue

            max_charge = max(0, ctl._battery_power_limit(battery, True))
            max_discharge = max(0, ctl._battery_power_limit(battery, False))
            max_charge, max_discharge = self._system_power_limits(
                phase, max_charge, max_discharge,
            )
            if ctl.get_charge_blockers(battery):
                max_charge = 0
            if ctl.get_discharge_blockers(battery):
                max_discharge = 0
            max_discharge, capacity_reserve, reserve_feedback_pending, reserve_ac = self._capacity_reserve_limit(
                channel, battery, selected.reading.power_w, max_discharge,
            )
            if (reserve_feedback_pending
                    and self.manager.planner.states[channel.battery_key].last_command_w <= max_charge):
                self.safety_status[phase] = "capacity_reserve_waiting_ac_feedback"
                continue
            holding_reserve = False
            if self._predictive_soc_hold is not None:
                allowed = self._predictive_soc_hold.discharge_limit(
                    phase, battery, max_discharge, now=wall_now,
                    safety=self._hold_safety_override(channel, battery, selected.reading.power_w),
                )
                holding_reserve = (
                    self._predictive_soc_hold.status.get(phase, {}).get("state") == "holding"
                )
                max_discharge = min(max_discharge, allowed)

            # Apply safety reductions before either normal PD deadband/pacing
            # or forced-grid-charge pacing can retain an obsolete setpoint.
            prior = self.manager.planner.states[channel.battery_key]
            old_command = prior.last_command_w
            if capacity_reserve and max_discharge == 0:
                delivered = getattr(ctl, "_coordinator_delivered_power", None)
                measured = delivered(battery) if callable(delivered) else None
                if measured is None:
                    measured = (battery.data or {}).get(DELIVERED_AC_POWER_KEY)
                from ..const import IDLE_RUNAWAY_POWER_W
                try:
                    still_discharging = (
                        measured is not None and isfinite(float(measured))
                        and float(measured) <= -IDLE_RUNAWAY_POWER_W
                    )
                except (TypeError, ValueError, OverflowError):
                    still_discharging = False
                if still_discharging:
                    # A zero ACK is not physical idle. Retry every STOP_RETRY_S
                    # while the battery still discharges, even in deadband and
                    # even when the planner already remembers 0 W (#1030).
                    self._stop_confirmed.discard(phase)
                    self._last_stop_ack.pop(phase, None)
                    prior.pending_error = selected.reading.power_w - channel.target_w
                    ok = await self._force_zero(channel, battery, now=now)
                    self.safety_status[phase] = (
                        "capacity_reserve_stop_command_accepted" if ok
                        else "capacity_reserve_stop_unconfirmed"
                    )
                    continue
            limited = max(-max_discharge, min(max_charge, old_command))
            if (capacity_reserve and reserve_ac is not None and max_discharge > 0
                    and reserve_ac < -max_discharge and limited > -max_discharge):
                # The zero ACK may have missed a still-running discharge. Once
                # fresh AC confirms it, reduce from the measured power to the
                # safe reserve limit, not from a fictional zero PD baseline.
                limited = -max_discharge
            if limited != old_command:
                if limited == 0:
                    ok = await self._force_zero(channel, battery, now=now)
                else:
                    self._invalidate_stop_ack(phase)
                    ok, actual = await self._write_phase_power(
                        phase, battery, limited, force_write=True,
                    )
                    if ok:
                        self.manager.acknowledge(phase, actual, now=now)
                # Reducing discharge increases import. Reserve that attempted
                # increase even on an uncertain ACK; never credit an unmeasured
                # charge reduction as spare headroom for the following phases.
                self.safety_status[phase] = (
                    "capacity_reserve_command_accepted" if ok and capacity_reserve
                    else "predictive_reserve_stop_command_accepted" if ok and holding_reserve
                    else "power_limit_command_accepted" if ok
                    else "power_limit_command_unconfirmed"
                )
                continue

            # A normal PD reversal may be waiting for an accepted stop and a
            # fresh post-settle phase sample. Forced charging must respect that
            # handoff too; manual/EV ownership and safety stops precede it.
            if await self._wait_direction_transition(channel, battery, selected, now=now):
                continue

            # Phase PD is the EXCLUSIVE power writer for these batteries.
            # Both Tempo and weekly full charge require explicit grid energy;
            # merely raising the SOC ceiling does not command any watts.
            # Tempo has priority when the two windows overlap.
            weekly_manager = getattr(ctl, "_weekly_charge_mgr", None)
            weekly_requested = bool(
                weekly_manager is not None
                and getattr(ctl, "weekly_full_charge_enabled", False)
                and ctl._weekly_full_charge_unlocked()
            )
            # Reuse the normal solar-aware energy deficit targets generated by
            # PricingManager. The phase owner, not fleet PD, writes the battery.
            from .predictive_soc_hold import valid_soc
            predictive_target = (
                valid_soc(getattr(ctl, "_phase_predictive_targets", {}).get(battery.name))
                if getattr(ctl, "grid_charging_active", False) else None
            )
            if self._predictive_soc_hold is not None and (
                self._predictive_soc_hold.status.get(phase, {}).get("state")
                != "suspended_for_safety"
            ):
                # A revised sunny forecast can remove the live quota after
                # charging finishes. Restore the already authorized morning
                # reserve if it is later used, within this configured HC slot.
                # Never let this top-up take ownership from real protection.
                reserve_target = self._predictive_soc_hold.recharge_target(
                    phase, battery, now=wall_now,
                )
                if reserve_target is not None:
                    predictive_target = max(
                        predictive_target if predictive_target is not None else reserve_target,
                        reserve_target,
                    )
            from homeassistant.util import dt as dt_util
            from .edf_tempo import is_tempo_offpeak
            predictive_offpeak = is_tempo_offpeak(dt_util.now())
            try:
                current_soc = float(battery.data.get("battery_soc", 0))
                predictive_pending = (
                    predictive_offpeak
                    and getattr(ctl, "predictive_charging_enabled", False)
                    and not getattr(ctl, "predictive_charging_overridden", False)
                    and predictive_target is not None
                    and float(predictive_target) > current_soc + 0.2
                )
            except (TypeError, ValueError):
                predictive_pending = False
            recovery = (self._soc_recovery.decide(
                phase, battery, offpeak=predictive_offpeak,
            ) if self._soc_recovery is not None else None)
            recovery_pending = recovery is not None and recovery.target_soc is not None
            # Full red-day preparation remains 100%; the recovery floor must
            # never replace it with 15%. Each recovery request is phase-local.
            forced_charge_mode = (
                "tempo" if getattr(ctl, "_tempo_charge_active", False)
                else "weekly" if weekly_requested
                else "soc_recovery" if recovery_pending
                else "predictive" if predictive_pending else None
            )
            if forced_charge_mode is not None:
                self._forget_phase_sample(phase)
                self._last_grid_charge_owner[phase] = forced_charge_mode
                from .edf_tempo import phase_tempo_charge_request
                from .grid_charge_limits import phase_grid_import_limit_w

                phase_import_limit = phase_grid_import_limit_w(ctl)
                if phase_import_limit <= 0:
                    await self._force_zero(channel, battery, now=now)
                    self.safety_status[phase] = f"{forced_charge_mode}_grid_contract_invalid"
                    continue

                # A fresh global grid meter is mandatory: if unavailable,
                # actively request safe standby rather than charging blindly.
                global_state = ctl.hass.states.get(ctl.consumption_sensor)
                global_power = ctl._apply_meter_transform(global_state)
                report = getattr(global_state, "last_reported", None)
                fresh = (
                    report is not None
                    and ctl._sensor_is_within_stale_tolerance(report)
                )
                if global_power is None or not isfinite(global_power) or not fresh:
                    await self._force_zero(channel, battery, now=now)
                    self.safety_status[phase] = f"{forced_charge_mode}_global_meter_invalid_or_stale"
                    continue

                prior = self.manager.planner.states[channel.battery_key]
                last_attempt_at = prior.last_command_at
                attempt = self._grid_charge_attempts.get(phase)
                if attempt is not None and not attempt.accepted:
                    last_attempt_at = max(last_attempt_at or 0, attempt.last_attempt_at)
                rate_limited = (
                    last_attempt_at is not None
                    and now - last_attempt_at < max(
                        channel.min_command_interval_s, self.GRID_FEEDBACK_SETTLE_S,
                    )
                )

                # The same contracted import and per-phase power safeguards
                # apply to weekly and Tempo charging. After each accepted
                # increment, reserve it immediately for later phases
                # in this very cycle (global meter reading may not update yet).
                remaining = float(ctl._predictive_charge_ceiling()) - float(global_power)
                remaining -= getattr(self, "_tempo_reserved_increment_w", 0.0)
                # Its own outstanding command is already allocated to this
                # phase. Other phases' unmeasured requests remain unavailable.
                remaining += self._grid_charge_pending_w.get(phase, 0.0)
                delivered = self._grid_charge_feedback_w.get(phase, 0.0)

                # A phase previously discharging at -X W would increase grid
                # import by X W just by stopping discharge. Never send +charge
                # directly from -discharge based on charge-only headroom.
                # Stop first, wait for a fresh meter sample and ramp charging
                # in a later controller cycle.
                old_signed_w = delivered
                if old_signed_w < 0:
                    phase_headroom = phase_import_limit - float(selected.reading.power_w)
                    release_w = abs(old_signed_w)
                    if min(phase_headroom, remaining) < release_w:
                        self.safety_status[phase] = (
                            f"{forced_charge_mode}_waiting_discharge_release_headroom"
                        )
                        continue
                    if rate_limited:
                        self.safety_status[phase] = f"{forced_charge_mode}_rate_limited"
                        continue
                    stopped, _actual = await self._write_phase_power(
                        phase, battery, 0,
                    )
                    # The wrapper reserves this stop's potential import
                    # increase even if the acknowledgement was lost.
                    if stopped:
                        self.manager.acknowledge(phase, 0, now=now)
                        self.safety_status[phase] = (
                            f"{forced_charge_mode}_discharge_stopped_before_charge"
                        )
                    else:
                        self.safety_status[phase] = (
                            f"{forced_charge_mode}_discharge_stop_unconfirmed"
                        )
                    continue

                if forced_charge_mode == "weekly":
                    # Weekly ownership lasts through the configured finish.
                    # Its manager retains each battery's completed SOC and
                    # recharge hysteresis, so holding full means standby here,
                    # not returning the battery to ordinary PD discharge.
                    if not weekly_manager.charge_requested(battery):
                        max_charge = 0
                elif weekly_manager is not None and weekly_manager.is_battery_full(battery):
                    # This includes coupled packs and BMS taper/retry; raw
                    # aggregate SOC=100 can precede the last pack filling.
                    max_charge = 0
                request = phase_tempo_charge_request(
                    grid_power_w=float(selected.reading.power_w),
                    previous_command_w=delivered,
                    battery_max_charge_w=max_charge,
                    phase_import_limit_w=phase_import_limit,
                    grid_remaining_headroom_w=remaining,
                    max_step_w=channel.max_step_w,
                )
                last = prior.last_command_w
                last_attempt = attempt.requested_w if attempt is not None else last
                if request == last == last_attempt == 0 and delivered == 0:
                    self.safety_status[phase] = f"{forced_charge_mode}_no_change"
                    continue
                # Protective reductions bypass pacing. Unchanged positive
                # requests must still reach the guarded writer, which checks
                # native setpoints/delivery and skips HTTP only when healthy.
                if request >= max(last, last_attempt) and rate_limited:
                    self.safety_status[phase] = f"{forced_charge_mode}_rate_limited"
                    continue
                if request != 0:
                    self._invalidate_stop_ack(phase)
                    ok, actual = await self._write_phase_power(
                        phase, battery, request,
                    )
                    # An uncertain ACK is not evidence that the inverter
                    # ignored the request. Keep its potential import reserved.
                else:
                    # A lost ACK may have left a positive command in flight
                    # while both the planner and native telemetry still say 0.
                    ok = await self._force_zero(channel, battery, now=now)
                    actual = 0
                if ok:
                    self.manager.acknowledge(phase, actual, now=now)
                    self.safety_status[phase] = f"{forced_charge_mode}_charge_command_accepted"
                else:
                    self.safety_status[phase] = f"{forced_charge_mode}_charge_command_unconfirmed"
                continue

            # End-of-window/target/disable handover precedes PD deadband and
            # pacing. Always request zero, including a nonzero write whose ACK
            # failed while the planner still remembers zero. Retry failures.
            # This ownership handover also stops the overnight Tempo charge at
            # 06:00. Once released, a positive command can be normal solar
            # absorption and must not be stopped merely because it is red HP.
            previous_owner = self._last_grid_charge_owner.get(phase)
            if previous_owner in ("predictive", "soc_recovery", "tempo", "weekly"):
                stopped = await self._force_zero(channel, battery, now=now)
                if not stopped:
                    self.safety_status[phase] = f"{previous_owner}_release_stop_unconfirmed"
                    continue
                self._last_grid_charge_owner.pop(phase, None)
                self.safety_status[phase] = f"{previous_owner}_released"
                continue

            if (capacity_reserve and max_discharge == 0 and prior.last_command_w == 0
                    and selected.reading.power_w >= channel.target_w):
                # The discharge is clamped at rest. Absorb the measured error
                # before computing D so an old falling import cannot invent a
                # grid charge while the reserve is being held.
                prior.previous_error = selected.reading.power_w - channel.target_w
                prior.pending_error = None
            # #1083. Re-publishing unchanged watts is not another increment.
            # A change, even during pacing or deadband, releases the old hold.
            sample = (selected.entity_id, selected.reading.power_w)
            if self._pd_readings.get(phase) != sample:
                self._pd_readings.pop(phase, None)
            proposed = self.manager.plan(
                phase, selected.reading,
                max_charge_w=max_charge,
                max_discharge_w=max_discharge,
                now=now,
            )
            if phase in self._pd_readings and not self._confirmed_increase(
                channel, battery, selected, prior.last_command_w, proposed, wall_now,
            ):
                proposed = None
            proposed = self._limit_start(
                channel, battery, sample[1] - channel.target_w,
                prior.last_command_w, proposed, now, wall_now,
            )
            proposed, idle_status = self._check_idle_setpoint(
                channel, battery, selected, prior, proposed, wall_now,
            )
            if idle_status and proposed is None:
                self.safety_status[phase] = idle_status
                continue
            if proposed is None:
                if capacity_reserve and max_discharge == 0 and prior.last_command_w == 0:
                    # plan() has no changed command to ACK at the clamp. Track
                    # the local error anyway, without faking a command timestamp
                    # or freezing the derivative until the next solar surplus.
                    prior.previous_error = selected.reading.power_w - channel.target_w
                    prior.pending_error = None
                self.safety_status[phase] = (
                    "capacity_reserve_held" if capacity_reserve and max_discharge == 0
                    else "predictive_reserve_held_until_06" if holding_reserve
                    else "normal_no_change"
                )
                continue
            attempt = self._grid_charge_attempts.get(phase)
            possible_commands = [prior.last_command_w]
            if attempt is not None and not attempt.accepted:
                # A lost ACK does not prove the nonzero request was ignored.
                possible_commands.append(attempt.requested_w)
            if any(command != 0 and command * proposed <= 0
                   for command in possible_commands):
                self._forget_phase_sample(phase)
                self._direction_transitions[phase] = _DirectionTransition()
                self._invalidate_stop_ack(phase)
                await self._wait_direction_transition(channel, battery, selected, now=now)
                continue
            if proposed != 0:
                self._invalidate_stop_ack(phase)
            ok, actual = await self._write_phase_power(
                phase, battery, proposed,
            )
            perf = self._performance(phase)
            if perf is not None:
                perf.command(accepted=ok)
            if ok:
                if not prior.last_command_w and actual:
                    self._starting[phase] = now
                if actual:
                    self._pd_readings[phase] = sample
                self.manager.acknowledge(phase, actual, now=now)
                self.safety_status[phase] = (
                    "idle_retry_command_accepted" if idle_status else "normal_command_accepted"
                )
            else:
                self.safety_status[phase] = "normal_command_unconfirmed"
                _LOGGER.warning("Phase %s command was not acknowledged", phase)
