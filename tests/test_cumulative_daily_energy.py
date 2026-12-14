"""Daily energy derived from lifetime hardware counters."""
from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from homeassistant.core import State
from homeassistant.util import dt as dt_util

from custom_components.omnibattery.sensors.calculated_sensors import (
    CumulativeDailyEnergySensor,
    SyntheticEnergySensor,
    _CumulativeDailyEnergyData,
    _highest_daily_energy_value,
    _legacy_daily_energy_value,
)


def test_accumulates_counter_deltas_within_same_day():
    state = _CumulativeDailyEnergyData(0.0, None, "2026-07-20")

    state.update(491.0, "2026-07-20")
    state.update(491.4, "2026-07-20")
    state.update(492.1, "2026-07-20")

    assert state.kwh == pytest.approx(1.1)
    assert state.last_total == 492.1


def test_roundtrip_restores_value_and_baseline():
    original = _CumulativeDailyEnergyData(1.7, 492.7, "2026-07-20")
    restored = _CumulativeDailyEnergyData.from_dict(original.as_dict())

    assert restored == original
    restored.update(493.0, "2026-07-20")
    assert restored.kwh == pytest.approx(2.0)


def test_first_sample_after_midnight_starts_new_day():
    state = _CumulativeDailyEnergyData(2.4, 492.4, "2026-07-20")

    state.update(492.6, "2026-07-21")

    assert state.kwh == 0.0
    assert state.last_total == 492.6
    assert state.reset_date == "2026-07-21"


def test_counter_reset_preserves_daily_value_and_rebases():
    state = _CumulativeDailyEnergyData(1.4, 492.4, "2026-07-20")

    state.update(0.0, "2026-07-20")
    assert state.kwh == 1.4
    state.update(0.3, "2026-07-20")

    assert state.kwh == pytest.approx(1.7)
    assert state.last_total == 0.3


def _daily_sensor(source_key="total_charging_energy", *, capacity=10.0):
    today = dt_util.now().date().isoformat()
    sensor = CumulativeDailyEnergySensor.__new__(CumulativeDailyEnergySensor)
    sensor._source_key = source_key
    sensor._key = source_key.replace("total_", "total_daily_", 1)
    sensor._precision = 2
    sensor._energy_data = _CumulativeDailyEnergyData(1.2, 6.4, today)
    sensor.coordinator = SimpleNamespace(
        data={source_key: 6.4, "battery_total_energy": capacity}
    )
    return sensor


@pytest.mark.parametrize(
    "source_key", ["total_charging_energy", "total_discharging_energy"]
)
def test_changed_source_counter_preserves_daily_value_and_rebases(source_key):
    # #621: replacing a daily source with a lifetime source is not new energy.
    sensor = _daily_sensor(source_key)
    sensor.coordinator.data[source_key] = 5231.0

    sensor._accumulate()
    sensor._publish_daily()

    assert sensor.native_value == 1.2
    assert sensor.coordinator.data[sensor._key] == 1.2
    assert sensor._energy_data.last_total == 5231.0
    # A restart must retain both today's energy and the new counter baseline.
    sensor._energy_data = _CumulativeDailyEnergyData.from_dict(
        sensor.extra_restore_state_data.as_dict()
    )
    sensor.coordinator.data[source_key] = 5231.5
    sensor._accumulate()

    assert sensor.native_value == 1.7
    assert sensor._energy_data.last_total == 5231.5


@pytest.mark.parametrize("step, expected", [(12.0, 13.2), (20.0, 21.2), (20.01, 1.2)])
def test_valid_gaps_count_and_steps_above_twice_capacity_only_rebase(step, expected):
    sensor = _daily_sensor()
    sensor._energy_data.last_total = 500.0
    sensor.coordinator.data[sensor._source_key] = 500.0 + step

    sensor._accumulate()

    assert sensor._energy_data.kwh == pytest.approx(expected)
    assert sensor._energy_data.last_total == 500.0 + step
    sensor.coordinator.data[sensor._source_key] += 0.5
    sensor._accumulate()
    assert sensor._energy_data.kwh == pytest.approx(expected + 0.5)


@pytest.mark.parametrize(
    "capacity", [None, 0, -1, "unavailable", float("nan"), float("inf")]
)
def test_unknown_capacity_keeps_counter_accumulation_compatible(capacity):
    sensor = _daily_sensor(capacity=capacity)
    sensor.coordinator.data[sensor._source_key] = 7.4

    sensor._accumulate()

    assert sensor._energy_data.kwh == pytest.approx(2.2)


@pytest.mark.parametrize(
    "total", [None, "unavailable", -1, float("nan"), float("inf"), -float("inf")]
)
def test_invalid_total_does_not_replace_the_valid_baseline(total):
    sensor = _daily_sensor()
    sensor.coordinator.data[sensor._source_key] = total

    sensor._accumulate()

    assert sensor._energy_data.kwh == 1.2
    assert sensor._energy_data.last_total == 6.4
    sensor.coordinator.data[sensor._source_key] = 6.9
    sensor._accumulate()
    assert sensor._energy_data.kwh == pytest.approx(1.7)


