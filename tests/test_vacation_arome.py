"""Controller-level checks of the vacation morning reserve with dated AROME."""
from datetime import timedelta

import pytest
from homeassistant.util import dt as dt_util

from custom_components.omnibattery.const import CHARGE_EFFICIENCY
from custom_components.omnibattery.control.vacation import async_setup_vacation
from custom_components.omnibattery.diagnostics import _predictive_charging_info
from custom_components.omnibattery.tracking.phase_demand_profile import PhaseDemandProfile
from tests.test_nightly_charge_orchestration import night  # noqa: F401
from tests.test_vacation_mode import _change, house  # noqa: F401


def _arome(house, kw, start_hour=10):
    ctl = house.controller
    prefix = "sensor.garage_arome_solar_forecast_energie_"
    ctl.solar_forecast_sensor = prefix + "aujourd_hui"
    ctl.config_entry.data["solar_forecast_sensor"] = ctl.solar_forecast_sensor
    now = dt_util.now()
    for offset, suffix in enumerate(["aujourd_hui", "demain"]):
        day = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=offset)
        periods = [
            {"period_start": (day + timedelta(minutes=i * 15)).isoformat(),
             "pv_estimate": kw if start_hour <= i // 4 < 16 else 0}
            for i in range(96)
        ]
        house.hass.states.async_set(prefix + suffix, str(kw * (16 - start_hour)), {
            "unit_of_measurement": "kWh", "detailedForecast15": periods, "complete": True,
        })


async def _start(house, socs, kw, start_hour=10):
    ctl = house.controller
    await async_setup_vacation(ctl)
    await _change(house, "on")
    for battery, soc in zip(house.batteries, socs):
        battery.data.update(battery_soc=soc, battery_total_energy=8.0)
    _arome(house, kw, start_hour)
    await house.tick()
    house.freezer.move_to("2026-11-13T21:06:00+00:00")
    await house.tick()
    return ctl._last_decision_data


@pytest.mark.parametrize("low", range(3))
@pytest.mark.parametrize("soc", [9, 10])
@pytest.mark.parametrize("kw,start_hour", [(0, 10), (0.5, 10), (5, 10), (5, 12)])
async def test_first_night_uses_dated_solar_and_only_charges_the_empty_phase(
    house, low, soc, kw, start_hour,
):
    # Two charged 8 kWh batteries cover the full *aggregate* demand, even
    # without any PV. The third cannot use those batteries during HP.
    socs = [85, 85, 85]
    socs[low] = soc
    decision = await _start(house, socs, kw, start_hour)
    ctl = house.controller
    assert decision["aggregate_should_charge"] is False
    assert decision["phase_daytime_minimum_source"] == "vacation_phase_timeline"
    assert decision["time_slot_next_day_solar_kwh"] == pytest.approx((16 - start_hour) * kw)
    # 400 W total, plus any evening deficit not met by stored daytime PV.
    if kw == 0:
        need = 0.4 * 16 / 3
    else:
        evening = max(0, 0.4 * 6 - (kw - 0.4) * (16 - start_hour) * CHARGE_EFFICIENCY)
        need = (0.4 * (start_hour - 6) + evening) / 3
    assert decision["vacation_phase_reserve_kwh"] == {
        phase: round(need, 3) for phase in ("L1", "L2", "L3")
    }
    assert decision["active_slot_energy_target_kwh"] == pytest.approx(
        need + (10 - soc) * 0.08, abs=0.00051,
    )
    battery = house.batteries[low]
    assert ctl._phase_predictive_targets == pytest.approx({battery.name: 10 + need / 0.08})
    for i, unit in enumerate(house.batteries):
        assert any(call.args[0] > 0 for call in unit.apply_power.await_args_list) is (i == low)


async def test_enough_local_energy_avoids_a_needless_charge(house):
    decision = await _start(house, (85, 85, 30), 5)
    assert decision["active_slot_energy_target_kwh"] == 0
    assert not house.controller.grid_charging_active
    assert not house.controller._phase_predictive_targets


async def test_all_three_phases_can_charge_and_export_their_actual_plan(house):
    decision = await _start(house, (10, 10, 9), 0)
    ctl = house.controller
    info = _predictive_charging_info(ctl, house.batteries)
    assert info["decision"]["vacation_phase_reserve_kwh"] == {
        "L1": 2.133, "L2": 2.133, "L3": 2.133,
    }
    assert info["decision"]["phase_daytime_minimum_kwh"] == {
        "MIX1": 2.133, "MIX2": 2.133, "MIX3": 2.213,
    }
    assert "solar_forecast_periods" not in info["decision"]
    for unit in house.batteries:
        assert any(call.args[0] > 0 for call in unit.apply_power.await_args_list)
        assert ctl._phase_predictive_targets[unit.name] >= 36.66
        assert info["decision"]["phase_charge_energy_targets_kwh"][unit.name] == round(
            decision["phase_charge_energy_targets_kwh"][unit.name], 3
        )


async def test_evening_without_tomorrow_curve_replans_after_midnight(house):
    await _start(house, (85, 85, 10), 5)
    ctl = house.controller
    house.hass.states.async_remove("sensor.garage_arome_solar_forecast_energie_demain")
    house.freezer.move_to("2026-11-13T21:40:00+00:00")
    await house.tick()
    assert "vacation_phase_reserve_kwh" not in ctl._last_decision_data
    house.freezer.move_to("2026-11-14T01:06:00+00:00")
    _arome(house, 0)
    await house.tick()
    assert ctl._last_decision_data["phase_daytime_minimum_source"] == "vacation_phase_timeline"
    assert ctl._phase_predictive_targets["MIX3"] == pytest.approx(10 + 0.4 * 16 / 3 / 0.08)


async def test_solar_revision_after_midnight_increases_l3_and_releases_at_six(house):
    ctl = house.controller
    await _start(house, (85, 85, 10), 5)
    first = ctl._phase_predictive_targets["MIX3"]
    house.freezer.move_to("2026-11-14T01:06:00+00:00")  # 02:06 Paris
    _arome(house, 0)
    await house.tick()
    assert ctl._phase_predictive_targets["MIX3"] > first
    assert ctl._phase_predictive_targets["MIX3"] == pytest.approx(10 + 0.4 * 16 / 3 / 0.08)
    assert ctl._last_decision_data["phase_daytime_deadline"] == "2026-11-14T06:00:00"
    assert ctl._phase_runtime.predictive_soc_hold_status["L3"]["target_soc"] > first
    house.freezer.move_to("2026-11-14T05:00:00+00:00")
    for unit in house.batteries:
        unit.apply_power.reset_mock()
    await house.tick()
    assert not ctl.grid_charging_active
    assert not ctl._phase_runtime.predictive_soc_hold_status
    assert not any(
        call.args[0] > 0 for unit in house.batteries for call in unit.apply_power.await_args_list
    )


async def test_occupied_history_cannot_weight_the_vacation_split(house):
    ctl = house.controller
    profile = ctl._phase_demand_profile
    day = dt_util.utcnow().replace(hour=0, minute=0)
    for i in range(1, 4):
        start = day - timedelta(days=i)
        profile._integrate(start, start + timedelta(hours=4), {"L1": 500, "L2": 1, "L3": 1})
    await _start(house, (85, 85, 10), 5)
    assert profile.vacation_shares_by_hour()[6] == pytest.approx((1/3,) * 3)
    for i in range(1, 4):
        start = day - timedelta(days=i)
        profile._integrate(start, start + timedelta(hours=4), {"L1": 50, "L2": 50, "L3": 300})
        assert profile.vacation_shares_by_hour()[6][2] == pytest.approx(
            (1 - i/3) / 3 + i/3 * .75
        )
    house.freezer.move_to("2026-11-13T21:40:00+00:00")
    await house.tick()
    # With PV from 10:00, L3 needs four hours of 300 W at dawn.
    assert ctl._last_decision_data["phase_daytime_minimum_kwh"]["MIX3"] == pytest.approx(1.2)
    assert ctl._phase_predictive_targets["MIX3"] == pytest.approx(25)


async def test_gross_daytime_split_respects_exports_gaps_ev_and_reload(house, monkeypatch):
    ctl, hass = house.controller, house.hass
    ctl.solar_production_sensor = "sensor.solar"
    await async_setup_vacation(ctl)
    await _change(house, "on")
    profile = ctl._phase_demand_profile
    monkeypatch.setattr(ctl, "_coordinator_delivered_power", lambda b: 200 if b.name == "MIX2" else 0)

    async def observe():
        # PV = 500 W/phase, L2 also charging at 200 W. Gross is 100/200/700 W.
        for sensor, watts in {"l1": -400, "l2": -100, "l3": 200, "solar": 1500}.items():
            hass.states.async_set(f"sensor.{sensor}", str(watts), {"unit_of_measurement": "W"},
                                  force_update=True)
        await profile.record()

    for i in range(3):
        at = dt_util.now().replace(hour=12, minute=0, second=0, microsecond=0)
        if i:
            at += timedelta(days=1)
        for k in range(17):
            house.freezer.move_to((at + timedelta(minutes=k * 3)).isoformat())
            await observe()
    assert profile.vacation_shares_by_hour()[12] == pytest.approx((0.1, 0.2, 0.7))
    assert profile.vacation_shares_by_hour()[11] == pytest.approx((1/3,) * 3)
    key = at.date().isoformat()
    assert profile.vacation_days[key]["L1"]["energy"][12] == 0
    seconds = profile.vacation_load_days[key]["L3"]["seconds"][12]
    ctl.ev_charging_pause_enabled = True
    house.freezer.move_to((at + timedelta(minutes=49)).isoformat())
    await observe()
    assert profile.vacation_load_days[key]["L3"]["seconds"][12] == seconds
    await profile.async_save()
    restored = PhaseDemandProfile(hass, ctl.config_entry, ctl)
    await restored.async_load()
    assert restored.vacation_shares_by_hour()[12] == pytest.approx((0.1, 0.2, 0.7))
    await _change(house, "off")
    assert restored.vacation_shares_by_hour() == {}
