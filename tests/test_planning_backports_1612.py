"""Configured future capacity and phase-safe planning (#984/#978/#1005)."""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

from custom_components.omnibattery import ChargeDischargeController
from custom_components.omnibattery.const import CHARGE_EFFICIENCY
from custom_components.omnibattery.infra.coordinator import MarstekVenusDataUpdateCoordinator
from custom_components.omnibattery.number import (
    MarstekSoftMaxChargeNumber, MarstekSoftMaxDischargeNumber, MarstekVenusNumber,
)
from custom_components.omnibattery.pricing import PriceSlot, calculations
from custom_components.omnibattery.pricing.engine import PricingManager
from custom_components.omnibattery.pricing.physical_limits import planning_charge_limits
from custom_components.omnibattery.tracking.consumption_profile import ConsumptionForecast
from tests.test_predictive_physical_limits import NOW, phase_manager, _physical_phase_plan


@pytest.mark.parametrize("rooms, energy, expected", [
    ([(4.1, 4.5, 5.12), (1.0, 4.5, 5.12)], 5.1, [4.1, 1.0]),
    ([(4.0, 4.1, 5.12), (1.0, 4.1, 5.12)], 6.0, [4.1, 1.9]),
    ([(0.1, 4.5, 5.12), (0.0, 4.5, 5.12)], 50.0, [4.5, 4.5]),
    ([(0.1, 4.5, 5.12), (0.0, 4.5, 2.56)], 3.1, [2.1, 1.0]),
    ([(0.0, 4.5, 0.0), (0.0, 4.5, 5.12)], 2.0, [0.0, 2.0]),
])
def test_future_room_keeps_uneven_batteries_and_physical_floors(rooms, energy, expected):
    assert calculations.room_after_drain_kwh(rooms, energy) == pytest.approx(expected)


@pytest.mark.parametrize("limited_phase", [0, 1, 2])
@pytest.mark.parametrize("live_limit", [0, 200, 3000])
def test_future_charge_ignores_taper_but_keeps_each_configured_phase_limit(limited_phase, live_limit):
    manager, batteries = phase_manager(p3_load=300)
    ctrl = manager._controller
    ctrl._battery_power_limit = lambda _c, _charging: live_limit
    for battery in batteries:
        battery.effective_max_charge_power = 3000
    batteries[limited_phase].effective_max_charge_power = 500
    slots = [PriceSlot(NOW, NOW + timedelta(hours=1), 0.0)]

    rates, details = planning_charge_limits(ctrl, batteries, now=NOW, slots=slots)

    expected = [2200.0] * 3
    expected[limited_phase] = 500.0
    assert rates == expected
    assert details[batteries[limited_phase].name]["charge_limit_w"] == 500


@pytest.mark.parametrize("limited_phase", [0, 1, 2])
def test_fuse_is_a_local_ceiling_and_never_uses_another_phases_headroom(limited_phase):
    manager, batteries = phase_manager(p3_load=0)
    ctrl = manager._controller
    ctrl._phase_power_limiter = SimpleNamespace(enabled=True)
    ctrl._phase_demand_profile.forecast_hourly_residual_w = lambda: {
        phase: {22: 0.0} for phase in ("L1", "L2", "L3")
    }
    ctrl.config_entry.data[f"phase_{limited_phase + 1}_fuse_size"] = 4
    slots = [PriceSlot(NOW, NOW + timedelta(hours=1), 0.0)]

    rates, _ = planning_charge_limits(ctrl, batteries, now=NOW, slots=slots)

    from custom_components.omnibattery.const import PHASE_NOMINAL_VOLTAGE_V, PHASE_BATTERY_POWER_FACTOR
    expected = [2500.0] * 3
    expected[limited_phase] = 4 * PHASE_NOMINAL_VOLTAGE_V * PHASE_BATTERY_POWER_FACTOR
    assert rates == pytest.approx(expected)


