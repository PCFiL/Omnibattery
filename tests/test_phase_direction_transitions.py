"""Phase-local direction changes wait at accepted idle, never at a higher W.

Exercise the production dispatcher/planner with simulated driver acceptance.
Acceptance and elapsed settling time are not physical AC-stop certification.
"""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from homeassistant.util import dt as dt_util

from custom_components.omnibattery.control.phase_runtime import PhaseRuntime
from custom_components.omnibattery.drivers import DELIVERED_AC_POWER_KEY

PHASES = ("L1", "L2", "L3")


@pytest.fixture(autouse=True)
def frozen_homeassistant_clock(monkeypatch):
    # HA's cached datetime callables are not rewritten by freezegun itself.
    monkeypatch.setattr(dt_util, "utcnow", lambda: datetime.now(timezone.utc))
    monkeypatch.setattr(dt_util, "now", lambda: datetime.now(ZoneInfo("Europe/Paris")))


class Controller:
    def __init__(self, *, latencies=(3.0, 3.0, 3.0)):
        self.config_entry = SimpleNamespace(entry_id="direction_test", data={
            "max_contracted_power": 7500,  # 2500 W grid import per phase
            "phase_pd_channels": [
                {"phase": phase, "battery": f"BAT_{phase}",
                 "grid_sensor": f"sensor.grid_{phase.lower()}", "enabled": True,
                 "deadband_w": 0, "min_command_interval_s": 0, "max_step_w": 800}
                for phase in PHASES
            ],
        })
        self.coordinators = [SimpleNamespace(
            name=f"BAT_{phase}", data={"battery_soc": 50, DELIVERED_AC_POWER_KEY: 0},
            capabilities=SimpleNamespace(actuator_latency_s=latency),
            is_available=True, rs485_user_disabled=False,
        ) for phase, latency in zip(PHASES, latencies)]
        self.values = {}
        self.grid = dict.fromkeys(PHASES, 0)
        self.consumption_sensor = "sensor.total_grid"
        self.hass = SimpleNamespace(states=SimpleNamespace(get=self.values.get))
        self.manual_mode_enabled = False
        self.ev_charging_pause_enabled = False
        self.manual_batteries = set()
        self.backup_batteries = set()
        self.block_charge = set()
        self.block_discharge = set()
        self.ack = dict.fromkeys(PHASES, True)
        self.writes = []
        self.publish()

    def publish(self, **grid):
        self.grid.update(grid)
        for phase, watts in self.grid.items():
            self.values[f"sensor.grid_{phase.lower()}"] = SimpleNamespace(
                state=str(watts), attributes={"unit_of_measurement": "W"},
                last_reported=datetime.now(timezone.utc),
            )
        self.values[self.consumption_sensor] = SimpleNamespace(
            state="900", last_reported=datetime.now(timezone.utc),
        )

    def _is_battery_manual_owned(self, battery): return battery.name in self.manual_batteries
    def _is_backup_function_active(self, battery): return battery.name in self.backup_batteries
    def _is_manual_slot_owned(self, battery): return False
    def _battery_power_limit(self, battery, charging): return 3000
    def get_charge_blockers(self, battery):
        return {"soc": True} if battery.name in self.block_charge else {}
    def get_discharge_blockers(self, battery):
        return {"soc": True} if battery.name in self.block_discharge else {}
    def _apply_meter_transform(self, state): return float(state.state) if state else None
    def _sensor_is_within_stale_tolerance(self, stamp): return True
    def _predictive_charge_ceiling(self): return 7500

    async def _set_battery_power(self, battery, charge, discharge, *, owner, force_write=False):
        phase = owner.removeprefix("phase:")
        self.writes.append((phase, charge - discharge, force_write))
        if self.ack[phase]:
            battery.data[DELIVERED_AC_POWER_KEY] = charge - discharge
        return self.ack[phase]


async def start(freezer, phase, *, direction=1, latencies=(3.0, 3.0, 3.0)):
    freezer.move_to("2026-11-30 00:00:00+00:00")
    ctl = Controller(latencies=latencies)
    runtime = PhaseRuntime(ctl)
    await runtime.run()
    freezer.tick(1)
    ctl.publish(**{phase: -15 * direction})
    await runtime.run()
    assert ctl.writes[-1][:2] == (phase, 15 * direction)
    return ctl, runtime


async def reverse(freezer, ctl, runtime, phase, *, direction=1):
    freezer.tick(1)
    ctl.publish(**{phase: 240 * direction})
    await runtime.run()
    assert ctl.writes[-1] == (phase, 0, True)