def test_step_guard_keeps_midnight_and_counter_reset_semantics():
    state = _CumulativeDailyEnergyData(2.4, 492.4, "2026-07-20")

    state.update(9000.0, "2026-07-21", max_step_kwh=20.0)
    assert state.kwh == 0.0
    assert state.last_total == 9000.0
    assert state.reset_date == "2026-07-21"
    state.update(9000.4, "2026-07-21", max_step_kwh=20.0)
    state.update(0.0, "2026-07-21", max_step_kwh=20.0)
    assert state.kwh == pytest.approx(0.4)
    state.update(0.2, "2026-07-21", max_step_kwh=20.0)
    assert state.kwh == pytest.approx(0.6)


def test_changed_discharge_source_keeps_backup_energy_separate():
    sensor = _daily_sensor("total_discharging_energy")
    sensor.coordinator.data.update(
        total_discharging_energy=5231.0,
        backup_daily_discharging_energy=0.2,
    )

    sensor._accumulate()
    sensor._publish_daily()

    assert sensor._energy_data.kwh == 1.2  # hardware-derived portion only
    assert sensor.native_value == 1.4
    assert sensor.coordinator.data[sensor._key] == pytest.approx(1.4)


@pytest.mark.parametrize(
    "payload",
    (
        {},
        {"kwh": "unavailable", "last_total": 10, "reset_date": "2026-07-20"},
        {"kwh": 1, "last_total": "bad", "reset_date": "2026-07-20"},
    ),
)
def test_malformed_restore_payload_is_rejected(payload):
    assert _CumulativeDailyEnergyData.from_dict(payload) is None


def test_legacy_daily_value_preserves_current_day_sensor_state():
    now = dt_util.now()
    state = State("sensor.battery_daily_charge", "1.7", last_updated=now)

    assert _legacy_daily_energy_value(state, now.date().isoformat()) == 1.7


def test_legacy_daily_value_rejects_a_previous_day_state():
    yesterday = dt_util.now() - timedelta(days=1)
    state = State("sensor.battery_daily_charge", "1.7", last_updated=yesterday)

    assert _legacy_daily_energy_value(state, dt_util.now().date().isoformat()) is None


def test_recorder_recovery_uses_highest_value_after_a_partial_new_total():
    now = dt_util.now()
    states = [
        State("sensor.battery_daily_charge", "1.7", last_updated=now),
        State("sensor.battery_daily_charge", "0.2", last_updated=now),
        State("sensor.battery_daily_charge", "unavailable", last_updated=now),
    ]

    assert _highest_daily_energy_value(states) == 1.7


def test_cumulative_sensor_ignores_callbacks_until_restore_finishes():
    sensor = CumulativeDailyEnergySensor.__new__(CumulativeDailyEnergySensor)
    sensor._restore_complete = False
    sensor._accumulate = Mock()
    sensor._publish_daily = Mock()

    sensor._handle_coordinator_update()

    sensor._accumulate.assert_not_called()
    sensor._publish_daily.assert_not_called()


def test_synthetic_sensor_ignores_callbacks_until_restore_finishes():
    sensor = SyntheticEnergySensor.__new__(SyntheticEnergySensor)
    sensor._restore_complete = False
    sensor._accumulate = Mock()
    sensor._publish_total = Mock()

    sensor._handle_coordinator_update()

    sensor._accumulate.assert_not_called()
    sensor._publish_total.assert_not_called()


def test_daily_sources_publish_value_and_reset_date_metadata():
    cumulative = CumulativeDailyEnergySensor.__new__(CumulativeDailyEnergySensor)
    cumulative.coordinator = SimpleNamespace(data={})
    cumulative._key = "total_daily_charging_energy"
    cumulative._energy_data = _CumulativeDailyEnergyData(
        1.7, 492.7, "2026-07-28"
    )

    cumulative._publish_daily()

    assert cumulative.coordinator.data == {
        "total_daily_charging_energy": 1.7,
        "total_daily_charging_energy_reset_date": "2026-07-28",
    }

    synthetic = SyntheticEnergySensor.__new__(SyntheticEnergySensor)
    synthetic.coordinator = SimpleNamespace(data={})
    synthetic._key = "total_daily_discharging_energy"
    synthetic._kwh = 0.8
    synthetic._daily = True
    synthetic._reset_date = date(2026, 7, 28)

    synthetic._publish_total()

    assert synthetic.coordinator.data == {
        "total_daily_discharging_energy": 0.8,
        "total_daily_discharging_energy_reset_date": "2026-07-28",
    }
