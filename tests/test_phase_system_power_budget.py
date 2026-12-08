"""Optional fleet caps bound independent phase commands in each direction."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.util import dt as dt_util

from custom_components.omnibattery.control.phase_runtime import PhaseRuntime
from custom_components.omnibattery import ChargeDischargeController
from custom_components.omnibattery.const import PHASE_L1, PHASE_L2, PHASE_L3
from custom_components.omnibattery.drivers import DELIVERED_AC_POWER_KEY, SetpointResult
from tests.conftest import FakeCoordinator
from tests.test_phase_direction_transitions import Controller, PHASES
from tests.test_phase_power_limit import _limiter, _state
from tests.test_set_battery_power_skip import _controller as writer_controller, _ok


class CappedController(Controller):
    _phase_command_receipts_supported = True

    def __init__(self, *, charge=1000, discharge=1000):
        super().__init__()
        self.charge_cap = charge
        self.discharge_cap = discharge
        self.stale_ac = False
        for battery in self.coordinators:
            battery.max_charge_power = battery.max_discharge_power = 3000
            battery.commanded_charge_power = battery.commanded_discharge_power = 0
            battery._key_update_times = {DELIVERED_AC_POWER_KEY: datetime.now(timezone.utc)}

    def _configured_system_limit(self, charging):
        return self.charge_cap if charging else self.discharge_cap

    def publish(self, **grid):
        super().publish(**grid)
        if not getattr(self, "stale_ac", False):
            for battery in self.coordinators:
                battery._key_update_times = {DELIVERED_AC_POWER_KEY: datetime.now(timezone.utc)}

    async def _set_battery_power(self, battery, charge, discharge, **kwargs):
        # Production writes store intent before learning whether the ACK came
        # back. The fake only changes delivery when the ACK succeeds.
        battery.commanded_charge_power = charge
        battery.commanded_discharge_power = discharge
        accepted = await super()._set_battery_power(battery, charge, discharge, **kwargs)
        if accepted:
            self._phase_runtime.record_accepted_command(kwargs["owner"], battery, charge - discharge)
        return accepted


@pytest.fixture(autouse=True)
def ha_clock(monkeypatch):
    monkeypatch.setattr(dt_util, "utcnow", lambda: datetime.now(timezone.utc))
    monkeypatch.setattr(dt_util, "now", lambda: datetime.now(timezone.utc))


async def start(freezer, **caps):
    freezer.move_to("2026-12-08 12:00:00+00:00")
    ctl = CappedController(**caps)
    runtime = PhaseRuntime(ctl)
    ctl._phase_runtime = runtime
    await runtime.run()
    freezer.tick(7)
    ctl.publish()
    return ctl, runtime


def intents(ctl):
    batteries = {battery.name: battery for battery in ctl.coordinators}
    return {phase: batteries[f"BAT_{phase}"].commanded_charge_power
            - batteries[f"BAT_{phase}"].commanded_discharge_power for phase in PHASES}


@pytest.mark.parametrize("direction", (1, -1))
async def test_same_cycle_phase_requests_share_same_direction_cap(freezer, direction):
    ctl, runtime = await start(freezer)
    ctl.publish(**dict.fromkeys(PHASES, -800 * direction))

    await runtime.run()

    assert intents(ctl) == {"L1": 800 * direction, "L2": 200 * direction, "L3": 0}
    assert sum(abs(value) for value in intents(ctl).values()) == 1000


async def test_opposite_phases_do_not_cancel_either_direction_budget(freezer):
    ctl, runtime = await start(freezer, charge=600, discharge=400)
    ctl.publish(L1=-800, L2=800, L3=800)

    await runtime.run()

    assert intents(ctl) == {"L1": 600, "L2": -400, "L3": 0}


@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("direction", (1, -1))
async def test_one_loaded_phase_keeps_its_own_meter_and_full_available_cap(freezer, phase, direction):
    ctl, runtime = await start(freezer, charge=1500, discharge=1500)
    ctl.publish(**{phase: -800 * direction})
    await runtime.run()
    freezer.tick(7)
    ctl.publish()

    await runtime.run()

    assert intents(ctl)[phase] == 1500 * direction
    assert all(value == 0 for other, value in intents(ctl).items() if other != phase)


@pytest.mark.parametrize("direction", (1, -1))
async def test_lost_ack_keeps_attempt_reserved_from_other_phases(freezer, direction):
    ctl, runtime = await start(freezer)
    ctl.ack["L1"] = False
    ctl.publish(L1=-800 * direction, L2=-800 * direction, L3=-800 * direction)

    await runtime.run()

    assert runtime.manager.planner.states["BAT_L1"].last_command_w == 0
    assert intents(ctl)["L1"] == 800 * direction
    assert intents(ctl)["L2"] == 200 * direction
    assert intents(ctl)["L3"] == 0
    freezer.tick(20)
    ctl.publish(L1=0)
    await runtime.run()
    # Even delivery reading zero cannot by itself cancel the unconfirmed order.
    assert abs(intents(ctl)["L2"]) + abs(intents(ctl)["L3"]) <= 200


@pytest.mark.parametrize("direction", (1, -1))
async def test_accepted_reduction_waits_for_fresh_settled_feedback(freezer, direction):
    ctl, runtime = await start(freezer)
    ctl.publish(L1=-800 * direction, L2=-200 * direction)
    await runtime.run()
    getattr(ctl, "block_charge" if direction > 0 else "block_discharge").add("BAT_L1")
    freezer.tick(1)
    ctl.publish(L1=0, L2=0, L3=-800 * direction)

    await runtime.run()

    assert intents(ctl)["L1"] == 0
    assert intents(ctl)["L3"] == 0
    ctl.stale_ac = True
    freezer.tick(7)
    ctl.publish()
    await runtime.run()
    assert intents(ctl)["L3"] == 0
    ctl.stale_ac = False
    ctl.publish()
    await runtime.run()
    assert intents(ctl)["L3"] == 800 * direction


@pytest.mark.parametrize("direction", (1, -1))
async def test_lowering_cap_reduces_retained_commands_inside_pd_deadband(freezer, direction):
    ctl, runtime = await start(freezer)
    ctl.publish(L1=-800 * direction, L2=-200 * direction)
    await runtime.run()
    if direction > 0:
        ctl.charge_cap = 300
    else:
        ctl.discharge_cap = 300
    freezer.tick(1)
    ctl.publish(L1=0, L2=0)

    await runtime.run()

    assert sum(abs(value) for value in intents(ctl).values()) <= 300
    assert runtime.safety_status["L1"] == "power_limit_command_accepted"


async def test_disabled_caps_leave_all_independent_phase_requests_available(freezer):
    ctl, runtime = await start(freezer, charge=0, discharge=0)
    ctl.publish(L1=800, L2=800, L3=800)

    await runtime.run()

    assert intents(ctl) == dict.fromkeys(PHASES, -800)


async def test_other_owners_consume_capacity_without_receiving_phase_commands(freezer):
    ctl, runtime = await start(freezer, discharge=1200)
    battery = ctl.coordinators[1]
    battery.data[DELIVERED_AC_POWER_KEY] = -800
    battery.commanded_discharge_power = 800
    ctl.manual_batteries.add("BAT_L2")
    ctl.publish(L1=800, L2=800, L3=800)
    ctl.writes.clear()

    await runtime.run()

    assert all(phase != "L2" for phase, _, _ in ctl.writes)
    assert intents(ctl)["L1"] == -400
    assert intents(ctl)["L3"] == 0


async def test_missing_peer_ac_sample_does_not_make_spare_capacity(freezer):
    ctl, runtime = await start(freezer)
    runtime._system_power_reserved.pop("L2", None)
    ctl.coordinators[1].data.pop(DELIVERED_AC_POWER_KEY)
    ctl.publish(L1=800, L2=0, L3=800)

    await runtime.run()

    assert intents(ctl)["L1"] == 0
    assert intents(ctl)["L3"] == 0


@pytest.mark.parametrize("mode", ("tempo", "weekly"))
async def test_forced_charge_modes_also_obey_optional_system_charge_cap(freezer, mode):
    ctl, runtime = await start(freezer, charge=1000)
    ctl._tempo_charge_active = mode == "tempo"
    ctl.weekly_full_charge_enabled = mode == "weekly"
    ctl._weekly_full_charge_unlocked = lambda: True
    ctl._weekly_charge_mgr = SimpleNamespace(
        is_battery_full=lambda _battery: False,
        charge_requested=lambda _battery: True,
    )
    ctl.publish(L1=300, L2=300, L3=300)

    await runtime.run()

    assert 0 < sum(intents(ctl).values()) <= 1000
    assert all(value >= 0 for value in intents(ctl).values())
    assert runtime.safety_status["L1"] == f"{mode}_charge_command_accepted"


@pytest.mark.parametrize("direction", (1, -1))
async def test_lost_reduction_ack_needs_new_feedback_after_successful_retry(freezer, direction):
    ctl, runtime = await start(freezer)
    ctl.publish(L1=-800 * direction, L2=-200 * direction)
    await runtime.run()
    getattr(ctl, "block_charge" if direction > 0 else "block_discharge").add("BAT_L1")
    ctl.ack["L1"] = False
    freezer.tick(1)
    ctl.publish(L1=0, L2=0, L3=-800 * direction)
    await runtime.run()
    # Simulate the stop reaching the inverter despite its lost ACK.
    ctl.coordinators[0].data[DELIVERED_AC_POWER_KEY] = 0
    freezer.tick(7)
    ctl.publish()
    await runtime.run()
    assert intents(ctl)["L3"] == 0
    ctl.ack["L1"] = True
    freezer.tick(5)
    ctl.publish()
    await runtime.run()
    assert intents(ctl)["L3"] == 0
    freezer.tick(1)
    ctl.publish()
    await runtime.run()
    assert intents(ctl)["L3"] == 0
    freezer.tick(4)
    ctl.publish()
    await runtime.run()
    assert intents(ctl)["L3"] == 800 * direction


@pytest.mark.parametrize("owner", ("manual", "ev_pause"))
async def test_cap_never_overrides_user_mode_or_ev_pause(freezer, owner):
    ctl, runtime = await start(freezer)
    ctl.publish(L1=800, L2=800, L3=800)
    ctl.manual_mode_enabled = owner == "manual"
    ctl.ev_charging_pause_enabled = owner == "ev_pause"
    ctl.writes.clear()

    await runtime.run()

    assert ctl.writes == []


@pytest.mark.parametrize("direction", (1, -1))
async def test_final_writer_clamp_is_acknowledged_and_does_not_starve_peers(freezer, direction):
    ctl, runtime = await start(freezer)
    original = ctl._set_battery_power

    async def clamp(battery, charge, discharge, **kwargs):
        if battery.name == "BAT_L1":
            charge, discharge = min(charge, 100), min(discharge, 100)
        return await original(battery, charge, discharge, **kwargs)

    ctl._set_battery_power = clamp
    ctl.publish(L1=-800 * direction, L2=-800 * direction)

    await runtime.run()

    assert intents(ctl)["L1"] == 100 * direction
    assert runtime.manager.planner.states["BAT_L1"].last_command_w == 100 * direction
    assert runtime._grid_charge_attempts["L1"].requested_w == 100 * direction
    assert intents(ctl)["L2"] == 800 * direction
    freezer.tick(7)
    ctl.publish(L1=0, L2=-800 * direction)
    await runtime.run()
    assert intents(ctl)["L2"] == 900 * direction


@pytest.mark.parametrize("direction", (1, -1))
async def test_failed_clamp_does_not_treat_intent_fields_as_acknowledgement(freezer, direction):
    ctl, runtime = await start(freezer)
    original = ctl._set_battery_power

    async def clamp(battery, charge, discharge, **kwargs):
        if battery.name == "BAT_L1":
            charge, discharge = min(charge, 100), min(discharge, 100)
        return await original(battery, charge, discharge, **kwargs)

    ctl._set_battery_power = clamp
    ctl.ack["L1"] = False
    ctl.publish(L1=-800 * direction, L2=-800 * direction)

    await runtime.run()

    assert intents(ctl)["L1"] == 100 * direction
    assert runtime.manager.planner.states["BAT_L1"].last_command_w == 0
    assert runtime._grid_charge_attempts["L1"].requested_w == 800 * direction
    assert not runtime._grid_charge_attempts["L1"].accepted
    assert intents(ctl)["L2"] == 200 * direction


async def test_wake_success_without_final_command_receipt_is_not_an_ack(freezer):
    ctl, runtime = await start(freezer)
    original = ctl._set_battery_power

    async def wake_only(battery, charge, discharge, **kwargs):
        if battery.name == "BAT_L1":
            # The wake routine may succeed without writing this requested W.
            return True
        return await original(battery, charge, discharge, **kwargs)

    ctl._set_battery_power = wake_only
    ctl.publish(L1=800, L2=800)

    await runtime.run()

    assert runtime.manager.planner.states["BAT_L1"].last_command_w == 0
    assert not runtime._grid_charge_attempts["L1"].accepted
    assert intents(ctl)["L2"] == -200


@pytest.mark.parametrize("sample_age", (3600, -5, None))
async def test_outsider_stale_missing_or_future_ac_timestamp_reserves_capacity(freezer, sample_age):
    ctl, runtime = await start(freezer)
    ctl.publish(L1=800, L2=800, L3=800)
    stamp = datetime.now(timezone.utc) - timedelta(seconds=sample_age or 0)
    ctl.coordinators.append(SimpleNamespace(
        name="other_owner", data={DELIVERED_AC_POWER_KEY: 0},
        _key_update_times={DELIVERED_AC_POWER_KEY: stamp} if sample_age is not None else {},
        commanded_charge_power=0, commanded_discharge_power=0,
        max_charge_power=3000, max_discharge_power=3000,
    ))

    await runtime.run()

    assert all(value == 0 for value in intents(ctl).values())


@pytest.mark.parametrize("owner", ("manual", "ev_pause"))
async def test_mode_handover_reestablishes_zero_before_releasing_old_budget(freezer, owner):
    ctl, runtime = await start(freezer)
    ctl.publish(L1=800, L2=200)
    await runtime.run()
    ctl.manual_mode_enabled = owner == "manual"
    ctl.ev_charging_pause_enabled = owner == "ev_pause"
    for battery in ctl.coordinators:
        # A separate manual/pause handler has already stopped the hardware.
        battery.data[DELIVERED_AC_POWER_KEY] = 0
        battery.commanded_charge_power = battery.commanded_discharge_power = 0
    ctl.writes.clear()
    await runtime.run()
    assert ctl.writes == []
    ctl.manual_mode_enabled = ctl.ev_charging_pause_enabled = False
    freezer.tick(7)
    ctl.publish(L1=0, L2=0, L3=800)

    await runtime.run()

    assert intents(ctl) == dict.fromkeys(PHASES, 0)
    assert len(ctl.writes) == 3
    freezer.tick(7)
    ctl.publish()
    await runtime.run()
    assert intents(ctl)["L3"] == -800


@pytest.mark.parametrize("direction", (1, -1))
@pytest.mark.parametrize("accepted", (True, False))
async def test_real_guarded_writer_and_phase_limiter_report_only_accepted_clamped_watts(
    freezer, direction, accepted,
):
    """Use production write guards, phase current cap and receipt callback."""
    freezer.move_to("2026-12-08 12:00:00+00:00")
    ctl = CappedController()
    # Keep the real writer's existing communication/delivery harness; only
    # battery I/O is simulated. No substitute clamp or fake callback is used.
    vars(ctl).update(vars(writer_controller()))
    ctl._non_responsive.record_comm_failure = lambda *_args, **_kwargs: None
    ctl.coordinators = []
    for phase, physical_phase in zip(PHASES, (PHASE_L1, PHASE_L2, PHASE_L3), strict=True):
        battery = FakeCoordinator(name=f"BAT_{phase}", data={
            "force_mode": 0, "set_charge_power": 0, "set_discharge_power": 0,
            "battery_power": 0, "battery_soc": 50, DELIVERED_AC_POWER_KEY: 0,
        }, apply_power=AsyncMock())
        battery.phase = physical_phase
        battery.commanded_discharge_power = 0
        battery._is_shutting_down = False
        battery._key_update_times = {DELIVERED_AC_POWER_KEY: datetime.now(timezone.utc)}

        async def apply(net, *, read_back, current=battery):
            if not accepted and current.name == "BAT_L1" and net != 0:
                return SetpointResult(
                    ok=False, net_power_w=net, confirmed=False,
                    failure_reason="comm_failure",
                )
            current.data[DELIVERED_AC_POWER_KEY] = current.data["battery_power"] = net
            current.data["force_mode"] = 1 if net > 0 else 2 if net < 0 else 0
            current.data["set_charge_power"] = max(0, net)
            current.data["set_discharge_power"] = max(0, -net)
            return _ok(net, battery_power_w=net)

        battery.apply_power.side_effect = apply
        ctl.coordinators.append(battery)
    ctl._set_battery_power = ChargeDischargeController._set_battery_power.__get__(ctl)
    runtime = PhaseRuntime(ctl)
    ctl._phase_runtime = runtime
    await runtime.run()
    freezer.tick(7)
    ctl.publish(L1=-800 * direction, L2=-800 * direction)
    ctl._phase_power_limiter = _limiter({
        "sensor.l1": _state(24.5 * direction),
        "sensor.l2": _state(0), "sensor.l3": _state(0),
    }, ctl.coordinators)

    await runtime.run()

    battery = ctl.coordinators[0]
    assert battery.apply_power.await_args.args == (100 * direction,)
    assert runtime.manager.planner.states["BAT_L1"].last_command_w == (
        100 * direction if accepted else 0
    )
    assert runtime._grid_charge_attempts["L1"].requested_w == (
        100 * direction if accepted else 800 * direction
    )
    assert runtime._grid_charge_attempts["L1"].accepted is accepted
    assert intents(ctl)["L2"] == (800 * direction if accepted else 200 * direction)
