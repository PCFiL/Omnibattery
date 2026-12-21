"""Initial vacation power, evidence, and real time-slot and SOC hold handoff."""
from datetime import timedelta
from unittest.mock import Mock

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.omnibattery.const import (
    CONFIG_NUMBER_DEFINITIONS, CONF_VACATION_BASELINE_W, DOMAIN, vacation_watts,
)
from custom_components.omnibattery.control.predictive_soc_hold import PredictiveSocHold
from custom_components.omnibattery.control.vacation import (
    HOUSE_VACATION, async_setup_vacation,
)
from custom_components.omnibattery.number import MarstekConfigNumberEntity
from custom_components.omnibattery.tracking.consumption_tracker import ConsumptionTracker
from custom_components.omnibattery.tracking.vacation_profile import VacationProfile
from tests.test_nightly_charge_orchestration import night  # noqa: F401
from tests.test_vacation_mode import _change, house  # noqa: F401


@pytest.fixture
async def setting(house):
    ctl = house.controller
    entry = ctl.config_entry
    house.hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {"controller": ctl}
    definition = next(d for d in CONFIG_NUMBER_DEFINITIONS if d["key"] == CONF_VACATION_BASELINE_W)
    number = MarstekConfigNumberEntity(house.hass, entry, definition)
    number.async_write_ha_state = Mock()
    await async_setup_vacation(ctl)
    return number


def _night(day, kw=0.25, seconds=10800):
    return {"date": day.isoformat(), "energy_kwh": kw * seconds / 3600, "coverage_s": seconds}


@pytest.mark.parametrize("bad", [0, -50, True, 405, 5001, None, "NaN", float("inf")])
async def test_bad_values_are_safe_on_restore_and_rejected_on_write(house, setting, bad):
    assert vacation_watts({CONF_VACATION_BASELINE_W: bad}) == 400
    with pytest.raises(ServiceValidationError):
        await setting.async_set_native_value(bad)
    assert setting.native_value == 400
    assert not house.controller.schedule_control_cycle.called


async def test_default_400_w_house_total_cannot_inherit_99956_wh_occupied_load(house, setting):
    ctl = house.controller
    tracker = ctl._consumption_tracker
    ctl._daily_consumption_history = [(dt_util.now().date() - timedelta(days=1), 99.956)]
    assert tracker.get_avg_daily_consumption() == pytest.approx(99.956)
    original = tracker.consumption_profile.forecast_energy_between
    tracker.consumption_profile.forecast_energy_between = Mock(
        side_effect=AssertionError("vacation must never query the normal forecast")
    )
    assert setting.entity_id == "number.omnibattery_vacation_baseline_w"
    assert setting.native_value == 400
    assert setting.native_unit_of_measurement == "W"
    assert (setting.native_min_value, setting.native_max_value, setting.native_step) == (10, 5000, 10)
    for mode in ["off", "on"]:
        await _change(house, mode)
        attrs = house.switch.extra_state_attributes
        assert attrs["vacation_confidence"] == "initial"
        assert attrs["baseline_source"] == "configured"
        assert attrs["vacation_daily_kwh"] == pytest.approx(9.6)
        assert attrs["measured_night_w"] is None
        assert attrs["baseline_nights_used"] == 0
    assert await tracker.get_dynamic_base_consumption() == pytest.approx(9.6)
    assert tracker.forecast_consumption_for_date(dt_util.now().date()).energy_kwh == pytest.approx(9.6)
    tracker.consumption_profile.forecast_energy_between.assert_not_called()
    tracker.consumption_profile.forecast_energy_between = original
    await _change(house, "off")
    assert tracker.get_avg_daily_consumption() == pytest.approx(99.956)


async def test_config_persists_and_only_invalidates_affected_plans(house, setting):
    ctl = house.controller
    ctl.last_evaluation_soc = 44
    await setting.async_set_native_value(650)
    assert not ctl.schedule_control_cycle.called
    assert ctl.last_evaluation_soc == 44
    assert house.switch.extra_state_attributes["vacation_daily_kwh"] == 15.6
    await _change(house, "on")
    ctl.schedule_control_cycle.reset_mock()
    await setting.async_set_native_value(350)
    assert house.hass.states.get(HOUSE_VACATION).state == "on"
    assert ctl.config_entry.data[CONF_VACATION_BASELINE_W] == 350
    assert ctl._dp_config_dirty_at is None and ctl.last_evaluation_soc is None
    ctl.schedule_control_cycle.assert_called_once()
    await setting.async_set_native_value(350)
    ctl.schedule_control_cycle.assert_called_once()
    restored = ConsumptionTracker(ctl.hass, ctl.config_entry, ctl)
    await restored.load_vacation_state()
    assert restored.get_avg_daily_consumption() == pytest.approx(8.4)
    assert len(ctl._consumption_tracker._vacation_periods) == 1
    assert all(not b.apply_power.called for b in house.batteries)


async def test_progressive_blend_and_learned_intervals_take_priority(house, setting):
    ctl = house.controller
    tracker = ctl._consumption_tracker
    await _change(house, "on")
    day = dt_util.now().date()
    # Median 250 W. The setting is retired in thirds over three distinct nights.
    for i, watts in enumerate((350, 300, 250), start=1):
        tracker._vacation_nights.append(_night(day - timedelta(days=3-i)))
        attrs = house.switch.extra_state_attributes
        assert attrs["baseline_kw"] == pytest.approx(watts / 1000)
        assert attrs["baseline_measured_weight_pct"] == round(100 * i / 3, 1)
        assert attrs["baseline_nights_used"] == i
        assert attrs["vacation_confidence"] == ("learning" if i < 3 else "measured")
    tracker._vacation_nights.append(_night(day, 0.25))
    assert house.switch.extra_state_attributes["baseline_nights_used"] == 3
    # Slider changes after learning cannot override a measured forecast.
    from custom_components.omnibattery.control.vacation import refresh_vacation_plan
    refresh_vacation_plan(ctl)
    ctl.schedule_control_cycle.reset_mock()
    await setting.async_set_native_value(1000)
    assert tracker.get_avg_daily_consumption() == pytest.approx(6)
    assert not ctl.schedule_control_cycle.called