@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("direction", (1, -1))
async def test_reversal_stops_without_raising_small_previous_power(freezer, phase, direction):
    ctl, runtime = await start(freezer, phase, direction=direction)
    await reverse(freezer, ctl, runtime, phase, direction=direction)
    count = len(ctl.writes)
    freezer.tick(5)
    ctl.publish()
    await runtime.run()
    assert len(ctl.writes) == count  # Own Zendure settle window is six seconds.
    freezer.tick(1)
    ctl.publish()
    await runtime.run()
    assert ctl.writes[-1][:2] == (phase, -240 * direction)
    assert all(runtime.manager.planner.states[f"BAT_{other}"].last_command_w == 0
               for other in PHASES if other != phase)


@pytest.mark.parametrize("phase", PHASES)
async def test_exact_zero_before_reverse_also_waits_for_settling(freezer, phase):
    ctl, runtime = await start(freezer, phase)
    freezer.tick(1)
    ctl.publish(**{phase: 15})
    await runtime.run()
    assert ctl.writes[-1] == (phase, 0, True)
    count = len(ctl.writes)
    freezer.tick(1)
    ctl.publish(**{phase: 240})
    await runtime.run()
    assert len(ctl.writes) == count


@pytest.mark.parametrize("phase", PHASES)
async def test_opposite_to_unacknowledged_nonzero_write_still_stops_first(freezer, phase):
    freezer.move_to("2026-11-30 00:00:00+00:00")
    ctl = Controller()
    runtime = PhaseRuntime(ctl)
    await runtime.run()
    freezer.tick(1)
    ctl.ack[phase] = False
    ctl.publish(**{phase: -240})
    await runtime.run()
    assert runtime.manager.planner.states[f"BAT_{phase}"].last_command_w == 0
    assert ctl.writes[-1][:2] == (phase, 240)
    ctl.ack[phase] = True
    await reverse(freezer, ctl, runtime, phase)
    assert runtime.safety_status[phase] == "direction_change_stop_command_accepted"


@pytest.mark.parametrize("phase", PHASES)
async def test_failed_zero_ack_retries_then_starts_its_settle_window(freezer, phase):
    ctl, runtime = await start(freezer, phase)
    ctl.ack[phase] = False
    await reverse(freezer, ctl, runtime, phase)
    assert runtime.manager.planner.states[f"BAT_{phase}"].last_command_w == 15
    count = len(ctl.writes)
    freezer.tick(4)
    ctl.publish()
    await runtime.run()
    assert len(ctl.writes) == count
    ctl.ack[phase] = True
    freezer.tick(1)
    ctl.publish()
    await runtime.run()
    assert ctl.writes[-1] == (phase, 0, True)
    count = len(ctl.writes)
    freezer.tick(5)
    ctl.publish()
    await runtime.run()
    assert len(ctl.writes) == count
    freezer.tick(1)
    ctl.publish()
    await runtime.run()
    assert ctl.writes[-1][:2] == (phase, -240)


@pytest.mark.parametrize("phase", PHASES)
async def test_elapsed_time_requires_a_post_settle_phase_meter_sample(freezer, phase):
    ctl, runtime = await start(freezer, phase)
    await reverse(freezer, ctl, runtime, phase)
    count = len(ctl.writes)
    freezer.tick(6)
    await runtime.run()  # Previous sample is still <15s old, but precedes the stop.
    assert len(ctl.writes) == count
    assert runtime.safety_status[phase] == "direction_change_waiting_fresh_meter"
    ctl.publish()
    await runtime.run()
    assert ctl.writes[-1][:2] == (phase, -240)


async def test_phase_settle_windows_use_only_their_own_battery_latency(freezer):
    freezer.move_to("2026-11-30 00:00:00+00:00")
    ctl = Controller(latencies=(0.8, 3.0, 8.0))
    runtime = PhaseRuntime(ctl)
    await runtime.run()
    freezer.tick(1)
    ctl.publish(L1=-15, L2=-15, L3=-15)
    await runtime.run()
    freezer.tick(1)
    ctl.publish(L1=240, L2=240, L3=240)
    await runtime.run()
    freezer.tick(5)
    ctl.publish()
    await runtime.run()
    assert runtime.manager.planner.states["BAT_L1"].last_command_w == -240
    assert runtime.manager.planner.states["BAT_L2"].last_command_w == 0
    assert runtime.manager.planner.states["BAT_L3"].last_command_w == 0
    freezer.tick(1)
    ctl.publish()
    await runtime.run()
    assert runtime.manager.planner.states["BAT_L2"].last_command_w == -240
    assert runtime.manager.planner.states["BAT_L3"].last_command_w == 0


