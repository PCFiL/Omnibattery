"""Observations must not acquire control or publish missing money as zero."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.sensor import SensorStateClass

from custom_components.omnibattery import ChargeDischargeController
from custom_components.omnibattery.sensor import WeeklyFullChargeSensor
from custom_components.omnibattery.sensors import savings_sensors as sensors


NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def tracker(monkeypatch):
    monkeypatch.setattr(sensors.dt_util, "now", lambda: NOW)
    tally = SimpleNamespace(paid=1.5, without=1.0, bare=2.0, saving=-0.5,
                            solar_saving=1.0, home_cover=0.1, grid_sale=0.0,
                            grid_charge=0.6, stored_sun=0.0,
                            solar_self=0.8, solar_export=0.2)
    return SimpleNamespace(
        today_date="2026-12-14", since="2026-12-14", today=tally, total=tally,
        covered_s=3600, solar_covered_s=0, total_covered_s=3600,
        total_solar_covered_s=0, months={"2026-12": tally},
        month_coverage={"2026-12": {"covered_s": 3600, "solar_covered_s": 0}},
        diagnostic_snapshot=lambda: {"status": "ok", "covered_s": 3600},
    )


@pytest.mark.parametrize("kind", list(sensors.SAVINGS_SENSOR_KINDS))
def test_missing_observations_are_unknown_not_free_energy(tracker, kind):
    tracker.covered_s = tracker.total_covered_s = 0
    sensor = sensors.SavingsSensor(SimpleNamespace(), tracker, kind, "EUR")
    assert sensor.native_value is None


@pytest.mark.parametrize("kind", list(sensors.SOLAR_SAVINGS_SENSOR_KINDS))
def test_missing_solar_does_not_invent_zero_savings(tracker, kind):
    sensor = sensors.SavingsSensor(SimpleNamespace(), tracker, kind, "EUR")
    assert sensor.native_value is None
    tracker.solar_covered_s = tracker.total_solar_covered_s = 3600
    assert sensor.native_value is not None


def test_grid_charge_can_produce_negative_daily_saving(tracker):
    sensor = sensors.SavingsSensor(SimpleNamespace(), tracker, "daily_savings", "EUR")
    assert sensor.native_value == -0.5
    assert sensor.state_class == SensorStateClass.TOTAL
    assert "last_reset" not in sensor._unrecorded_attributes
    assert "accounting" in sensor._unrecorded_attributes


def test_yesterdays_total_cannot_masquerade_as_today(tracker):
    tracker.today_date = "2026-12-13"
    daily = sensors.SavingsSensor(SimpleNamespace(), tracker, "daily_cost", "EUR")
    cumulative = sensors.SavingsSensor(SimpleNamespace(), tracker, "total_savings", "EUR")
    assert daily.native_value is None
    assert cumulative.native_value == -0.5


def test_sensors_use_the_same_day_and_month_as_the_tracker(tracker):
    paris = ZoneInfo("Europe/Paris")
    tracker.local_now = lambda: datetime(2026, 12, 31, 23, 30, tzinfo=timezone.utc).astimezone(paris)
    tracker.today_date = "2027-01-01"
    tracker.months = {"2027-01": tracker.today}
    tracker.month_coverage = {"2027-01": {"covered_s": 1800, "solar_covered_s": 0}}
    daily = sensors.SavingsSensor(SimpleNamespace(), tracker, "daily_cost", "EUR")
    monthly = sensors.SavingsHistorySensor(tracker, "EUR")
    assert daily.native_value == 1.5
    assert monthly.native_value == -0.5
    assert daily.last_reset.astimezone(timezone.utc) == datetime(2026, 12, 31, 23, tzinfo=timezone.utc)


def test_empty_month_is_unknown_in_the_history_as_well(tracker):
    tracker.month_coverage = {"2026-12": {"covered_s": 0, "solar_covered_s": 0}}
    history = sensors.SavingsHistorySensor(tracker, "EUR")
    assert history.native_value is None
    assert history.extra_state_attributes["months"][0]["paid"] is None


def test_month_preserves_unknown_solar_and_reports_coverage(tracker):
    history = sensors.SavingsHistorySensor(tracker, "EUR")
    assert history.native_value == -0.5
    month = history.extra_state_attributes["months"][0]
    assert month["solar"] is None
    assert month["bare"] is None
    assert month["paid"] == 1.5
    assert month["coverage"]["covered_s"] == 3600


def test_solar_sensor_preserves_existing_weekly_state_and_ids():
    outcome = {"state": "unknown", "reason": "phase_forecast_missing"}
    controller = SimpleNamespace(
        weekly_full_charge_day="sun", charge_delay_enabled=False,
        _weekly_charge_status={"state": "Charging to 100%", "solar_outlook": outcome,
                               "solar_sufficient": None, "energy_needed_kwh": 4,
                               "net_solar_kwh": 6},
    )
    sensor = WeeklyFullChargeSensor(None, None, controller)
    assert sensor.native_value == "charging"
    assert sensor.extra_state_attributes["solar_sufficient"] is None
    assert sensor.extra_state_attributes["solar_outlook"] == outcome
    assert "solar_outlook" in sensor._unrecorded_attributes


@pytest.mark.parametrize("mode", ["manual", "ev_pause", "automatic"])
def test_observations_run_independently_of_control_ownership(mode):
    savings, outlook, power = Mock(), Mock(), Mock(side_effect=AssertionError("No power write"))
    ctl = SimpleNamespace(
        _savings_tracker=SimpleNamespace(sample=savings),
        _weekly_charge_mgr=SimpleNamespace(update_solar_outlook=outlook),
        manual_mode_enabled=mode == "manual", ev_charging_pause_enabled=mode == "ev_pause",
        previous_power=-1200, set_power=power,
    )
    ChargeDischargeController._refresh_observational_features(ctl, now=NOW)
    savings.assert_called_once_with(now=NOW)
    outlook.assert_called_once_with(now=NOW)
    assert ctl.previous_power == -1200
    power.assert_not_called()


def test_failed_accounting_does_not_block_solar_or_control(caplog):
    fail = Mock(side_effect=ValueError("bad input"))
    outlook = Mock()
    ctl = SimpleNamespace(
        _savings_tracker=SimpleNamespace(sample=fail),
        _weekly_charge_mgr=SimpleNamespace(update_solar_outlook=outlook),
    )
    ChargeDischargeController._refresh_observational_features(ctl, now=NOW)
    ChargeDischargeController._refresh_observational_features(ctl, now=NOW)
    assert outlook.call_count == 2
    assert ctl._observational_errors == {"cost_tracking"}
    assert caplog.text.count("Unable to refresh cost_tracking diagnostics") == 1
    fail.side_effect = None
    ChargeDischargeController._refresh_observational_features(ctl, now=NOW)
    assert not ctl._observational_errors


@pytest.mark.parametrize("status", [{"solar_sufficient": True, "net_solar_kwh": 42}, None])
def test_failed_solar_clears_previous_positive_outlook(status):
    ctl = SimpleNamespace(
        _weekly_charge_mgr=SimpleNamespace(update_solar_outlook=Mock(side_effect=TypeError())),
        _weekly_charge_status=status,
    )
    ChargeDischargeController._refresh_observational_features(ctl, now=NOW)
    assert ctl._weekly_charge_status["solar_sufficient"] is None
    assert ctl._weekly_charge_status["net_solar_kwh"] is None


def test_shutdown_freeze_stops_all_sampling():
    savings, outlook = Mock(), Mock()
    ctl = SimpleNamespace(
        _accumulation_frozen=True, _savings_tracker=SimpleNamespace(sample=savings),
        _weekly_charge_mgr=SimpleNamespace(update_solar_outlook=outlook),
    )
    ChargeDischargeController._refresh_observational_features(ctl, now=NOW)
    savings.assert_not_called()
    outlook.assert_not_called()


@pytest.mark.asyncio
async def test_home_assistant_stop_saves_money_even_if_another_store_fails():
    savings = AsyncMock()
    ctl = SimpleNamespace(
        async_stop_background_tasks=AsyncMock(),
        _consumption_tracker=SimpleNamespace(async_save_all=AsyncMock(side_effect=OSError("disk"))),
        _savings_tracker=SimpleNamespace(async_save=savings),
    )
    await ChargeDischargeController.async_on_homeassistant_stop(ctl)
    assert ctl._accumulation_frozen is True
    savings.assert_awaited_once()
