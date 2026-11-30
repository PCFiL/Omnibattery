"""Fork ownership and native MPPT energy semantics for the Zendure backport."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from custom_components.omnibattery import ChargeDischargeController
from custom_components.omnibattery.drivers.base import DELIVERED_AC_POWER_KEY
from custom_components.omnibattery.infra.coordinator import MarstekVenusDataUpdateCoordinator
from custom_components.omnibattery.pricing.daily_timeline import (
    ACTION_DISCHARGE, ACTION_SOLAR_CHARGE,
)


@pytest.mark.parametrize("phase", ["L1", "L2", "L3"])
@pytest.mark.parametrize("blocked_by", [
    None, "no_controller", "shutdown", "unloading", "manual", "ev_pause",
    "rs485_disabled", "battery_manual", "backup", "manual_slot", "starting_manual_slot",
])
def test_poll_maintenance_respects_live_command_ownership(phase, blocked_by):
    controller = SimpleNamespace(
        manual_mode_enabled=blocked_by == "manual",
        ev_charging_pause_enabled=blocked_by == "ev_pause",
        _unloading=blocked_by == "unloading",
        _is_battery_manual_owned=lambda _battery: blocked_by == "battery_manual",
        _is_backup_function_active=lambda _battery: blocked_by == "backup",
        _is_manual_slot_owned=lambda _battery: blocked_by == "manual_slot",
        _is_manual_slot_requested=lambda _battery: blocked_by == "starting_manual_slot",
    )
    battery = SimpleNamespace(
        phase=phase,
        _ev_charging_pause_controller=(None if blocked_by == "no_controller" else controller),
        _is_shutting_down=blocked_by == "shutdown",
        rs485_user_disabled=blocked_by == "rs485_disabled",
    )
    allowed = MarstekVenusDataUpdateCoordinator._automatic_maintenance_allowed
    assert allowed(battery) is (blocked_by is None)
    # The callback is live, rather than a permission cached at construction.
    controller.ev_charging_pause_enabled = True
    assert allowed(battery) is False


@pytest.mark.parametrize("phase", ["L1", "L2", "L3"])
@pytest.mark.parametrize("cell_power,ac_power,expected_action", [
    (600.0, -200.0, ACTION_SOLAR_CHARGE),
    (-200.0, -1000.0, ACTION_DISCHARGE),
])
def test_mix_pro_timeline_uses_native_cells_not_ac_or_cells_plus_pv(
    phase, cell_power, ac_power, expected_action,
):
    battery = SimpleNamespace(
        name=f"mix_pro_{phase}", brand="zendure", is_available=True,
        # This legacy Marstek-only topology flag must not hide MIX PRO MPPT.
        dc_pv_connected=False,
        capabilities=SimpleNamespace(has_mppt_pv=True, has_solar_telemetry=False),
        data={
            "battery_power": cell_power, DELIVERED_AC_POWER_KEY: ac_power,
            "mppt1_power": 800.0, "mppt2_power": 0.0,
            "mppt3_power": 0.0, "mppt4_power": 0.0,
        },
    )
    controller = SimpleNamespace(
        coordinators=[battery], _consumption_tracker=None,
        grid_charging_active=False, previous_sensor=0.0,
        predictive_charging_enabled=False, charge_delay_enabled=False,
        previous_power=0.0, _daily_operation_mode=lambda: "normal",
        _daily_operation_float=ChargeDischargeController._daily_operation_float,
        _coordinator_delivered_power=ChargeDischargeController._coordinator_delivered_power,
        _is_battery_manual_owned=lambda _battery: False,
        _daily_operation_delay_active=lambda: False,
        _charge_delay_unlocked=False, _charge_delay_status={"state": "Disabled"},
    )
    decision = ChargeDischargeController._daily_operation_runtime_decision(
        controller, datetime(2026, 11, 30, 12, tzinfo=timezone.utc), sample_duration_s=60,
    )
    assert decision["charge_power_w"] == max(0, cell_power)
    assert decision["discharge_power_w"] == max(0, -cell_power)
    assert decision["action_mask"] == expected_action
