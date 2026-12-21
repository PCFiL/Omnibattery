"""House vacation switch through real HA state events, controller and storage."""
from datetime import timedelta
from unittest.mock import Mock

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.omnibattery.control.predictive_soc_hold import PredictiveSocHold
from custom_components.omnibattery.control.vacation import (
    HOUSE_VACATION, async_setup_vacation,
)
from custom_components.omnibattery.switch import VacationModeSwitch
from custom_components.omnibattery.tracking.consumption_tracker import ConsumptionTracker
from custom_components.omnibattery.tracking.phase_demand_profile import PhaseDemandProfile
from tests.test_nightly_charge_orchestration import night  # noqa: F401


@pytest.fixture
async def house(night, monkeypatch):
    ctl, hass = night.controller, night.hass
    entry = ctl.config_entry
    cleanups = []
    entry.async_on_unload = cleanups.append
    monkeypatch.setattr(hass.config_entries, "async_update_entry",
                        lambda e, *, data: setattr(e, "data", data))
    ctl.schedule_control_cycle = Mock()
    ctl._phase_demand_profile = PhaseDemandProfile(hass, entry, ctl)
    ctl._consumption_tracker = ConsumptionTracker(hass, entry, ctl)
    await ctl._consumption_tracker.load_vacation_state()
    night.switch = VacationModeSwitch(hass, entry, ctl)
    night.switch.async_write_ha_state = Mock()
    await night.switch.async_added_to_hass()
    night.cleanups = cleanups
    yield night
    for cleanup in cleanups:
        cleanup()
    await night.switch.async_internal_will_remove_from_hass()


async def _change(house, value):
    house.hass.states.async_set(HOUSE_VACATION, value)
    await house.hass.async_block_till_done()


async def test_helper_initial_state_unavailable_recovery_and_unload(house):
    ctl = house.controller
    await _change(house, "on")
    await async_setup_vacation(ctl)
    assert house.switch.is_on and ctl.config_entry.data["vacation_mode_enabled"]
    assert ctl._consumption_tracker._vacation_periods[-1]["end"] is None
    assert ctl.schedule_control_cycle.call_count == 0
    for state in ("unknown", "unavailable", "on"):
        await _change(house, state)
        assert house.switch.is_on
    assert len(ctl._consumption_tracker._vacation_periods) == 1
    assert ctl.schedule_control_cycle.call_count == 0
    with pytest.raises(HomeAssistantError, match=HOUSE_VACATION):
        await house.switch.async_turn_off()
    assert house.hass.states.get(HOUSE_VACATION).state == "on"
    await _change(house, "off")
    assert not house.switch.is_on and not ctl.config_entry.data["vacation_mode_enabled"]
    assert ctl._consumption_tracker._vacation_periods[-1]["end"] is not None
    assert ctl.schedule_control_cycle.call_count == 1
    assert house.switch.async_write_ha_state.called
    house.cleanups.pop()()
    await _change(house, "on")
    assert not house.switch.is_on


async def test_missing_helper_keeps_native_switch_and_late_helper_takes_over(house):
    ctl = house.controller
    await async_setup_vacation(ctl)
    await house.switch.async_turn_on()
    assert house.switch.is_on and house.hass.states.get(HOUSE_VACATION) is None
    await house.switch.async_turn_off()
    await _change(house, "on")
    assert house.switch.is_on
    await _change(house, "unavailable")
    with pytest.raises(HomeAssistantError):
        await house.switch.async_turn_off()
    assert house.switch.is_on


async def test_rapid_changes_while_control_busy_do_not_replay_obsolete_event(house):
    ctl = house.controller
    await async_setup_vacation(ctl)
    async with ctl._control_lock:
        house.hass.states.async_set(HOUSE_VACATION, "on")
        house.hass.states.async_set(HOUSE_VACATION, "off")
    await house.hass.async_block_till_done()
    assert not house.switch.is_on
    assert not ctl._consumption_tracker._vacation_periods


@pytest.mark.parametrize("owner", ["_tempo_charge_active", "_weekly_grid_active"])
async def test_helper_preserves_mandatory_full_charge(house, owner):
    ctl, battery = house.controller, house.batteries[0]
    await async_setup_vacation(ctl)
    setattr(ctl, owner, True)
    ctl.grid_charging_active = True
    ctl._phase_predictive_targets = {battery.name: 100.0}
    hold = PredictiveSocHold(ctl, ctl._phase_runtime.channels)
    await hold.async_refresh(dt_util.now())
    await _change(house, "on")
    assert ctl.grid_charging_active and ctl._phase_predictive_targets[battery.name] == 100
    ctl.grid_charging_active = False
    await hold.async_refresh(dt_util.now())
    assert hold.records["L1"]["target_soc"] == 100
    assert getattr(ctl, owner)


