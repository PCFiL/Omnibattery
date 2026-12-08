"""Small dated forecast revisions replan safely through overnight HC."""
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from custom_components.omnibattery.pricing.engine import PricingManager
from custom_components.omnibattery.solar_forecast import SolarForecastInput, SolarForecastPeriod


PARIS = ZoneInfo("Europe/Paris")
NOW = datetime(2026, 12, 8, 7, tzinfo=PARIS)


def _periods(day, hours):
    return tuple(SolarForecastPeriod(
        day.replace(hour=hour, minute=0, second=0, microsecond=0),
        day.replace(hour=hour, minute=0, second=0, microsecond=0) + timedelta(hours=1),
        energy,
    ) for hour, energy in hours.items())


def _manager(reference, current, *, last_at=None):
    ctrl = SimpleNamespace(
        _dp_last_eval_solar_periods=reference,
        _dp_solar_forecast_reeval_at=last_at,
        # A legacy scalar rule would fire; dated data has precedence.
        _dp_last_eval_solar_remaining_kwh=20.0,
        _dp_last_eval_solar_produced_kwh=0.0,
        _dp_solar_forecast_reeval_count=4,
    )
    hass = SimpleNamespace(config=SimpleNamespace(time_zone="Europe/Paris"))
    manager = PricingManager(hass, ctrl)
    manager._read_remaining_solar_input = lambda **_kw: SimpleNamespace(periods=current)
    manager._read_remaining_solar_reading = lambda _now: 2.0
    manager._read_solar_produced_today_kwh = lambda _now: 1.0
    return manager


@pytest.mark.parametrize("day_offset", [0, 1])
@pytest.mark.parametrize("change, triggered", [(0.001, False), (.099, False), (.1, True), (.101, True), (-.16, True)])
def test_small_changes_of_either_day_are_detected(day_offset, change, triggered):
    day = NOW + timedelta(days=day_offset)
    reference = _periods(day, {12: 3.0})
    current = _periods(day, {12: 3.0 + change})
    assert _manager(reference, current)._is_solar_forecast_reeval(NOW) is triggered


def test_solar_shift_between_hours_counts_even_with_the_same_daily_total():
    reference = _periods(NOW, {10: 2.0, 15: 2.0})
    current = _periods(NOW, {10: 1.5, 15: 2.5})
    manager = _manager(reference, current)
    assert manager._solar_forecast_period_revision_kwh(NOW) == pytest.approx(1.0)
    assert manager._is_solar_forecast_reeval(NOW)


def test_production_errors_and_elapsed_hours_do_not_invent_a_provider_revision():
    reference = _periods(NOW, {5: 1.0, 12: 3.0})
    current = _periods(NOW, {5: .1, 12: 3.001})
    assert not _manager(reference, current)._is_solar_forecast_reeval(NOW)


@pytest.mark.parametrize("hour, minute", [(22, 30), (23, 15), (0, 1), (0, 5), (5, 59)])
def test_dated_arome_change_can_replan_through_the_whole_hc_window(hour, minute):
    now = NOW.replace(hour=hour, minute=minute)
    forecast_day = now + timedelta(days=1) if hour >= 22 else now
    reference = _periods(forecast_day, {12: 3.0})
    current = _periods(forecast_day, {12: 2.8})
    assert _manager(reference, current)._is_solar_forecast_reeval(now)


@pytest.mark.parametrize("elapsed, expected", [(0, False), (10, False), (29, False), (30, True), (45, True)])
def test_dated_revisions_respect_thirty_minute_cooldown(elapsed, expected):
    manager = _manager(
        _periods(NOW, {12: 3.0}), _periods(NOW, {12: 2.8}),
        last_at=NOW - timedelta(minutes=elapsed),
    )
    assert manager._is_solar_forecast_reeval(NOW) is expected


