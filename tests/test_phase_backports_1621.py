"""Cross-check the b7 guards against the fork's actual phase dispatcher."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from homeassistant.util import dt as dt_util

from custom_components.omnibattery import ChargeDischargeController
from custom_components.omnibattery.control.phase_runtime import PhaseRuntime
from custom_components.omnibattery.control.residual_load import uncovered_load_w
from custom_components.omnibattery.drivers import DELIVERED_AC_POWER_KEY
from tests.test_phase_direction_transitions import Controller, PHASES


@pytest.fixture(autouse=True)
def ha_clock(monkeypatch):
    monkeypatch.setattr(dt_util, "utcnow", lambda: datetime.now(timezone.utc))
    monkeypatch.setattr(dt_util, "now", lambda: datetime.now(timezone.utc))


@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("direction", (-1, 1))
async def test_one_meter_report_moves_only_its_own_phase_once(freezer, phase, direction):
    ctl = Controller()
    runtime = PhaseRuntime(ctl)
    await runtime.run()
    battery = runtime.by_name["BAT_" + phase]
    runtime.manager.acknowledge(phase, 1425 * direction)
    battery.data[DELIVERED_AC_POWER_KEY] = 1425 * direction
    ctl.writes.clear()
    freezer.tick(5)
    ctl.publish(**{phase: 421 * direction})
    await runtime.run()
    assert ctl.writes == [(phase, 1004 * direction, False)]
    for _ in range(2):
        freezer.tick(5)
        ctl.publish(**{phase: 421 * direction})
        battery._key_update_times = {DELIVERED_AC_POWER_KEY: dt_util.utcnow()}
        await runtime.run()
    assert len(ctl.writes) == 1
    other = next(k for k in PHASES if k != phase)
    ctl.publish(**{other: -321})
    await runtime.run()
    assert ctl.writes[-1] == (other, 321, False)
    # A safety cut must never be delayed by an unchanged reading.
    (ctl.block_charge if direction > 0 else ctl.block_discharge).add(battery.name)
    await runtime.run()
    assert ctl.writes[-1] == (phase, 0, True)


@pytest.mark.parametrize("direction", (-1, 1))
async def test_late_ac_feedback_does_not_stack_orders_or_cut_active_peer(freezer, direction):
    ctl = Controller()
    runtime = PhaseRuntime(ctl)
    await runtime.run()
    ctl.writes.clear()
    ctl.publish(L1=-450 * direction, L2=-720)
    await runtime.run()
    battery = ctl.coordinators[0]
    for load in (449, 452, 454, 453):
        freezer.tick(4)
        battery.data[DELIVERED_AC_POWER_KEY] = 0
        battery._key_update_times = {DELIVERED_AC_POWER_KEY: dt_util.utcnow()}
        ctl.publish(L1=-load * direction, L2=0)
        await runtime.run()
    assert max(abs(w) for phase, w, _ in ctl.writes if phase == "L1") <= 454
    assert [w for phase, w, _ in ctl.writes if phase == "L2"] == [720]


async def test_republish_is_not_an_ack_and_fallback_starts_its_own_sample(freezer):
    ctl = Controller()
    ctl.config_entry.data["phase_pd_channels"][0]["fallback_grid_sensor"] = "sensor.spare"
    runtime = PhaseRuntime(ctl)
    await runtime.run()
    ctl.ack["L1"] = False
    ctl.publish(L1=580)
    await runtime.run()
    ctl.ack["L1"] = True
    freezer.tick(6)
    ctl.publish()
    await runtime.run()
    assert runtime.manager.planner.states["BAT_L1"].last_command_w == -580
    freezer.tick(6)
    ctl.publish()
    await runtime.run()
    assert runtime.manager.planner.states["BAT_L1"].last_command_w == -580
    ctl.values["sensor.spare"] = ctl.values.pop("sensor.grid_l1")
    await runtime.run()
    assert runtime.manager.planner.states["BAT_L1"].last_command_w == -1160


@pytest.mark.parametrize("direction", (-1, 1))
async def test_derivative_cannot_kick_in_the_wrong_direction(freezer, direction):
    ctl = Controller()
    ctl.config_entry.data["phase_pd_channels"][0]["kd"] = 20
    runtime = PhaseRuntime(ctl)
    await runtime.run()
    previous = runtime.manager.planner.states["BAT_L1"]
    previous.previous_error = 700 * direction
    freezer.tick(2)
    ctl.publish(L1=160 * direction)
    await runtime.run()
    assert previous.last_command_w * direction <= 0


def test_slow_fleet_meter_preserves_the_original_ac_contribution():
    battery = SimpleNamespace(is_available=True, data={"ac_power": 1425})
    reading = SimpleNamespace(state="-421")
    ctl = SimpleNamespace(
        coordinators=[battery], consumption_sensor="sensor.grid",
        hass=SimpleNamespace(states=SimpleNamespace(get=lambda _: reading)),
    )
    assert uncovered_load_w(ctl, -421) == 1004
    battery.data["ac_power"] = 1004
    assert uncovered_load_w(ctl, -421) == 1004
    battery.battery_manual_mode_enabled = True
    assert uncovered_load_w(ctl, -421) == 583
    battery.battery_manual_mode_enabled = False
    reading.state = "-101"
    assert uncovered_load_w(ctl, -101) == 903


def test_timing_accepts_automatic_phase_owner_and_forgets_manual_commands():
    ctl = ChargeDischargeController.__new__(ChargeDischargeController)
    ctl._power_timing = Mock()
    ctl._is_power_untimed = lambda _: False
    battery = SimpleNamespace(data={"ac_power": -300})
    ctl._time_power_order(battery, 1800, "phase:L2")
    ctl._power_timing.order.assert_called_once_with(battery, 1800, 300.0)
    ctl._time_power_order(battery, 1800, "global_manual")
    ctl._power_timing.forget.assert_called_once_with(battery)