async def test_transition_replans_and_retires_only_old_profile_reserves_even_on_reload(house):
    ctl, battery = house.controller, house.batteries[1]
    await async_setup_vacation(ctl)
    for mode, target in [("on", 71.0), ("off", 30.0)]:
        ctl._phase_demand_profile._previous = (dt_util.utcnow(), {})
        ctl.last_evaluation_soc = 50
        ctl._active_time_slot_quota_kwh = 4
        ctl.grid_charging_active = True
        ctl._phase_predictive_targets = {battery.name: target}
        ctl._predictive_charge_target_soc = {battery: target}
        hold = PredictiveSocHold(ctl, ctl._phase_runtime.channels)
        ctl._phase_runtime._predictive_soc_hold = hold
        await hold.async_refresh(dt_util.now())
        assert hold.recharge_target("L2", battery, now=dt_util.now()) == target
        await _change(house, mode)
        assert ctl._phase_demand_profile._previous is None
        assert ctl._phase_predictive_targets == {}
        assert ctl._predictive_charge_target_soc is None and not ctl.grid_charging_active
        assert ctl._active_time_slot_quota_kwh is None
        assert ctl.last_evaluation_soc is None and ctl._dp_config_dirty_at is None
        assert hold.recharge_target("L2", battery, now=dt_util.now()) is None
        assert hold.discharge_limit("L2", battery, 800, now=dt_util.now()) == 800
        restored = PredictiveSocHold(ctl, hold.channels)
        await restored.async_refresh(dt_util.now())
        assert restored.records == {}
        assert not battery.apply_power.called


async def test_separate_phase_observations_persist_and_skip_ev(house):
    ctl = house.controller
    await async_setup_vacation(ctl)
    profile = ctl._phase_demand_profile
    normal = {p: 900 for p in ("L1", "L2", "L3")}
    away = {"L1": 100, "L2": 200, "L3": 300}
    start = dt_util.utcnow()
    profile._integrate(start, start + timedelta(minutes=10), normal)
    await _change(house, "on")
    profile._integrate(start + timedelta(minutes=10), start + timedelta(minutes=20), away)
    profile._previous = (start, away)
    ctl.ev_charging_pause_enabled = True
    await profile.record()
    assert profile._previous is None
    await profile.async_save()
    restored = PhaseDemandProfile(ctl.hass, ctl.config_entry, ctl)
    await restored.async_load()
    key = dt_util.now().date().isoformat()
    assert restored._active_days[key]["L2"]["energy"][22] == pytest.approx(0.2 / 6)
    await _change(house, "off")
    assert restored._active_days[key]["L2"]["energy"][22] == pytest.approx(0.9 / 6)


async def test_new_stay_reuses_away_observations_but_never_normal_days(house):
    ctl = house.controller
    await async_setup_vacation(ctl)
    await _change(house, "on")
    tracker = ctl._consumption_tracker
    midnight = dt_util.now().replace(hour=0, minute=0)
    for past in range(1, 4):
        day = midnight - timedelta(days=past)
        tracker.vacation_profile.record(day, day + timedelta(days=1), 0.25, 0.25)
    await _change(house, "off")
    await _change(house, "on")
    restored = ConsumptionTracker(ctl.hass, ctl.config_entry, ctl)
    await restored.load_vacation_state()
    assert restored.vacation_diagnostics()["baseline_source"] == "prior_vacation_nights"
    assert restored.get_avg_daily_consumption() == pytest.approx(6)
    assert restored.forecast_consumption_for_date(midnight.date()).source == "vacation_profile"
    assert restored._vacation_nights == []


async def test_real_time_slot_and_phase_writer_follow_profile_within_same_night(house):
    ctl = house.controller
    await async_setup_vacation(ctl)
    tracker = ctl._consumption_tracker
    midnight = dt_util.now().replace(hour=0, minute=0)
    ctl._daily_consumption_history = [
        ((midnight - timedelta(days=i)).date(), 24.0) for i in range(1, 8)
    ]
    for past in range(3, 0, -1):
        day = midnight - timedelta(days=past)
        tracker.vacation_profile.record(day, day + timedelta(days=1), 0.1, 0.1)
    for battery in house.batteries:
        battery.data["battery_soc"] = 25.0
    await house.tick()
    house.freezer.move_to("2026-11-13T21:06:00+00:00")
    await house.tick()
    assert ctl.grid_charging_active
    await _change(house, "on")
    house.freezer.move_to("2026-11-13T21:07:00+00:00")
    await house.tick()
    assert ctl._last_decision_data["chronological_source"] == "vacation_profile"
    assert not ctl.grid_charging_active
    assert not ctl._phase_runtime.predictive_soc_hold_status
    assert not ctl._phase_predictive_targets
    await _change(house, "off")
    house.freezer.move_to("2026-11-13T21:08:00+00:00")
    await house.tick()
    assert ctl.grid_charging_active
    assert ctl._last_decision_data["chronological_source"] != "vacation_profile"


async def test_old_phase_store_drops_only_ambiguous_mixed_days(house):
    ctl = house.controller
    profile = ctl._phase_demand_profile
    yesterday = dt_util.now().date() - timedelta(days=1)
    normal = yesterday - timedelta(days=1)
    await profile.store.async_save({
        "version": 1, "signature": profile._signature(),
        "days": {yesterday.isoformat(): profile._new_day(),
                 normal.isoformat(): profile._new_day(), "bad-date": {}},
    })
    await ctl._consumption_tracker.async_exclude_dates(yesterday, yesterday)
    await profile.async_load()
    assert list(profile.days) == [normal.isoformat()]
    assert not profile.vacation_days


async def test_return_closes_trip_even_with_later_manual_exclusion(house):
    ctl = house.controller
    tracker = ctl._consumption_tracker
    await async_setup_vacation(ctl)
    await _change(house, "on")
    yesterday = dt_util.now().date() - timedelta(days=1)
    await tracker.async_exclude_dates(yesterday, yesterday)
    await _change(house, "off")
    assert len(tracker._vacation_periods) == 2
    assert all(p["end"] for p in tracker._vacation_periods)