@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("mode", ("tempo", "weekly", "predictive", "soc_recovery"))
async def test_forced_charge_cannot_bypass_pending_direction_handoff(freezer, phase, mode):
    ctl, runtime = await start(freezer, phase, direction=-1)
    await reverse(freezer, ctl, runtime, phase, direction=-1)
    ctl._tempo_charge_active = mode == "tempo"
    ctl.weekly_full_charge_enabled = mode == "weekly"
    ctl._weekly_full_charge_unlocked = lambda: mode == "weekly"
    ctl._weekly_charge_mgr = SimpleNamespace(
        is_battery_full=lambda battery: False, charge_requested=lambda battery: True,
    )
    if mode == "predictive":
        ctl.predictive_charging_enabled = True
        ctl.predictive_charging_overridden = False
        ctl.grid_charging_active = True
        ctl._phase_predictive_targets = {f"BAT_{phase}": 80}
        runtime._predictive_soc_hold = SimpleNamespace(
            async_refresh=AsyncMock(), status={},
            discharge_limit=lambda phase, battery, maximum, **kw: maximum,
            recharge_target=lambda *a, **kw: None,
        )
    if mode == "soc_recovery":
        runtime._soc_recovery = SimpleNamespace(
            async_load=AsyncMock(),
            decide=lambda current, battery, **kw: SimpleNamespace(
                target_soc=80 if current == phase else None
            ),
        )
    count = len([item for item in ctl.writes if item[0] == phase])
    freezer.tick(1)
    ctl.publish()
    await runtime.run()
    assert len([item for item in ctl.writes if item[0] == phase]) == count
    assert runtime.safety_status[phase] == "direction_change_settling"
    freezer.tick(5)
    ctl.publish()
    await runtime.run()
    assert [item for item in ctl.writes if item[0] == phase][-1][1] > 0
    assert runtime.safety_status[phase] == f"{mode}_charge_command_accepted"


@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("owner", ("manual_mode_enabled", "ev_charging_pause_enabled",
                                  "manual_batteries", "backup_batteries"))
async def test_intervening_owner_invalidates_old_zero_ack_without_writing(freezer, phase, owner):
    ctl, runtime = await start(freezer, phase)
    await reverse(freezer, ctl, runtime, phase)
    if owner.endswith("batteries"):
        getattr(ctl, owner).add(f"BAT_{phase}")
    else:
        setattr(ctl, owner, True)
    count = len([item for item in ctl.writes if item[0] == phase])
    freezer.tick(8)
    ctl.publish()
    await runtime.run()
    assert len([item for item in ctl.writes if item[0] == phase]) == count
    if owner.endswith("batteries"):
        getattr(ctl, owner).clear()
    else:
        setattr(ctl, owner, False)
    await runtime.run()
    assert ctl.writes[-1] == (phase, 0, True)
    assert runtime.safety_status[phase] == "direction_change_stop_command_accepted"


@pytest.mark.parametrize("phase", PHASES)
async def test_safety_reduction_precedes_transition_gate(freezer, phase):
    ctl, runtime = await start(freezer, phase)
    ctl.ack[phase] = False
    await reverse(freezer, ctl, runtime, phase)
    ctl.ack[phase] = True
    ctl.block_charge.add(f"BAT_{phase}")
    freezer.tick(5)  # Retry cadence is retained; no nonzero write is permitted.
    ctl.publish()
    await runtime.run()
    assert ctl.writes[-1] == (phase, 0, True)
    assert runtime.manager.planner.states[f"BAT_{phase}"].last_command_w == 0
    assert runtime.safety_status[phase] == "power_limit_command_accepted"


@pytest.mark.parametrize("phase", PHASES)
async def test_after_settling_recomputes_current_direction_instead_of_replaying(freezer, phase):
    ctl, runtime = await start(freezer, phase)
    await reverse(freezer, ctl, runtime, phase)
    prior = runtime.manager.planner.states[f"BAT_{phase}"]
    assert prior.previous_error is None
    assert prior.pending_error is None
    freezer.tick(6)
    ctl.publish(**{phase: -90})  # The opposite-direction transient disappeared.
    await runtime.run()
    assert ctl.writes[-1][:2] == (phase, 90)