def test_archived_nights_are_deduplicated_and_never_come_from_normal_profile():
    profile = VacationProfile()
    today = dt_util.now().replace(hour=0, minute=0, second=0, microsecond=0)
    start = today - timedelta(days=7) + timedelta(hours=1)
    profile.record(start, start + timedelta(hours=3), 0.25, 0.25)
    restored = VacationProfile()
    restored.load(profile.dump(today.date()), today.date())
    entries = [_night(start.date()), _night(today.date(), 8, 10799),
               _night(today.date() - timedelta(days=400), 8),
               _night(today.date() + timedelta(days=1), 8),
               {"date": "invalid"}, _night(today.date(), float("nan"))]
    base = restored.baseline(today.date(), entries, 400)
    assert base.kw == pytest.approx(0.35)
    assert base.dates == (start.date().isoformat(),)
    assert base.plan_key == restored.baseline(today.date(), [], 400).plan_key
    entries.append(_night(today.date()))
    assert restored.baseline(today.date(), entries, 400).kw == pytest.approx(0.30)


async def _qualify_first_night(house, monkeypatch, measured_kw):
    ctl = house.controller
    tracker = ctl._consumption_tracker
    house.freezer.move_to("2026-11-14T04:00:00+01:00")
    now = dt_util.now()
    tracker._vacation_nights = [_night(now.date(), measured_kw, seconds=10798)]
    tracker._vacation_last_sample_time = now - timedelta(seconds=2)
    tracker._vacation_last_sample_mono = 100
    tracker._vacation_last_power_kw = measured_kw
    monkeypatch.setattr(tracker, "get_adjusted_home_power_kw", lambda: measured_kw)
    monkeypatch.setattr(tracker, "_request_vacation_save", lambda: None)
    monkeypatch.setattr(tracker.consumption_profile, "record_power_sample", Mock())
    from custom_components.omnibattery.tracking import consumption_tracker as module
    monkeypatch.setattr(module, "monotonic", lambda: 102)
    await tracker.accumulate_household_consumption()
    assert tracker.vacation_diagnostics()["valid_nights"] == 1
    generation = ctl._dp_config_generation
    house.freezer.move_to("2026-11-14T04:00:02+01:00")
    monkeypatch.setattr(module, "monotonic", lambda: 104)
    await tracker.accumulate_household_consumption()
    assert ctl._dp_config_generation == generation


@pytest.mark.parametrize("owner", [None, "_tempo_charge_active", "_weekly_grid_active"])
async def test_first_valid_night_replans_once_and_preserves_full_charge(house, setting, monkeypatch, owner):
    ctl = house.controller
    await _change(house, "on")
    battery = house.batteries[1]
    if owner:
        setattr(ctl, owner, True)
    target = 100 if owner else 65
    ctl.grid_charging_active = True
    ctl._phase_predictive_targets = {battery.name: target}
    ctl._predictive_charge_target_soc = {battery: target}
    ctl.last_evaluation_soc = 44
    hold = PredictiveSocHold(ctl, ctl._phase_runtime.channels)
    await hold.async_refresh(dt_util.now())
    assert hold.records["L2"]["target_soc"] == target
    before = ctl._dp_config_generation
    await _qualify_first_night(house, monkeypatch, 0.1)
    assert ctl._dp_config_generation == before + 1
    assert ctl.last_evaluation_soc is None
    assert ctl._consumption_tracker.get_avg_daily_consumption() == pytest.approx(7.2)
    restored = ConsumptionTracker(ctl.hass, ctl.config_entry, ctl)
    await restored.load_vacation_state()
    assert restored.vacation_plan_key() == ctl._vacation_plan_key
    assert restored.get_avg_daily_consumption() == pytest.approx(7.2)
    reload_hold = PredictiveSocHold(ctl, hold.channels)
    await reload_hold.async_refresh(dt_util.now())
    if owner:
        assert reload_hold.records["L2"]["target_soc"] == 100
        assert ctl.grid_charging_active and getattr(ctl, owner)
    else:
        assert not reload_hold.records
        assert not ctl.grid_charging_active
        assert not ctl._phase_predictive_targets
        assert hold.recharge_target("L2", battery, now=dt_util.now()) is None


async def test_revised_vacation_watts_reach_real_slot_planner_without_multiplying_by_three(house, setting):
    ctl = house.controller
    await _change(house, "on")
    for battery in house.batteries:
        battery.data["battery_soc"] = 25.0
    await setting.async_set_native_value(1500)
    await house.tick()
    house.freezer.move_to("2026-11-13T21:06:00+00:00")
    await house.tick()
    assert ctl.grid_charging_active
    assert ctl._phase_runtime.predictive_soc_hold_status
    await setting.async_set_native_value(100)
    house.freezer.move_to("2026-11-13T21:07:00+00:00")
    await house.tick()
    assert ctl._last_decision_data["chronological_source"] == "vacation_baseline"
    assert not ctl.grid_charging_active
    assert not ctl._phase_runtime.predictive_soc_hold_status
    assert not ctl._phase_predictive_targets
    assert ctl._consumption_tracker.get_avg_daily_consumption() == pytest.approx(2.4)
