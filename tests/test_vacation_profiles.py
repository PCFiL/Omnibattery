"""Vacation demand, slot boundaries, sensor gaps and real phase minimums."""
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from homeassistant.util import dt as dt_util

from custom_components.omnibattery.tracking.consumption_tracker import ConsumptionTracker
from custom_components.omnibattery.tracking.vacation_profile import VacationProfile
from tests.test_phase_demand_profile import _profile_with_days
from tests.test_phase_morning_reserve import _decision, _l2_manager

PARIS = ZoneInfo("Europe/Paris")
TODAY = datetime(2026, 12, 21, tzinfo=PARIS)


def test_quarter_hour_learning_coverage_partial_range_and_retention():
    profile = VacationProfile()
    for i in [120, 10, 4]:
        d = TODAY - timedelta(days=i)
        profile.record(d, d + timedelta(minutes=15), 0.6, 0.6)
        profile.record(d + timedelta(minutes=15), d + timedelta(minutes=25), 6, 6)
    # A partial day in progress should not affect a previous day's estimate.
    profile.record(TODAY, TODAY + timedelta(minutes=15), 12, 12)
    restored = VacationProfile()
    restored.load(profile.dump(TODAY.date()) + [{"date": "invalid"}], TODAY.date())
    result = restored.forecast(
        TODAY.date(), TODAY + timedelta(minutes=5), TODAY + timedelta(minutes=30),
        0.2, "vacation_night_median",
    )
    assert result.coverage_ratio == pytest.approx(1 / 96)
    assert result.energy_kwh == pytest.approx(0.6 / 6 + 0.2 / 4)
    assert result.intervals_kwh[:2] == pytest.approx([0.15, 0.05])
    assert result.source == "vacation_baseline"
    assert restored.dump((TODAY + timedelta(days=366)).date()) == []


@pytest.mark.parametrize("month, day, hours", [(3, 29, 23), (10, 25, 25)])
def test_vacation_uses_physical_duration_across_clock_changes(month, day, hours):
    profile = VacationProfile()
    start = datetime(2026, month, day, tzinfo=PARIS)
    result = profile.forecast(start.date(), start, start + timedelta(days=1), 0.4, "default")
    assert result.energy_kwh == pytest.approx(0.4 * hours)


def test_vacation_shape_is_bounded_and_uses_recent_complete_days():
    profile = VacationProfile()
    for idx in range(40, 0, -1):
        day = TODAY - timedelta(days=idx)
        profile.record(day, day + timedelta(hours=24), idx, idx)
    assert len(profile.days) == 28
    start = TODAY + timedelta(hours=23)
    result = profile.forecast(TODAY.date(), start, start + timedelta(hours=2), 0.1, "default")
    assert result.mature and result.source == "vacation_profile"
    assert result.energy_kwh == pytest.approx(8.0)


def test_actual_planner_does_not_import_occupied_l2_minimum_while_away():
    now = datetime(2026, 11, 27, 23, 30, tzinfo=PARIS)
    manager = _l2_manager()
    ctl = manager._controller
    profile = _profile_with_days(demand=(0, 5.76, 0))
    ctl._phase_runtime.by_phase = profile.controller._phase_runtime.by_phase
    ctl._phase_runtime.active_batteries = set(ctl._phase_runtime.by_phase)
    ctl._phase_demand_profile = profile
    profile.controller = ctl

    def minimum():
        result = manager._apply_time_slot_chronological_plan(_decision(now), now=now)
        return result.get("phase_daytime_minimum_kwh", {}).get("L2")

    assert minimum() == pytest.approx(5.76)
    ctl.vacation_mode_enabled = True
    profile.vacation_days = _profile_with_days(days=2, demand=(0, 0.8, 0)).days
    assert minimum() is None
    assert 12 not in profile.forecast_hourly_residual_w()["L2"]
    profile.vacation_days = _profile_with_days(demand=(0, 0.8, 0)).days
    assert minimum() == pytest.approx(0.8)
    assert profile.forecast_hourly_residual_w()["L2"][12] == pytest.approx(50)
    ctl.vacation_mode_enabled = False
    assert minimum() == pytest.approx(5.76)
    assert profile.forecast_hourly_residual_w()["L2"][12] == pytest.approx(360)


@pytest.mark.parametrize("ev", [(True, False), (False, True)])
async def test_profile_does_not_bridge_ev_or_missing_samples(ev):
    tracker = ConsumptionTracker.__new__(ConsumptionTracker)
    ctrl = tracker._controller = SimpleNamespace(
        vacation_mode_enabled=True,
        _external_loads=SimpleNamespace(check_ev_charger_state=lambda: ev),
    )
    tracker._consumption_profile = SimpleNamespace(record_power_sample=lambda *a, **k: None)
    tracker.get_adjusted_home_power_kw = lambda: 10
    tracker._vacation_last_sample_time = dt_util.now()
    tracker._vacation_last_sample_mono = 0
    tracker._vacation_last_power_kw = 1
    await tracker.accumulate_household_consumption()
    assert tracker._vacation_last_sample_time is None
    assert not tracker.vacation_profile.days
    assert ctrl.vacation_mode_enabled
    tracker._request_vacation_save = lambda: None
    tracker._record_vacation_night_sample(1, TODAY, 5)
    tracker._record_vacation_night_sample(1, TODAY + timedelta(minutes=10), 605)
    assert not tracker.vacation_profile.days
    tracker._record_vacation_night_sample(1, TODAY + timedelta(minutes=11), 665)
    assert tracker.vacation_profile.days[TODAY.date()].energy_kwh[0] == pytest.approx(1/60)