def test_successful_plan_rearms_against_its_dated_input_and_unavailable_keeps_it():
    old = _periods(NOW, {12: 3.0})
    current = _periods(NOW, {12: 2.8})
    manager = _manager(old, current)
    assert manager._is_solar_forecast_reeval(NOW)
    manager._controller._last_decision_data = {"solar_forecast_periods": current}
    manager._refresh_solar_forecast_reference(NOW)
    assert not manager._is_solar_forecast_reeval(NOW)
    manager._controller._last_decision_data = {}
    manager._controller.solar_forecast_periods = ()
    manager._read_remaining_solar_reading = lambda _now: None
    manager._refresh_solar_forecast_reference(NOW)
    assert manager._controller._dp_last_eval_solar_periods == current


def test_whole_sensor_unavailable_is_unknown_not_zero():
    manager = _manager(_periods(NOW, {12: 3.0}), ())
    manager._read_remaining_solar_reading = lambda _now: None
    assert not manager._is_solar_forecast_reeval(NOW)


def test_missing_tomorrow_curve_is_unknown_and_its_recovery_replans_once():
    today = _periods(NOW, {12: 3.0})
    tomorrow = _periods(NOW + timedelta(days=1), {12: 3.0})
    manager = _manager(today + tomorrow, today)
    assert not manager._is_solar_forecast_reeval(NOW)
    # A periodic evaluation may use the available today-only reading. When
    # tomorrow recovers it supplies new information, and must be planned.
    manager._controller._dp_last_eval_solar_periods = today
    manager._read_remaining_solar_input = lambda **_kw: SimpleNamespace(periods=today + tomorrow)
    assert manager._is_solar_forecast_reeval(NOW)
    manager._controller._last_decision_data = {"solar_forecast_periods": today + tomorrow}
    manager._refresh_solar_forecast_reference(NOW)
    assert not manager._is_solar_forecast_reeval(NOW)


def test_an_explicit_zero_tomorrow_is_a_real_revision():
    today = _periods(NOW, {12: 3.0})
    before = today + _periods(NOW + timedelta(days=1), {12: 3.0})
    after = today + _periods(NOW + timedelta(days=1), {12: 0.0})
    assert _manager(before, after)._is_solar_forecast_reeval(NOW)


def test_new_zero_coverage_is_information_but_no_curve_still_is_not_zero():
    today = _periods(NOW, {12: 3.0})
    known_zero = _periods(NOW + timedelta(days=1), {12: 0.0})
    assert _manager(today, today + known_zero)._is_solar_forecast_reeval(NOW)
    assert not _manager(today, ())._is_solar_forecast_reeval(NOW)


def test_midnight_rollover_reuses_tomorrow_and_drops_yesterday_without_a_revision():
    today = _periods(NOW, {12: 3.0})
    tomorrow = _periods(NOW + timedelta(days=1), {12: 3.0})
    next_midnight = (NOW + timedelta(days=1)).replace(hour=0, minute=1)
    manager = _manager(today + tomorrow, tomorrow)
    assert not manager._is_solar_forecast_reeval(next_midnight)
    manager._read_remaining_solar_input = lambda **_kw: SimpleNamespace(
        periods=_periods(NOW + timedelta(days=1), {12: 2.8}),
    )
    assert manager._is_solar_forecast_reeval(next_midnight)


@pytest.mark.parametrize("now", [
    datetime(2027, 3, 28, 1, 30, tzinfo=PARIS),
    datetime(2027, 10, 31, 1, 30, tzinfo=PARIS),
])
def test_dst_days_compare_absolute_instants_and_keep_next_day_revision(now):
    next_day = now + timedelta(days=1)
    before = _periods(next_day, {12: 3.0})
    after = _periods(next_day, {12: 2.8})
    manager = _manager(before, after)
    assert manager._solar_forecast_period_revision_kwh(now) == pytest.approx(.2)