def test_all_phase_targets_survive_taper_and_global_energy_shortfall():
    manager, batteries = phase_manager()
    manager._controller._battery_power_limit = lambda _c, _charging: 200
    plan, slots = _physical_phase_plan(manager, batteries)
    assert plan.allocated_kwh == pytest.approx(2.9)
    assert plan.total_shortfall_kwh == pytest.approx(3.1)
    decision = {}
    manager._bound_phase_time_slot_quota(plan.allocated_kwh, now=NOW, candidates=slots, decision_data=decision)
    assert decision["phase_charge_energy_targets_kwh"] == pytest.approx({"L1": .6, "L2": .6, "L3": 1.7})
    assert decision["phase_charge_energy_requested_kwh"] == pytest.approx({"L1": .6, "L2": .6, "L3": 4.8})


@pytest.mark.parametrize("socs", [(98.0, 100.0), (98.0, 99.0)])
def test_nearly_full_fleet_books_the_future_night_at_configured_power(socs):
    from tests.test_min_soc_floor import _floor_manager

    manager = _floor_manager(*socs)
    ctrl = manager._controller
    ctrl._predictive_min_soc_floor_enabled = False
    ctrl.max_contracted_power = 2500.0
    ctrl.max_charge_capacity = 400.0  # live taper, irrelevant to the future night
    ctrl.planning_charge_capacity = 2500.0
    ctrl.predictive_charging_mode = "dynamic_pricing"
    ctrl._battery_power_limit = lambda _c, _charging: 200
    for battery in ctrl.coordinators:
        battery.effective_max_charge_power = 1250.0
    ctrl._consumption_tracker.forecast_consumption_between = (
        lambda start, end, **_kw: ConsumptionForecast(
            (end - start).total_seconds() / 3600.0, [0.25] * 96, "profile", True,
        )
    )
    manager._solar_timeline_input = lambda now, data, **kw: SimpleNamespace(
        remaining_kwh=0.0, periods=None, temporal_shape=None,
        original_source="remaining_sensor", conversion="none", source="remaining",
    )
    now = datetime(2026, 12, 2, 13, tzinfo=ZoneInfo("Europe/Paris"))
    slots = [PriceSlot(
        now + timedelta(hours=h), now + timedelta(hours=h + 1),
        .079 if 11 <= h < 19 else .116,
    ) for h in range(30)]
    decision = dict(should_charge=True, avg_consumption_kwh=20.0,
                    energy_deficit_kwh=10.0, planned_grid_charge_kwh=10.0,
                    excluded_demand_claim_kwh=0.0)
    plan = manager._build_chronological_plan(
        now=now, slots=slots, decision_data=decision,
        price_ceiling=None, planning_end=now + timedelta(hours=30),
    )
    assert plan is not None
    assert decision["battery_charge_power_w"] == 2500
    assert max(a.planned_battery_kwh for a in plan.allocations) > .4 * CHARGE_EFFICIENCY
    # The 1.6 planner still funds deficits before midnight; importing 2.0's
    # optimizer to remove those dearer slots would change fork policy.
    assert plan.total_shortfall_kwh == pytest.approx(0.0)
    assert any(a.slot.price == .079 for a in plan.allocations)


@pytest.mark.parametrize("cap, expected", [(850, 850), (0, 2400), (3000, 2400)])
def test_three_phase_discharge_projection_honors_system_ceiling(cap, expected):
    batteries = [SimpleNamespace(effective_max_discharge_power=800) for _ in range(3)]
    ctrl = SimpleNamespace(_configured_system_limit=lambda charging: 0 if charging else cap)
    assert PricingManager(SimpleNamespace(), ctrl)._fleet_discharge_limit_w(batteries) == expected
    assert [b.effective_max_discharge_power for b in batteries] == [800] * 3


@pytest.mark.parametrize("blocked", [0, 1, 2])
def test_sale_snapshots_share_only_eligible_budget_without_modifying_phase_settings(blocked):
    batteries = [SimpleNamespace(
        name=f"L{i + 1}", data={"battery_soc": 80.0, "battery_total_energy": 5.12},
        is_available=True, rs485_user_disabled=False, max_soc=100.0,
        effective_max_discharge_power=800,
    ) for i in range(3)]
    ctrl = SimpleNamespace(
        coordinators=batteries,
        _non_responsive=SimpleNamespace(is_excluded=lambda _: False),
        _is_backup_function_active=lambda _: False, _is_manual_slot_owned=lambda _: False,
        get_discharge_blockers=lambda c: ["user"] if c is batteries[blocked] else [],
        _battery_power_limit=lambda _c, _charging: 800,
        _effective_discharge_min_soc=lambda _: (10.0, None),
        _configured_system_limit=lambda charging: 0 if charging else 850,
    )
    snapshots = PricingManager(SimpleNamespace(), ctrl)._curtailment_battery_snapshots()
    assert snapshots[blocked].max_discharge_power_w == 800
    assert not snapshots[blocked].can_discharge
    assert sum(s.max_discharge_power_w for s in snapshots if s.can_discharge) == pytest.approx(850)
    assert all(b.effective_max_discharge_power == 800 for b in batteries)


