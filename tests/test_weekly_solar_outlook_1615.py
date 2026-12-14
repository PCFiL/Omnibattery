"""Weekly solar evidence follows the fork's window without controlling power."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

from custom_components.omnibattery.control.weekly_full_charge import WeeklyFullChargeManager
from custom_components.omnibattery.tracking.consumption_profile import ConsumptionForecast


PARIS = ZoneInfo("Europe/Paris")
START = datetime(2026, 12, 13, 22, 30, tzinfo=PARIS)
END = datetime(2026, 12, 14, 6, 0, tzinfo=PARIS)
SOURCE = "sensor.roof_solar_remaining"


def _periods(start, end, kw=0):
    periods = []
    cursor, finish = start.timestamp(), end.timestamp()
    while cursor < finish:
        following = min(cursor + 900, finish)
        periods.append({
            "start": datetime.fromtimestamp(cursor, tz=PARIS).isoformat(),
            "end": datetime.fromtimestamp(following, tz=PARIS).isoformat(),
            "energy_kwh": kw * (following - cursor) / 3600,
        })
        cursor = following
    return periods


def _forecast(model, *, kw=0, start=START, end=END, periods=None, scalar=None):
    periods = _periods(start, end, kw) if periods is None else periods
    if scalar is None:
        scalar = sum(period["energy_kwh"] for period in periods)
    model.states[SOURCE] = SimpleNamespace(
        state=str(scalar),
        attributes={"unit_of_measurement": "kWh", "periods": periods},
    )


def _poll_soc(model, now):
    for battery in model.batteries:
        battery._key_update_times.update({
            key: now for key in battery.data
            if key == "battery_soc" or key.startswith("battery_soc_pack_")
        })


@pytest.fixture
def model():
    states = {}
    batteries = [SimpleNamespace(
        name=f"Battery {phase}",
        data={"battery_soc": 80.0, "battery_total_energy": 5.0},
        battery_manual_mode_enabled=False,
        is_available=True,
        rs485_user_disabled=False,
        _key_update_times={"battery_soc": START},
        set_charge_cutoff=AsyncMock(),
        apply_power=AsyncMock(),
    ) for phase in ("L1", "L2", "L3")]
    demand = ConsumptionForecast(1.0, [], "profile", True, coverage_ratio=1.0)
    controller = SimpleNamespace(
        hass=SimpleNamespace(
            states=SimpleNamespace(get=states.get),
            config=SimpleNamespace(time_zone="Europe/Paris"),
        ),
        config_entry=SimpleNamespace(data={
            "weekly_full_charge_start": "22:30",
            "weekly_full_charge_end": "06:00",
            "solar_forecast_remaining_sensor": SOURCE,
            "phase_pd_channels": [
                {"phase": phase, "battery": battery.name, "enabled": True}
                for phase, battery in zip(("L1", "L2", "L3"), batteries)
            ],
        }),
        coordinators=batteries,
        weekly_full_charge_enabled=True,
        weekly_full_charge_day="sun",
        weekly_full_charge_complete=False,
        weekly_full_charge_registers_written=True,
        _weekly_active_cycle_date=START.date(),
        _weekly_charge_needs_restore=False,
        _weekly_charge_saved_max_soc={battery.name: 90 for battery in batteries},
        _weekly_charge_status={"state": "Charging to 100%", "completion_reason": "kept"},
        _force_full_charge=False,
        ev_charging_pause_enabled=False,
        manual_mode_enabled=False,
        _solar_t_start=None,
        _charge_delay_unlocked=False,
        _consumption_tracker=SimpleNamespace(
            forecast_consumption_between=Mock(return_value=demand),
            estimate_t_end=Mock(side_effect=TypeError("solar start is unknown")),
        ),
        _is_battery_manual_owned=lambda battery: battery.battery_manual_mode_enabled,
        _is_manual_slot_requested=lambda _battery: False,
        _is_backup_function_active=lambda _battery: False,
        _set_battery_power=AsyncMock(),
        set_charge_block=Mock(),
        remove_charge_block=Mock(),
        set_setpoint_override=Mock(),
    )
    manager = WeeklyFullChargeManager.__new__(WeeklyFullChargeManager)
    manager._controller = controller
    manager._hass = controller.hass
    manager._hold_state = {batteries[0].name: {"soc_at_full": 100, "recharging": True}}
    manager._bms_cutoff_counts = {}
    manager._store = SimpleNamespace(async_save=AsyncMock())
    manager.is_active = Mock(side_effect=AssertionError("diagnostics must not tick the owner"))
    manager.charge_requested = Mock(side_effect=AssertionError("diagnostics must not change hold hysteresis"))
    manager.is_battery_full = Mock(side_effect=AssertionError("diagnostics must not prepare a BMS retry"))
    result = SimpleNamespace(
        manager=manager, controller=controller, states=states,
        batteries=batteries, demand=demand,
    )
    _forecast(result)
    return result


def test_zero_dated_night_is_insufficient_without_using_tomorrows_daylight(model):
    later_sun = _periods(END, END + timedelta(hours=12), kw=20)
    _forecast(model, periods=_periods(START, END) + later_sun, scalar=240)

    result = model.manager.update_solar_outlook(now=START)

    assert result["state"] == "insufficient"
    assert result["solar_sufficient"] is False
    assert result["global_solar_sufficient"] is False
    assert result["energy_needed_kwh"] == 3
    assert result["solar_kwh"] == 0
    assert result["window_end"] == END.isoformat()
    assert result["forecast_coverage"] == "complete"
    model.controller._consumption_tracker.forecast_consumption_between.assert_called_once_with(
        START, END, fallback="legacy_daily",
    )
    model.controller._consumption_tracker.estimate_t_end.assert_not_called()


def test_global_surplus_does_not_invent_sun_for_an_independent_phase(model):
    _forecast(model, kw=2)
    model.batteries[0].data["battery_soc"] = 20
    model.batteries[1].data["battery_soc"] = 100

    result = model.manager.update_solar_outlook(now=START)

    assert result["state"] == "estimate"
    assert result["global_solar_sufficient"] is True
    assert result["solar_sufficient"] is None
    assert result["reason"] == "phase_solar_distribution_unknown"
    assert result["phases"]["L1"]["energy_needed_kwh"] == 4
    assert result["phases"]["L2"]["energy_needed_kwh"] == 0
    assert result["phases"]["L2"]["solar_sufficient"] is True
    assert result["phases"]["L3"]["energy_needed_kwh"] == 1
    assert all(phase["solar_kwh"] is None for phase in result["phases"].values())
    assert result["phases"]["L1"]["solar_sufficient"] is None


def test_mature_household_demand_can_demonstrate_an_energy_shortfall(model):
    _forecast(model, kw=1)
    model.demand.energy_kwh = 6

    result = model.manager.update_solar_outlook(now=START)

    assert result["solar_kwh"] == 7.5
    assert result["net_solar_kwh"] == 1.5
    assert result["solar_sufficient"] is False
    assert result["reason"] == "solar_energy_below_total_need"


@pytest.mark.parametrize("failure", ["missing", "invalid", "exception", "immature"])
def test_consumption_uncertainty_never_becomes_a_sufficient_charge_promise(model, failure):
    _forecast(model, kw=2)
    if failure == "missing":
        model.controller._consumption_tracker = None
    elif failure == "invalid":
        model.demand.energy_kwh = float("nan")
    elif failure == "exception":
        model.controller._consumption_tracker.forecast_consumption_between.side_effect = RuntimeError("profile unavailable")
    else:
        model.demand.mature = False
        model.demand.energy_kwh = 20

    result = model.manager.update_solar_outlook(now=START)

    assert result["solar_sufficient"] is None
    assert result["state"] == "unknown"
    json.dumps(result, allow_nan=False)


def test_dated_zero_is_decisive_even_without_a_consumption_profile(model):
    model.controller._consumption_tracker = None

    result = model.manager.update_solar_outlook(now=START)

    assert result["solar_sufficient"] is False
    assert result["net_solar_kwh"] is None


@pytest.mark.parametrize("bad_forecast", ["unavailable", "unknown", "NaN", "-1", "missing", "scalar", "gap", "yesterday"])
def test_missing_or_incomplete_solar_clears_an_older_verdict(model, bad_forecast):
    assert model.manager.update_solar_outlook(now=START)["solar_sufficient"] is False
    if bad_forecast == "missing":
        model.states.clear()
    elif bad_forecast == "scalar":
        _forecast(model, periods=[], scalar=50)
    elif bad_forecast == "gap":
        _forecast(model, periods=_periods(START, END)[1:], scalar=50)
    elif bad_forecast == "yesterday":
        _forecast(model, start=START - timedelta(days=1), end=END - timedelta(days=1), kw=3)
    else:
        model.states[SOURCE].state = bad_forecast

    result = model.manager.update_solar_outlook(now=START)

    assert result["solar_sufficient"] is None
    assert result["global_solar_sufficient"] is None
    assert result["solar_kwh"] is None
    assert result["net_solar_kwh"] is None
    assert model.controller._weekly_charge_status["solar_sufficient"] is None


def test_curve_revision_is_seen_even_when_the_daily_scalar_does_not_change(model):
    _forecast(model, kw=2, scalar=15)
    first = model.manager.update_solar_outlook(now=START)
    assert first["global_solar_sufficient"] is True
    _forecast(model, kw=0, scalar=15)

    revised = model.manager.update_solar_outlook(now=START)

    assert revised["solar_sufficient"] is False
    assert revised["solar_kwh"] == 0


@pytest.mark.parametrize("instant,active", [
    (START - timedelta(seconds=1), False),
    (START, True),
    (START + timedelta(hours=2), True),
    (END - timedelta(seconds=1), True),
    (END, False),
])
def test_exact_window_edges_and_midnight_keep_the_sunday_cycle(model, instant, active):
    _poll_soc(model, instant)
    result = model.manager.update_solar_outlook(now=instant)

    assert (result["state"] != "inactive") is active
    if active:
        assert result["window_start"] == START.isoformat()
        assert result["window_end"] == END.isoformat()
    else:
        assert result["solar_sufficient"] is None
        assert result["net_solar_kwh"] is None
    assert model.controller._weekly_active_cycle_date == START.date()


@pytest.mark.parametrize("start,end,hours", [
    (datetime(2026, 3, 28, 22, 30, tzinfo=PARIS), datetime(2026, 3, 29, 6, tzinfo=PARIS), 6.5),
    (datetime(2026, 10, 24, 22, 30, tzinfo=PARIS), datetime(2026, 10, 25, 6, tzinfo=PARIS), 8.5),
])
def test_dst_window_uses_actual_dated_elapsed_energy(model, start, end, hours):
    model.controller.weekly_full_charge_day = "sat"
    _forecast(model, start=start, end=end, kw=1)
    _poll_soc(model, start)

    result = model.manager.update_solar_outlook(now=start)

    assert result["solar_kwh"] == hours
    assert result["window_start"] == start.isoformat()
    assert result["window_end"] == end.isoformat()
    assert result["forecast_coverage"] == "complete"


@pytest.mark.parametrize("pause,reason", [
    ("ev_charging_pause_enabled", "ev_pause"),
    ("manual_mode_enabled", "manual_mode"),
])
def test_absolute_pause_invalidates_the_verdict_without_advancing_control(model, pause, reason):
    model.manager.update_solar_outlook(now=START)
    setattr(model.controller, pause, True)

    result = model.manager.update_solar_outlook(now=START)

    assert result["state"] == "paused"
    assert result["reason"] == reason
    assert result["solar_sufficient"] is None
    assert result["net_solar_kwh"] is None
    model.controller._set_battery_power.assert_not_called()


@pytest.mark.parametrize("owner", ["manual", "slot", "backup", "rs485"])
def test_other_owners_are_excluded_individually_without_giving_them_a_solar_budget(model, owner):
    first = model.batteries[0]
    if owner == "manual":
        first.battery_manual_mode_enabled = True
    elif owner == "slot":
        model.controller._is_manual_slot_requested = lambda battery: battery is first
    elif owner == "backup":
        model.controller._is_backup_function_active = lambda battery: battery is first
    else:
        first.rs485_user_disabled = True

    result = model.manager.update_solar_outlook(now=START)

    assert result["excluded_batteries"] == [first.name]
    assert result["energy_needed_kwh"] == 2
    assert set(result["phases"]) == {"L2", "L3"}
    assert first.name not in result["batteries"]


def test_all_manual_is_inactive_and_restores_no_stale_outlook(model):
    for battery in model.batteries:
        battery.battery_manual_mode_enabled = True

    result = model.manager.update_solar_outlook(now=START)

    assert result["state"] == "inactive"
    assert result["reason"] == "no_automatic_battery"
    assert result["solar_sufficient"] is None


@pytest.mark.parametrize("field,value", [
    ("battery_soc", None), ("battery_soc", float("nan")),
    ("battery_soc", 101), ("battery_soc", -1),
    ("battery_total_energy", None), ("battery_total_energy", 0),
    ("battery_total_energy", float("inf")),
])
def test_unknown_battery_gap_does_not_disappear_from_the_fleet(model, field, value):
    model.batteries[0].data[field] = value

    result = model.manager.update_solar_outlook(now=START)

    assert result["reason"] == "battery_data_unavailable"
    assert result["solar_sufficient"] is None
    assert result["energy_needed_kwh"] is None
    json.dumps(result, allow_nan=False)


def test_offline_battery_is_unknown_instead_of_silently_removed(model):
    model.batteries[0].is_available = False

    result = model.manager.update_solar_outlook(now=START)

    assert model.batteries[0].name in result["batteries"]
    assert result["reason"] == "battery_data_unavailable"


@pytest.mark.parametrize("stamp", [None, "missing", "untracked", 123456.0, START - timedelta(seconds=66), START + timedelta(seconds=1)])
def test_cached_full_soc_without_recent_real_read_is_not_reported_full(model, stamp):
    for battery in model.batteries:
        battery.data["battery_soc"] = 100
    if stamp == "untracked":
        del model.batteries[0]._key_update_times
    elif stamp == "missing":
        model.batteries[0]._key_update_times.clear()
    else:
        model.batteries[0]._key_update_times["battery_soc"] = stamp

    result = model.manager.update_solar_outlook(now=START)

    assert result["solar_sufficient"] is None
    assert result["reason"] == "battery_data_unavailable"
    assert result["batteries"][model.batteries[0].name]["soc_fresh"] is False


def test_capacity_is_slow_metadata_not_subject_to_the_soc_freshness_deadline(model):
    for battery in model.batteries:
        battery._key_update_times["battery_soc"] = START - timedelta(seconds=65)
        battery._key_update_times["battery_total_energy"] = START - timedelta(days=30)
        battery.data["battery_soc"] = 100

    result = model.manager.update_solar_outlook(now=START)

    assert result["solar_sufficient"] is True
    assert result["energy_needed_kwh"] == 0


def test_a_stale_pack_cannot_confirm_full_even_when_aggregate_is_fresh(model):
    for battery in model.batteries:
        battery.data["battery_soc"] = 100
    model.batteries[0].data.update(battery_soc_pack_1=100, battery_soc_pack_2=100)
    _poll_soc(model, START)
    model.batteries[0]._key_update_times["battery_soc_pack_2"] = START - timedelta(minutes=5)

    result = model.manager.update_solar_outlook(now=START)

    assert result["solar_sufficient"] is None
    assert result["reason"] == "battery_data_unavailable"


def test_current_full_soc_is_evidence_without_promising_future_maintenance(model):
    model.states.clear()
    model.controller.weekly_full_charge_complete = True
    for battery in model.batteries:
        battery.data["battery_soc"] = 100

    result = model.manager.update_solar_outlook(now=START)

    assert result["state"] == "already_full"
    assert result["solar_sufficient"] is True
    assert result["energy_needed_kwh"] == 0
    assert result["solar_kwh"] is None
    assert model.controller.weekly_full_charge_complete is True
    assert model.controller._weekly_charge_needs_restore is False
    model.batteries[1].data["battery_soc"] = 98
    dropped = model.manager.update_solar_outlook(now=START)
    assert dropped["solar_sufficient"] is None
    assert dropped["energy_needed_kwh"] == 0.1


def test_aggregate_full_does_not_claim_a_partly_empty_coupled_pack_is_full(model):
    for battery in model.batteries:
        battery.data["battery_soc"] = 100
    model.batteries[0].data.update(battery_soc_pack_1=100, battery_soc_pack_2=50)
    _poll_soc(model, START)

    result = model.manager.update_solar_outlook(now=START)

    assert result["solar_sufficient"] is None
    assert result["reason"] == "battery_data_unavailable"


def test_diagnostic_never_changes_weekly_holds_hc_blocks_or_power(model):
    ctrl, manager = model.controller, model.manager
    ctrl._global_charge_blockers = {"time_slot_charge": {"reason": "outside_hc"}}
    flags = {key: deepcopy(getattr(ctrl, key)) for key in (
        "_weekly_active_cycle_date", "_weekly_charge_needs_restore",
        "_weekly_charge_saved_max_soc", "weekly_full_charge_complete",
        "weekly_full_charge_registers_written", "_charge_delay_unlocked",
        "_global_charge_blockers",
    )}
    holds = deepcopy(manager._hold_state)

    result = manager.update_solar_outlook(now=START)
    result["phases"]["L1"]["energy_needed_kwh"] = 999

    assert all(getattr(ctrl, key) == value for key, value in flags.items())
    assert manager._hold_state == holds
    assert ctrl._weekly_charge_status["state"] == "Charging to 100%"
    assert ctrl._weekly_charge_status["completion_reason"] == "kept"
    assert ctrl._weekly_charge_status["solar_outlook"]["phases"]["L1"]["energy_needed_kwh"] == 1
    for method in (manager.is_active, manager.charge_requested, manager.is_battery_full,
                   ctrl._set_battery_power, ctrl.set_charge_block,
                   ctrl.remove_charge_block, ctrl.set_setpoint_override,
                   manager._store.async_save):
        method.assert_not_called()
    for battery in model.batteries:
        battery.set_charge_cutoff.assert_not_called()
        battery.apply_power.assert_not_called()


@pytest.mark.parametrize("change,reason", [
    ({"weekly_full_charge_start": "broken"}, "invalid_weekly_window"),
    ({"weekly_full_charge_end": "22:30"}, "invalid_weekly_window"),
])
def test_invalid_schedule_is_diagnostic_only(model, change, reason):
    model.controller.config_entry.data.update(change)

    result = model.manager.update_solar_outlook(now=START)

    assert result["reason"] == reason
    assert result["solar_sufficient"] is None


def test_disabled_and_one_shot_outside_a_window_have_no_invented_deadline(model):
    model.controller.weekly_full_charge_enabled = False
    assert model.manager.update_solar_outlook(now=START)["reason"] == "feature_disabled"
    model.controller.weekly_full_charge_enabled = True
    model.controller._force_full_charge = True

    result = model.manager.update_solar_outlook(now=END)

    assert result["reason"] == "one_shot_without_scheduled_deadline"
    assert result["window_end"] is None
    assert result["solar_sufficient"] is None


def test_lightweight_controller_needs_no_runtime_attributes():
    manager = WeeklyFullChargeManager.__new__(WeeklyFullChargeManager)
    manager._controller = SimpleNamespace()

    result = manager.update_solar_outlook(now=START)

    assert result["state"] == "inactive"
    assert manager._controller._weekly_charge_status["solar_sufficient"] is None


def test_real_arome_today_and_tomorrow_curves_respect_window_and_date_rollover(model, freezer):
    freezer.move_to(START)
    prefix = "sensor.roof_arome_solar_forecast"
    today_id = prefix + "_energie_aujourd_hui"
    tomorrow_id = prefix + "_energie_demain"
    model.controller.config_entry.data.pop("solar_forecast_remaining_sensor")
    model.controller.config_entry.data["solar_forecast_sensor"] = today_id

    def day_sensor(day):
        midnight = datetime.combine(day, datetime.min.time(), tzinfo=PARIS)
        periods = _periods(midnight, midnight + timedelta(days=1))
        return SimpleNamespace(state="100", attributes={
            "unit_of_measurement": "kWh", "complete": True,
            "detailedForecast15": [{
                "period_start": item["start"],
                "pv_estimate": 20 if 8 <= datetime.fromisoformat(item["start"]).hour < 16 else 0,
            } for item in periods],
        })

    model.states[today_id] = day_sensor(START.date())
    model.states[tomorrow_id] = day_sensor(END.date())
    result = model.manager.update_solar_outlook(now=START)
    assert result["solar_kwh"] == 0
    assert result["solar_sufficient"] is False

    after_midnight = datetime(2026, 12, 14, 0, 5, tzinfo=PARIS)
    freezer.move_to(after_midnight)
    _poll_soc(model, after_midnight)
    stale = model.manager.update_solar_outlook(now=after_midnight)
    assert stale["solar_sufficient"] is None
    assert stale["solar_kwh"] is None
    model.states[today_id] = day_sensor(after_midnight.date())
    model.states[tomorrow_id] = day_sensor(after_midnight.date() + timedelta(days=1))
    refreshed = model.manager.update_solar_outlook(now=after_midnight)
    assert refreshed["solar_sufficient"] is False
    assert refreshed["window_start"] == START.isoformat()