def test_actual_arome_today_and_tomorrow_sensors_rearm_after_a_nighttime_revision():
    from tests.test_arome_forecast_adapter import FakeStates, sensor, period

    # The AROME adapter dates its curves from HA's actual configured civil day.
    now = datetime.now(PARIS).replace(hour=23, minute=15, second=0, microsecond=0)
    tomorrow = now + timedelta(days=1)
    prefix = "sensor.garage_arome_solar_forecast_energie_"
    today_id, tomorrow_id = prefix + "aujourd_hui", prefix + "demain"
    mapping = {
        today_id: sensor(1.0, [period(now.date().isoformat(), 12, 0, 4.0)]),
        tomorrow_id: sensor(1.0, [period(tomorrow.date().isoformat(), 12, 0, 4.0)]),
    }
    hass = SimpleNamespace(config=SimpleNamespace(time_zone="Europe/Paris"), states=FakeStates(mapping))
    ctrl = SimpleNamespace(config_entry=SimpleNamespace(data={"solar_forecast_sensor": today_id}),
                           _dp_solar_forecast_reeval_at=None)
    manager = PricingManager(hass, ctrl)

    def remember():
        reading = manager._read_remaining_solar_input(now=now)
        assert reading is not None
        ctrl._last_decision_data = {"solar_forecast_periods": reading.periods}
        manager._refresh_solar_forecast_reference(now)

    remember()
    assert not manager._is_solar_forecast_reeval(now)
    mapping[tomorrow_id] = sensor(.84, [period(tomorrow.date().isoformat(), 12, 0, 3.36)])
    assert manager._is_solar_forecast_reeval(now)
    remember()
    assert not manager._is_solar_forecast_reeval(now)


@pytest.mark.parametrize("initially_active", [False, True])
async def test_time_slot_handler_replans_small_tomorrow_revision_with_cooldown(initially_active):
    from tests.test_time_slot_overnight_regressions import handler_manager

    now = [datetime(2026, 11, 13, 23, 0)]
    manager = handler_manager(now)
    ctrl = manager._controller
    # Restore the real shared forecast predicate and reference writer; this
    # test isolates only the expensive forecast-balance calculation and I/O.
    del manager._is_solar_forecast_reeval
    del manager._refresh_solar_forecast_reference
    forecast_day = now[0].replace(tzinfo=PARIS) + timedelta(days=1)
    current = [_periods(forecast_day, {12: 3.0})]
    decision_active = [initially_active]
    manager._read_remaining_solar_input = lambda **_kw: SolarForecastInput(
        0.0, "arome", periods=current[0], conversion="dated_periods",
    )

    async def evaluate():
        return {"should_charge": decision_active[0], "solar_forecast_periods": current[0]}

    manager._current_horizon_grid_charging_decision.side_effect = evaluate
    await manager.handle_time_slot_predictive_charging()
    assert manager._current_horizon_grid_charging_decision.await_count == 1
    assert ctrl._dp_last_eval_solar_periods == current[0]

    now[0] += timedelta(minutes=1)
    current[0] = _periods(forecast_day, {12: 2.84})
    decision_active[0] = True
    await manager.handle_time_slot_predictive_charging()
    assert manager._current_horizon_grid_charging_decision.await_count == 2
    assert ctrl.grid_charging_active
    assert ctrl._last_decision_data["time_slot_reevaluation_reason"] == "arome_remaining_revised"

    now[0] += timedelta(minutes=10)
    current[0] = _periods(forecast_day, {12: 2.68})
    await manager.handle_time_slot_predictive_charging()
    assert manager._current_horizon_grid_charging_decision.await_count == 2
    # Live handling continues during the debounce; no regulator is paused.
    assert ctrl._handle_predictive_grid_charging.await_count == (3 if initially_active else 2)

    now[0] += timedelta(minutes=20)
    await manager.handle_time_slot_predictive_charging()
    assert manager._current_horizon_grid_charging_decision.await_count == 3
    assert ctrl._dp_last_eval_solar_periods == current[0]