def _power_number(key, configured=2500, *, soft=False, venus_e=False):
    direction = "charge" if key == "max_charge_power" else "discharge"
    coordinator = object.__new__(MarstekVenusDataUpdateCoordinator)
    coordinator.name = "L2"
    coordinator._config_entry = SimpleNamespace(entry_id="system")
    coordinator._device_max_charge_power = 3000
    coordinator._device_max_discharge_power = 3000
    coordinator._configured_max_charge_power = configured
    coordinator._configured_max_discharge_power = configured
    coordinator._effective_max_charge_power = configured
    coordinator._effective_max_discharge_power = configured
    coordinator.brand = "marstek" if venus_e else "zendure"
    coordinator.battery_version = "v3"
    coordinator.data = {"max_charge_power": 3000, "max_discharge_power": 3000, "inverse_max_power": configured}
    coordinator.write_control = AsyncMock(return_value=True)
    coordinator.persist_battery_config = Mock()
    number_class = (
        MarstekSoftMaxChargeNumber if direction == "charge" else MarstekSoftMaxDischargeNumber
    ) if soft else MarstekVenusNumber
    entity = object.__new__(number_class)
    entity.definition = {"key": key, "max": 3000}
    entity.coordinator = coordinator
    entity._scale = 1.0
    controller = SimpleNamespace(invalidate_predictive_plan=Mock(), manual_mode_enabled=False)
    entity.hass = SimpleNamespace(data={"omnibattery": {"system": {"controller": controller}}})
    entity.async_write_ha_state = Mock()
    return entity, controller


@pytest.mark.parametrize("key", ["max_charge_power", "max_discharge_power", "inverse_max_power"])
@pytest.mark.parametrize("value", [500, 2500])
async def test_register_power_setting_replans_exactly_when_changed(key, value):
    entity, controller = _power_number(key)
    await entity.async_set_native_value(value)
    assert controller.invalidate_predictive_plan.call_count == (0 if value == 2500 else 1)
    entity.coordinator.write_control.assert_awaited_once_with(key, value, do_refresh=True)


@pytest.mark.parametrize("key", ["max_charge_power", "max_discharge_power"])
@pytest.mark.parametrize("value", [500, 2500])
async def test_software_power_setting_also_replans(key, value):
    entity, controller = _power_number(key, soft=True)
    await entity.async_set_native_value(value)
    assert controller.invalidate_predictive_plan.call_count == (0 if value == 2500 else 1)
    entity.coordinator.write_control.assert_not_awaited()


async def test_prewrite_software_alias_does_not_hide_a_max_charge_change():
    entity, controller = _power_number("max_charge_power", venus_e=True)
    await entity.async_set_native_value(500)
    controller.invalidate_predictive_plan.assert_called_once()
    assert entity.coordinator.effective_max_charge_power == 500


def test_configured_device_ceiling_and_system_cap_remain_hard_limits():
    entity, _ = _power_number("max_charge_power", configured=2500)
    battery = entity.coordinator
    battery.device_max_charge_power = 1200
    controller = SimpleNamespace(
        enable_system_power_limits=True, system_max_charge_power=1000,
        system_max_discharge_power=0,
        _battery_power_limit=lambda _c, _charging: 200,
    )
    controller._configured_system_limit = lambda charging: ChargeDischargeController._configured_system_limit(controller, charging)
    assert ChargeDischargeController._effective_system_capacity(controller, [battery], True) == 200
    assert ChargeDischargeController._effective_system_capacity(controller, [battery], True, planning=True) == 1000
    controller.enable_system_power_limits = False
    assert ChargeDischargeController._effective_system_capacity(controller, [battery], True, planning=True) == 1200
