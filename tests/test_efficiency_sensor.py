"""Regression coverage for calculated round-trip efficiency."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.omnibattery.energy import measured_battery_efficiency
from custom_components.omnibattery.sensors.calculated_sensors import (
    MarstekVenusEfficiencySensor,
)


def _lifetime_efficiency_sensor(
    charge_kwh: float,
    discharge_kwh: float,
    *,
    daily_charge_kwh: float | None = None,
    daily_discharge_kwh: float | None = None,
    backup_discharge_kwh: float | None = None,
):
    """Build the non-MPPT sensor path without a live HA coordinator."""
    sensor = object.__new__(MarstekVenusEfficiencySensor)
    sensor._integrate_mode = False
    data = {
        "total_charging_energy": charge_kwh,
        "total_discharging_energy": discharge_kwh,
    }
    if daily_charge_kwh is not None:
        data["total_daily_charging_energy"] = daily_charge_kwh
    if daily_discharge_kwh is not None:
        data["total_daily_discharging_energy"] = daily_discharge_kwh
    if backup_discharge_kwh is not None:
        data["backup_discharging_energy"] = backup_discharge_kwh
        data["effective_total_discharging_energy"] = (
            discharge_kwh + backup_discharge_kwh
        )
    sensor.coordinator = SimpleNamespace(
        data=data,
        capabilities=SimpleNamespace(has_daily_energy_counters=False),
    )
    sensor._dependency_keys = {
        "charge": "total_charging_energy",
        "discharge": "total_discharging_energy",
    }
    return sensor


def test_lifetime_counter_efficiency_is_capped_at_physical_maximum():
    """Independent Anker counter baselines must not surface 300% efficiency."""
    sensor = _lifetime_efficiency_sensor(charge_kwh=10.0, discharge_kwh=30.0)

    assert sensor.native_value == 100.0


def test_lifetime_counter_efficiency_preserves_valid_ratio():
    sensor = _lifetime_efficiency_sensor(charge_kwh=10.0, discharge_kwh=9.2)

    assert sensor.native_value == pytest.approx(92.0)


def test_daily_counters_do_not_override_lifetime_efficiency():
    """Efficiency consistently uses lifetime totals even when daily data exists."""
    sensor = _lifetime_efficiency_sensor(
        charge_kwh=10.0,
        discharge_kwh=9.2,
        daily_charge_kwh=3.9,
        daily_discharge_kwh=3.7,
    )

    assert sensor.native_value == pytest.approx(92.0)


def test_backup_discharge_is_included_in_lifetime_efficiency():
    sensor = _lifetime_efficiency_sensor(
        charge_kwh=10.0,
        discharge_kwh=8.4,
        backup_discharge_kwh=0.8,
    )

    assert sensor.native_value == pytest.approx(92.0)


def test_dual_plane_sampling_falls_back_to_the_measured_ac_port():
    """Issue #467: a PV driver without an ``ac_power`` register still measures
    its own AC port, so the dual-plane legs must sample from that instead of
    leaving efficiency unknown forever."""
    sensor = object.__new__(MarstekVenusEfficiencySensor)
    sensor._integrate_mode = True
    sensor._mppt_keys = ["mppt1_power", "mppt2_power", "mppt3_power", "mppt4_power"]
    sensor._charge_ac_kwh = sensor._charge_dc_kwh = 0.0
    sensor._discharge_ac_kwh = sensor._discharge_dc_kwh = 0.0
    sensor.coordinator = SimpleNamespace(
        data={
            "battery_power": -500.0,      # discharging the cells
            "ac_delivered_power": -450.0,  # battery_power convention: delivering
            "solar_power": 0.0,
        },
        capabilities=SimpleNamespace(has_mppt_pv=False),
    )

    sensor._last_mono = None
    sensor._accumulate()          # seeds the timer
    sensor._last_mono -= 360.0    # pretend six minutes passed
    sensor._accumulate()

    assert sensor._discharge_dc_kwh == pytest.approx(0.05, abs=1e-3)
    assert sensor._discharge_ac_kwh == pytest.approx(0.045, abs=1e-3)
    assert sensor.native_value is None  # too little energy to trust the ratio
    for _ in range(23):
        sensor._last_mono -= 360.0
        sensor._accumulate()
    assert sensor.native_value == pytest.approx(81.0, abs=0.5)


def _dual_plane_efficiency_sensor():
    sensor = object.__new__(MarstekVenusEfficiencySensor)
    sensor._integrate_mode = True
    sensor._charge_ac_kwh, sensor._charge_dc_kwh = 2.0, 1.8
    sensor._discharge_ac_kwh, sensor._discharge_dc_kwh = 1.84, 2.0
    sensor.coordinator = SimpleNamespace(
        capabilities=SimpleNamespace(
            has_mppt_pv=True, independent_power_planes=True
        ),
        efficiency_sensor=sensor,
    )
    return sensor


@pytest.mark.parametrize("direction", ["charge", "discharge"])
@pytest.mark.parametrize(
    "out_kwh, in_kwh",
    [
        (0.0003, 0.0000328),  # #1020: a few Wh yielded a 914% leg
        (0.9999, 1.2),       # a plausible ratio still needs a full kWh
        (2.0, 1.9),          # more energy out than in
        (float("nan"), 2.0),
        (float("inf"), float("inf")),
        (1.0, float("inf")),
    ],
)
def test_untrustworthy_leg_uses_only_the_other_leg_for_display(
    direction, out_kwh, in_kwh
):
    sensor = _dual_plane_efficiency_sensor()
    if direction == "charge":
        sensor._charge_dc_kwh, sensor._charge_ac_kwh = out_kwh, in_kwh
        expected_other_efficiency = 0.92
    else:
        sensor._discharge_ac_kwh, sensor._discharge_dc_kwh = out_kwh, in_kwh
        expected_other_efficiency = 0.9

    assert sensor.extra_state_attributes[f"{direction}_efficiency"] is None
    assert sensor.native_value == pytest.approx(
        expected_other_efficiency ** 2 * 100, abs=0.01
    )
    # Arbitrage needs both measured legs; a display estimate is insufficient.
    assert measured_battery_efficiency(sensor.coordinator) is None


def test_dual_plane_efficiency_is_unknown_until_one_leg_is_trustworthy():
    sensor = _dual_plane_efficiency_sensor()
    sensor._charge_ac_kwh, sensor._charge_dc_kwh = 0.0000328, 0.0003
    sensor._discharge_ac_kwh, sensor._discharge_dc_kwh = 0.6, 0.7

    assert sensor.native_value is None
    assert sensor.extra_state_attributes["charge_efficiency"] is None
    assert sensor.extra_state_attributes["discharge_efficiency"] is None


@pytest.mark.parametrize("direction", ["charge", "discharge"])
def test_one_kwh_at_the_output_makes_a_physical_leg_eligible(direction):
    sensor = _dual_plane_efficiency_sensor()
    if direction == "charge":
        sensor._charge_dc_kwh, sensor._charge_ac_kwh = 1.0, 1.0
        expected_round_trip = 92.0
    else:
        sensor._discharge_ac_kwh, sensor._discharge_dc_kwh = 1.0, 1.0
        expected_round_trip = 90.0

    assert sensor.extra_state_attributes[f"{direction}_efficiency"] == 100.0
    assert sensor.native_value == expected_round_trip


def test_both_trustworthy_legs_feed_measured_round_trip_efficiency():
    sensor = _dual_plane_efficiency_sensor()

    assert sensor.extra_state_attributes["charge_efficiency"] == 90.0
    assert sensor.extra_state_attributes["discharge_efficiency"] == 92.0
    assert sensor.native_value == pytest.approx(82.8)
    assert measured_battery_efficiency(sensor.coordinator) == pytest.approx(0.828)
