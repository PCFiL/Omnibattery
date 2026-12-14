"""#1030 reserve stops, with independent phase ownership and solar charging."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from homeassistant.util import dt as dt_util

from custom_components.omnibattery import ChargeDischargeController
from custom_components.omnibattery.const import (
    PHASE_BATTERY_POWER_FACTOR,
    PHASE_NOMINAL_VOLTAGE_V,
)
from custom_components.omnibattery.control.phase_runtime import PhaseRuntime
from custom_components.omnibattery.control import predictive_soc_hold
from custom_components.omnibattery.drivers import DELIVERED_AC_POWER_KEY
from tests.conftest import FakeCoordinator
from tests.test_control_sample_scheduling import (
    _async_false,
    _async_noop,
    _main_controller,
    _state,
)
from tests.test_peak_shaving import _controller
from tests.test_phase_direction_transitions import Controller, PHASES
from tests.test_phase_runtime import MemoryStore


@pytest.fixture(autouse=True)
def ha_clock(monkeypatch):
    monkeypatch.setattr(dt_util, "utcnow", lambda: datetime.now(timezone.utc))
    monkeypatch.setattr(dt_util, "now", lambda: datetime.now(ZoneInfo("Europe/Paris")))


class ReserveController(Controller):
    """Use the production phase dispatcher with explicit AC and meter feedback."""

    _coordinator_delivered_power = staticmethod(
        ChargeDischargeController._coordinator_delivered_power
    )

    def __init__(self, *, kd=0):
        super().__init__()
        self.capacity_protection_enabled = True
        self.capacity_protection_soc_threshold = 25
        self.capacity_protection_limit = 30000
        self.max_contracted_power = 30000
        self.slot_owned = set()
        self.delayed_ac = set()
        for channel in self.config_entry.data["phase_pd_channels"]:
            channel["kd"] = kd

    def publish(self, **grid):
        super().publish(**grid)
        self.values[self.consumption_sensor].state = str(sum(self.grid.values()))

    def _is_manual_slot_owned(self, battery):
        return battery.name in self.slot_owned

    def _predictive_charge_ceiling(self):
        return min(self.max_contracted_power, self.capacity_protection_limit)

    async def _set_battery_power(self, battery, charge, discharge, *, owner, force_write=False):
        old_ac = battery.data.get(DELIVERED_AC_POWER_KEY)
        ok = await super()._set_battery_power(
            battery, charge, discharge, owner=owner, force_write=force_write,
        )
        if battery.name in self.delayed_ac:
            battery.data[DELIVERED_AC_POWER_KEY] = old_ac
        return ok


async def _start(freezer, *, kd=0):
    freezer.move_to("2026-12-14 12:00:00+00:00")
    ctl = ReserveController(kd=kd)
    runtime = PhaseRuntime(ctl)
    await runtime.run()
    freezer.tick(6)
    ctl.publish()
    ctl.writes.clear()
    return ctl, runtime


def _battery(ctl, phase):
    return next(b for b in ctl.coordinators if b.name == f"BAT_{phase}")


@pytest.mark.parametrize("phase", PHASES)
async def test_low_soc_reserve_holds_only_its_own_phase(freezer, phase):
    ctl, runtime = await _start(freezer)
    _battery(ctl, phase).data["battery_soc"] = 24
    ctl.publish(**dict.fromkeys(PHASES, 600))

    await runtime.run()

    assert runtime.manager.planner.states[f"BAT_{phase}"].last_command_w == 0
    assert runtime.safety_status[phase] == "capacity_reserve_held"
    assert {p for p, watts, _force in ctl.writes if watts < 0} == set(PHASES) - {phase}


@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("enabled,soc", [(False, 24), (True, 25), (True, 26)])
async def test_disabled_or_reached_reserve_keeps_normal_local_pd(freezer, phase, enabled, soc):
    ctl, runtime = await _start(freezer)
    ctl.capacity_protection_enabled = enabled
    _battery(ctl, phase).data["battery_soc"] = soc
    ctl.publish(**{phase: 600})

    await runtime.run()

    assert ctl.writes == [(phase, -600, False)]


@pytest.mark.parametrize("phase", PHASES)
async def test_low_soc_reserve_keeps_solar_charge_live(freezer, phase):
    ctl, runtime = await _start(freezer)
    _battery(ctl, phase).data["battery_soc"] = 24
    ctl.publish(**{phase: -500})

    await runtime.run()

    assert ctl.writes == [(phase, 500, False)]


@pytest.mark.parametrize("phase", PHASES)
async def test_surplus_then_stale_charge_reading_cannot_start_discharge(freezer, phase):
    ctl, runtime = await _start(freezer)
    battery = _battery(ctl, phase)
    battery.data["battery_soc"] = 24
    ctl.publish(**{phase: -240})
    await runtime.run()
    assert ctl.writes[-1][:2] == (phase, 240)

    # A stop is accepted while the next AC poll still shows the old charge.
    ctl.delayed_ac.add(battery.name)
    freezer.tick(1)
    ctl.publish(**{phase: 500})
    await runtime.run()
    assert ctl.writes[-1] == (phase, 0, True)
    freezer.tick(6)
    ctl.publish(**{phase: 100})
    await runtime.run()
    assert all(watts >= 0 for p, watts, _force in ctl.writes if p == phase)

    battery.data[DELIVERED_AC_POWER_KEY] = 0
    ctl.delayed_ac.clear()
    freezer.tick(1)
    ctl.publish(**{phase: 100})
    await runtime.run()
    assert runtime.manager.planner.states[battery.name].last_command_w == 0
    freezer.tick(1)
    ctl.publish(**{phase: -400})
    await runtime.run()
    assert ctl.writes[-1][:2] == (phase, 400)


@pytest.mark.parametrize("phase", PHASES)
async def test_measured_discharge_repeats_stop_with_zero_history_and_deadband(freezer, phase):
    ctl, runtime = await _start(freezer)
    battery = _battery(ctl, phase)
    battery.data.update(battery_soc=24, **{DELIVERED_AC_POWER_KEY: -265})
    ctl.delayed_ac.add(battery.name)
    ctl.publish(**{phase: 0})

    await runtime.run()
    assert ctl.writes == [(phase, 0, True)]
    assert runtime.manager.planner.states[battery.name].last_command_w == 0
    freezer.tick(4)
    ctl.publish()
    await runtime.run()
    assert len(ctl.writes) == 1
    freezer.tick(1)
    ctl.publish()
    await runtime.run()
    assert ctl.writes == [(phase, 0, True), (phase, 0, True)]

    battery.data[DELIVERED_AC_POWER_KEY] = 0
    freezer.tick(5)
    ctl.publish()
    await runtime.run()
    assert len(ctl.writes) == 2  # Telemetry, not a remembered ACK, ends the retry.


@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("sample_age", [7, 30])
async def test_old_ac_sample_cannot_authorize_new_discharge_from_the_reserve(
    freezer, phase, sample_age,
):
    ctl, runtime = await _start(freezer)
    battery = _battery(ctl, phase)
    battery.data.update(battery_soc=24, **{DELIVERED_AC_POWER_KEY: -4000})
    battery._key_update_times = {
        # 7 s is recent, but precedes the accepted startup stop at t-6 s.
        DELIVERED_AC_POWER_KEY: dt_util.utcnow() - timedelta(seconds=sample_age),
    }
    ctl.publish(**{phase: 9000})

    await runtime.run()

    assert all(watts >= 0 for p, watts, _force in ctl.writes if p == phase)
    assert runtime.manager.planner.states[battery.name].last_command_w == 0


@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("fresh_ac", [0, -2000])
async def test_uncertain_stop_waits_for_ac_then_resumes_without_overloading_the_phase(
    freezer, phase, fresh_ac,
):
    ctl, runtime = await _start(freezer)
    battery = _battery(ctl, phase)
    battery.data.update(battery_soc=24, **{DELIVERED_AC_POWER_KEY: -2000})
    battery._key_update_times = {
        # A recent reading still predates the accepted zero command.
        DELIVERED_AC_POWER_KEY: dt_util.utcnow() - timedelta(seconds=7),
    }
    ctl.publish(**{phase: 9000})

    await runtime.run()

    assert runtime.safety_status[phase] == "capacity_reserve_waiting_ac_feedback"
    assert ctl.writes == []  # No speculative discharge, no potentially unsafe stop.
    freezer.tick(1)
    battery.data[DELIVERED_AC_POWER_KEY] = fresh_ac
    battery._key_update_times[DELIVERED_AC_POWER_KEY] = dt_util.utcnow()
    ctl.publish(**{phase: 9000})
    await runtime.run()
    if fresh_ac == 0:
        assert runtime.safety_status[phase] == "capacity_reserve_held"
        assert ctl.writes == []
    else:
        command = runtime.manager.planner.states[battery.name].last_command_w
        assert command == -1050
        assert 9000 + (command - fresh_ac) <= 10000


@pytest.mark.parametrize("priority", ["discharge_block", "meter_lost"])
async def test_uncertain_reserve_wait_cannot_override_absolute_safety(priority, freezer):
    ctl, runtime = await _start(freezer)
    battery = _battery(ctl, "L1")
    battery.data.update(battery_soc=24, **{DELIVERED_AC_POWER_KEY: -2000})
    battery._key_update_times = {
        DELIVERED_AC_POWER_KEY: dt_util.utcnow() - timedelta(seconds=7),
    }
    ctl.publish(L1=9000)
    if priority == "discharge_block":
        ctl.block_discharge.add(battery.name)
    else:
        ctl.values["sensor.grid_l1"].state = "unavailable"

    await runtime.run()

    assert ctl.writes[-1] == ("L1", 0, True)
    assert runtime.safety_status["L1"] != "capacity_reserve_waiting_ac_feedback"


@pytest.mark.parametrize("phase", PHASES)
async def test_local_contract_excess_opens_only_the_affected_phase(freezer, phase):
    ctl, runtime = await _start(freezer)
    for battery in ctl.coordinators:
        battery.data["battery_soc"] = 24
    ctl.publish(**{phase: 10600})

    await runtime.run()

    assert ctl.writes == [(phase, -650, False)]
    assert all(runtime.manager.planner.states[f"BAT_{other}"].last_command_w == 0
               for other in PHASES if other != phase)


@pytest.mark.parametrize("phase", PHASES)
async def test_reserve_cannot_stop_discharge_needed_by_its_phase_contract(freezer, phase):
    ctl, runtime = await _start(freezer)
    ctl.publish(**{phase: 500})
    await runtime.run()
    assert runtime.manager.planner.states[f"BAT_{phase}"].last_command_w == -500
    freezer.tick(6)
    _battery(ctl, phase).data["battery_soc"] = 24
    ctl.publish(**{phase: 9950})
    ctl.writes.clear()

    await runtime.run()

    assert runtime.manager.planner.states[f"BAT_{phase}"].last_command_w <= -500
    assert not any(watts == 0 for p, watts, _force in ctl.writes if p == phase)


async def test_existing_global_headroom_is_not_spent_twice_by_phase_stops(freezer):
    ctl, runtime = await _start(freezer)
    ctl.capacity_protection_limit = 3000
    ctl.publish(L1=500, L2=500)
    await runtime.run()
    freezer.tick(6)
    _battery(ctl, "L1").data["battery_soc"] = 24
    _battery(ctl, "L2").data["battery_soc"] = 24
    ctl.publish(L1=1100, L2=1200)
    ctl.writes.clear()

    await runtime.run()

    after = {p: runtime.manager.planner.states[f"BAT_{p}"].last_command_w
             for p in ("L1", "L2")}
    import_rise = sum(after[p] - (-500) for p in after)
    assert after["L1"] == 0
    assert after["L2"] < 0
    assert 2300 + import_rise <= 3000


async def test_global_flags_do_not_open_other_phase_reserves(freezer):
    ctl, runtime = await _start(freezer)
    ctl.capacity_protection_limit = 3000
    ctl._capacity_protection_active = True
    ctl._capacity_protection_overrides_curtailment = lambda: True
    ctl._predictive_demand_state = "peak_shaving"
    for battery in ctl.coordinators:
        battery.data["battery_soc"] = 24
    ctl.publish(L1=10600, L2=300, L3=300)

    await runtime.run()

    assert {p for p, watts, _force in ctl.writes if watts < 0} == {"L1"}


async def test_current_envelope_preserves_needed_discharge_before_reserve_stop(freezer):
    ctl, runtime = await _start(freezer)
    ctl.publish(L1=500)
    await runtime.run()
    freezer.tick(6)
    _battery(ctl, "L1").data["battery_soc"] = 24
    ctl.publish(L1=500)
    ctl._phase_power_limiter = SimpleNamespace(
        enabled=True, _battery_phase=lambda battery: battery.name.removeprefix("BAT_"),
        phase_snapshot=lambda phase: (
            {"reading_a": 31.0, "limit_a": 32.0}
            if phase == "L1" else {"reason": "not_configured"}
        ),
    )
    ctl.writes.clear()

    await runtime.run()

    required = 500 - PHASE_NOMINAL_VOLTAGE_V * PHASE_BATTERY_POWER_FACTOR + 50
    assert runtime.manager.planner.states["BAT_L1"].last_command_w <= -required
    assert not any(p == "L1" and watts == 0 for p, watts, _force in ctl.writes)


@pytest.mark.parametrize("mode", ["manual", "ev_pause", "battery_manual", "backup", "slot", "unavailable", "rs485"])
async def test_reserve_never_takes_power_ownership_from_manual_pause_or_backup(freezer, mode):
    ctl, runtime = await _start(freezer)
    battery = _battery(ctl, "L1")
    battery.data.update(battery_soc=24, **{DELIVERED_AC_POWER_KEY: -265})
    if mode == "manual":
        ctl.manual_mode_enabled = True
    elif mode == "ev_pause":
        ctl.ev_charging_pause_enabled = True
    elif mode == "battery_manual":
        ctl.manual_batteries.add(battery.name)
    elif mode == "backup":
        ctl.backup_batteries.add(battery.name)
    elif mode == "slot":
        ctl.slot_owned.add(battery.name)
    elif mode == "unavailable":
        battery.is_available = False
    else:
        battery.rs485_user_disabled = True
    ctl.publish(L1=11000)

    await runtime.run()

    assert not any(p == "L1" for p, _watts, _force in ctl.writes)


async def test_absolute_discharge_blocker_outranks_local_contract_exception(freezer):
    ctl, runtime = await _start(freezer)
    battery = _battery(ctl, "L1")
    battery.data["battery_soc"] = 24
    ctl.block_discharge.add(battery.name)
    ctl.publish(L1=11000)

    await runtime.run()

    assert runtime.manager.planner.states[battery.name].last_command_w == 0
    assert not any(watts < 0 for _p, watts, _force in ctl.writes)


async def test_reserve_tracks_derivative_without_inventing_a_command_ack(freezer):
    ctl, runtime = await _start(freezer, kd=100)
    battery = _battery(ctl, "L1")
    battery.data["battery_soc"] = 24
    prior = runtime.manager.planner.states[battery.name]
    old_command_time = prior.last_command_at
    prior.previous_error = 1000
    ctl.publish(L1=100)
    await runtime.run()
    assert prior.previous_error == 100
    assert prior.last_command_at == old_command_time
    assert ctl.writes == []

    # On release the old 1000 -> 100 W drop must not turn a remaining import
    # into a charge through the derivative term.
    freezer.tick(1)
    battery.data["battery_soc"] = 26
    ctl.publish(L1=100)
    await runtime.run()
    assert ctl.writes[-1][1] <= 0


async def test_clamped_derivative_keeps_subsequent_solar_charge_live(freezer):
    ctl, runtime = await _start(freezer, kd=100)
    battery = _battery(ctl, "L1")
    battery.data["battery_soc"] = 24
    prior = runtime.manager.planner.states[battery.name]
    prior.previous_error = 1000
    ctl.publish(L1=100)
    await runtime.run()
    assert ctl.writes == []
    freezer.tick(1)
    ctl.publish(L1=-400)

    await runtime.run()

    assert ctl.writes[-1][0] == "L1"
    assert ctl.writes[-1][1] > 0


@pytest.mark.parametrize("capacity_action", ["conserving", "charging"])
async def test_global_conservation_does_not_spend_another_phases_predictive_reserve(
    freezer, monkeypatch, capacity_action,
):
    monkeypatch.setattr(predictive_soc_hold, "Store", MemoryStore)
    ctl, runtime = await _start(freezer)
    freezer.move_to("2026-12-14 22:30:00+00:00")
    _battery(ctl, "L1").data["battery_soc"] = 40
    for phase in ("L2", "L3"):
        _battery(ctl, phase).data["battery_soc"] = 5
    # Fleet average is below 25%, but L1 has its own approved 90% morning floor.
    ctl._capacity_protection_active = True
    ctl._capacity_protection_status = {"action": capacity_action}
    ctl._capacity_protection_overrides_curtailment = lambda: True
    ctl.predictive_charging_enabled = True
    ctl.predictive_charging_overridden = False
    ctl.predictive_charging_mode = "time_slot"
    ctl.grid_charging_active = True
    ctl._phase_predictive_targets = {"BAT_L1": 90}
    ctl._is_in_predictive_charging_slot = lambda: False  # Isolate retention, no top-up slot.
    hold = runtime._predictive_soc_hold = predictive_soc_hold.PredictiveSocHold(
        ctl, runtime.channels,
    )
    await hold.async_refresh(dt_util.now())
    ctl.grid_charging_active = False
    ctl.publish(L1=1000, L2=100, L3=100)

    await runtime.run()

    assert hold.status["L1"]["state"] == "holding"
    assert runtime.manager.planner.states["BAT_L1"].last_command_w == 0
    assert not any(watts < 0 for _p, watts, _force in ctl.writes)

    # A real local contract excess still overrides this economic reservation.
    freezer.tick(6)
    ctl.publish(L1=10600)
    await runtime.run()
    assert hold.status["L1"]["state"] == "suspended_for_safety"
    assert runtime.manager.planner.states["BAT_L1"].last_command_w < 0
    assert all(runtime.manager.planner.states[f"BAT_{p}"].last_command_w == 0
               for p in ("L2", "L3"))


@pytest.mark.parametrize("grid,soc,blocked", [(321.4, 24, True), (-89.9, 24, True),
                                            (3500.0, 24, False), (321.4, 25, False)])
def test_legacy_reserve_clamps_discharge_but_not_solar(grid, soc, blocked):
    ctl = _controller(previous_power=0)
    ctl.coordinators[0].data["battery_soc"] = soc

    ctl._apply_capacity_protection(grid, active_target=0)

    assert ctl._reserve_blocks_discharge is blocked


def test_legacy_reserve_clamp_clears_when_disabled():
    ctl = _controller(previous_power=0)
    ctl._reserve_blocks_discharge = True
    ctl.capacity_protection_enabled = False
    ctl._apply_capacity_protection(100, active_target=0)
    assert ctl._reserve_blocks_discharge is False


def _legacy_still_discharging(**battery_options):
    ctl = _controller(previous_power=0)
    ctl.coordinators = [FakeCoordinator(
        max_soc=100, data={"battery_soc": 24, "ac_power": 265}, **battery_options,
    )]
    return ctl


def test_legacy_retries_stop_based_on_delivery_not_only_last_command():
    ctl = _legacy_still_discharging()
    ctl._apply_capacity_protection(247.6, active_target=0)
    assert ctl._capacity_protection_force_idle is True


@pytest.mark.parametrize("options", [{"is_available": False}, {"rs485_user_disabled": True},
                                      {"battery_manual_mode_enabled": True}])
def test_legacy_retry_excludes_unavailable_and_manual_batteries(options):
    ctl = _legacy_still_discharging(**options)
    assert ctl._capacity_protection_still_discharging() is False


def test_phase_delivery_does_not_trigger_a_legacy_fleet_stop():
    ctl = _legacy_still_discharging()
    ctl._phase_runtime = SimpleNamespace(active_batteries={ctl.coordinators[0].name})
    ctl._apply_capacity_protection(247.6, active_target=0)
    assert ctl._capacity_protection_force_idle is False


@pytest.mark.parametrize("owner", ["manual_slot", "backup"])
def test_legacy_repeat_stop_respects_slot_and_backup_owner(owner):
    ctl = _legacy_still_discharging()
    battery = ctl.coordinators[0]
    if owner == "manual_slot":
        ctl._manual_slot_owned = {battery}
    else:
        ctl._backup_cooldown_until = {}
        battery.data.update(backup_function=0, ac_offgrid_power=200)
        battery.backup_offgrid_threshold = 50

    assert ctl._capacity_protection_still_discharging() is False


def _legacy_cycle_controller(*, first_execution=False):
    at = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
    ctl = _main_controller({"state": _state(100, at)}, [])
    # Fork-only ownership gates precede the legacy PD path under test.
    ctl.ev_charging_pause_enabled = False
    ctl._refresh_tempo_control_state = lambda: None
    ctl._reconcile_tempo_hardware_cutoffs = _async_noop
    ctl._sync_full_charge_handoff = lambda: None
    ctl._apply_dead_meter_fallback = _async_false
    ctl._handle_tempo_grid_charge = _async_false
    ctl._handle_weekly_grid_charge = _async_false
    ctl._delivered_power_reliable = lambda: False
    ctl.previous_power = 0
    ctl.last_output_sign = 0
    ctl.first_execution = first_execution
    ctl._reserve_blocks_discharge = True
    writes = []

    async def write(_battery, charge, discharge, **_kwargs):
        writes.append((charge, discharge))

    ctl._set_battery_power = write
    return ctl, writes, at


@pytest.mark.parametrize("first_execution", [False, True])
def test_legacy_cycle_clamps_discharge_from_idle_including_first_cycle(first_execution):
    ctl, writes, at = _legacy_cycle_controller(first_execution=first_execution)

    asyncio.run(ctl._run_control_cycle(now=at + timedelta(seconds=1)))

    assert writes == [(0, 0)]
    assert ctl.previous_power == 0
    if not first_execution:
        assert ctl.previous_error == 100


def test_legacy_cycle_reserve_does_not_suppress_solar_charge():
    ctl, writes, at = _legacy_cycle_controller()
    ctl._compute_pd_new_power = lambda *_args: 500
    ctl.hass.states = SimpleNamespace(get=lambda _id: _state(-500, at))

    asyncio.run(ctl._run_control_cycle(now=at + timedelta(seconds=1)))

    assert writes == [(500, 0)]


def test_legacy_unchanged_meter_rechecks_a_discharge_with_zero_command_history():
    ctl, writes, at = _legacy_cycle_controller()
    ctl.coordinators[0].data["ac_power"] = 265
    ctl._is_capacity_protection_soc_limited = lambda: True
    ctl._last_control_sample_value = 100
    ctl._last_sensor_report_time = at
    ctl._last_sensor_cadence_time = at

    def conserving(sensor, target):
        ctl._capacity_protection_force_idle = True
        return target, sensor

    ctl._apply_capacity_protection = conserving
    asyncio.run(ctl._run_control_cycle(now=at + timedelta(seconds=1)))

    assert writes == [(0, 0)]
