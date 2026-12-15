"""#956: restart persistence and diagnostic Recorder semantics.

The fork owns independent phase history as well as the shared energy tracker.
Stopping must persist the current totals even if another shutdown step fails.
No test connects to a battery or to a running Home Assistant instance.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.util import dt as dt_util

from custom_components.omnibattery import ChargeDischargeController
from custom_components.omnibattery.sensor import (
    ConsumptionProfileCaptureSensor,
    DailyGridExportEnergySensor,
    DailyGridImportEnergySensor,
    DailyHomeEnergySensor,
    DailySolarEnergySensor,
)
from custom_components.omnibattery.tracking.consumption_tracker import ConsumptionTracker
from tests.test_control_sample_scheduling import _main_controller, _state


def _stop_rig(*, failing_step=None):
    calls = []
    controller = SimpleNamespace(
        _accumulation_frozen=False,
        _unloading=False,
    )

    def step(label):
        async def run():
            assert controller._accumulation_frozen, "freeze before awaiting persistence"
            calls.append(label)
            if label == failing_step:
                raise OSError(f"{label} unavailable")
        return run

    controller.async_stop_background_tasks = step("stop-control")
    controller._consumption_tracker = SimpleNamespace(async_save_all=step("save-tracker"))
    controller._phase_demand_profile = SimpleNamespace(async_save=step("save-phase"))
    controller._hourly_balance_mgr = SimpleNamespace(async_unload=step("save-hourly"))
    controller._daily_operation_timeline = SimpleNamespace(async_shutdown=step("save-timeline"))
    return controller, calls


@pytest.mark.parametrize(
    "failing_step", [None, "stop-control", "save-tracker", "save-phase", "save-hourly", "save-timeline"]
)
async def test_stop_flushes_the_other_stores_despite_a_failed_step(failing_step):
    controller, calls = _stop_rig(failing_step=failing_step)

    await ChargeDischargeController.async_on_homeassistant_stop(controller)

    assert controller._accumulation_frozen is True
    assert controller._unloading is True
    assert set(calls) == {
        "stop-control", "save-tracker", "save-phase", "save-hourly", "save-timeline"
    }
    assert calls.index("stop-control") < calls.index("save-tracker")
    assert calls.index("stop-control") < calls.index("save-phase")


@pytest.mark.parametrize("frozen", [False, True])
async def test_a_frozen_cycle_cannot_change_the_flushed_energy(frozen):
    first = datetime(2026, 11, 30, tzinfo=timezone.utc)
    controller = _main_controller({"state": _state(1500, first)}, [])
    controller._compute_pd_new_power = lambda *_a: 1000.0
    controller.previous_power = 0.0
    controller.last_output_sign = 0
    controller.ev_charging_pause_enabled = True
    controller._enforce_ev_charging_pause = AsyncMock()
    controller._accumulation_frozen = frozen
    accumulate = AsyncMock()
    controller._consumption_tracker = SimpleNamespace(
        handle_accumulator_daily_reset=Mock(),
        accumulate_household_consumption=accumulate,
        handle_daily_energy_reset=Mock(),
        accumulate_daily_solar_energy=accumulate,
        accumulate_daily_home_energy=accumulate,
        accumulate_daily_grid_energy=accumulate,
        maybe_save_accumulators=Mock(),
    )

    await controller._run_control_cycle(now=first + timedelta(seconds=1))

    assert accumulate.await_count == (0 if frozen else 4)
    assert controller._consumption_tracker.maybe_save_accumulators.call_count == (0 if frozen else 1)


class _MemoryStore:
    def __init__(self, data=None):
        self.data = deepcopy(data)

    async def async_save(self, data):
        self.data = deepcopy(data)

    async def async_load(self):
        return deepcopy(self.data)


async def test_restart_restores_final_daily_totals_beyond_the_last_throttled_save():
    controller, _calls = _stop_rig()
    today = dt_util.now().date()
    values = {
        "_daily_solar_energy_kwh": 6.7891,
        "_daily_home_energy_kwh": 12.3456,
        "_daily_grid_import_energy_kwh": 4.5678,
        "_daily_grid_export_energy_kwh": 0.8765,
        "_household_energy_accumulator": 10.4321,
    }
    for key, value in values.items():
        setattr(controller, key, value)
    controller._household_accumulator_date = today
    controller._daily_grid_energy_date = today
    controller._daily_home_energy_date = today
    controller._daily_solar_energy_date = today
    controller._daily_solar_forecast_initial_kwh = 8.0
    controller._daily_solar_forecast_initial_date = today
    controller._daily_consumption_history = []
    controller._daily_grid_at_min_soc_kwh = 0.25
    tracker = ConsumptionTracker.__new__(ConsumptionTracker)
    tracker._controller = controller
    tracker._daily_energy_store = _MemoryStore({
        "date": today.isoformat(), "solar_kwh": 6.0, "home_kwh": 12.0,
        "grid_import_kwh": 4.0, "grid_export_kwh": 0.5,
    })
    tracker._accumulator_store = _MemoryStore()
    tracker._consumption_store = _MemoryStore()
    tracker._vacation_store = _MemoryStore()
    tracker._background_tasks = set()
    tracker._vacation_save_task = None
    tracker._vacation_periods = []
    tracker._vacation_nights = []
    tracker._backfill_coordinator = SimpleNamespace(async_cancel=AsyncMock())
    tracker._consumption_profile = SimpleNamespace(cancel_backfill=Mock(), async_save_all=AsyncMock())
    tracker._solar_profile = SimpleNamespace(cancel_backfill=Mock(), async_save_all=AsyncMock())
    controller._consumption_tracker = tracker

    await ChargeDischargeController.async_on_homeassistant_stop(controller)

    restored_controller = SimpleNamespace()
    restored = ConsumptionTracker.__new__(ConsumptionTracker)
    restored._controller = restored_controller
    restored._daily_energy_store = tracker._daily_energy_store
    restored._accumulator_store = tracker._accumulator_store
    await restored.load_daily_energy()
    await restored.load_accumulators()
    for key, value in values.items():
        assert getattr(restored_controller, key) == pytest.approx(value)
    assert restored_controller._daily_solar_forecast_initial_kwh == 8.0
    tracker._consumption_profile.async_save_all.assert_awaited_once()
    tracker._solar_profile.async_save_all.assert_awaited_once()


def test_capture_accepts_a_recorder_replacement_without_promising_monotonic_statistics():
    capture = {"energy_kwh": 3.786}
    controller = SimpleNamespace(_consumption_tracker=SimpleNamespace(
        consumption_profile=SimpleNamespace(current_day_capture=lambda: capture),
    ))
    sensor = ConsumptionProfileCaptureSensor(controller)

    assert sensor.native_value == 3.786
    capture["energy_kwh"] = 3.735
    assert sensor.native_value == 3.735
    assert sensor.state_class is None
    assert sensor.device_class is SensorDeviceClass.ENERGY
    assert sensor.native_unit_of_measurement == "kWh"
    assert sensor.entity_id == "sensor.omnibattery_consumption_profile_capture"


@pytest.mark.parametrize("sensor_class", [
    DailySolarEnergySensor, DailyHomeEnergySensor,
    DailyGridImportEnergySensor, DailyGridExportEnergySensor,
])
def test_real_daily_energy_sensors_keep_energy_dashboard_statistics(sensor_class):
    sensor = sensor_class(SimpleNamespace())
    assert sensor.state_class is SensorStateClass.TOTAL_INCREASING
    assert sensor.device_class is SensorDeviceClass.ENERGY
    assert sensor.native_unit_of_measurement == "kWh"
