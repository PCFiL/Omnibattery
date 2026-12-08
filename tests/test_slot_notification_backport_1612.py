"""#955: accurate slot energy and notification lifecycle through every exit."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.util import dt as dt_util

from custom_components.omnibattery.pricing import notifications
from custom_components.omnibattery.pricing.engine import PricingManager
from tests.test_pricing_notifications import _decision, _schedule
from tests.test_nightly_charge_orchestration import night  # noqa: F401


@pytest.mark.parametrize("target,until_end,expected", [
    (0.102, False, "Charging 0.10 kWh in this slot"),
    (0.102, True, "Charging at max 2500W"),
    (0.0, False, "Charging at max 2500W"),
    (None, False, "Charging at max 2500W"),
])
def test_slot_start_reports_fixed_energy_only(target, until_end, expected):
    schedule = _schedule([0.10, 0.12])
    slot = schedule.selected_slots[0]
    schedule.slot_energy_targets_kwh = {slot: target}
    schedule.slot_charge_to_end = {slot} if until_end else set()
    title, message = notifications.format_slot_start_notification(
        slot, schedule, unit="€/kWh", max_contracted_power=5000, peak_limit=2500,
    )
    assert title == "Predictive Charging STARTED (0.1000 €/kWh)"
    assert expected in message
    assert "Next slot:" in message
    if target and not until_end:
        assert "2500W" not in message


@pytest.fixture
def manager():
    schedule = _schedule([0.10, 0.12])
    schedule.slot_energy_targets_kwh = {schedule.selected_slots[0]: 0.1}
    controller = SimpleNamespace(
        predictive_charging_enabled=True,
        predictive_charging_notifications_enabled=True,
        predictive_charging_overridden=False,
        predictive_charging_mode="dynamic_pricing",
        manual_mode_enabled=False,
        ev_charging_pause_enabled=False,
        _current_price_slot_active=True,
        _dynamic_pricing_schedule=schedule,
        max_price_threshold=None, discharge_price_threshold=None,
        _dp_arbitrage_ceiling=None,
        max_contracted_power=5000, max_charge_capacity=3000,
        coordinators=[],
    )
    hass = SimpleNamespace(services=SimpleNamespace(async_call=AsyncMock()))
    mgr = PricingManager(hass, controller)
    mgr._get_price_unit = lambda: "€/kWh"
    return mgr


async def _show_started(manager):
    await manager._send_dynamic_pricing_notification(
        _decision(), manager._controller._dynamic_pricing_schedule,
    )
    await manager._send_dynamic_pricing_slot_start_notification(
        manager._controller._dynamic_pricing_schedule.selected_slots[0],
    )
    calls = manager._hass.services.async_call.await_args_list
    assert "STARTED" in calls[-1].args[2]["title"]
    assert "0.10 kWh" in calls[-1].args[2]["message"]
    return dict(calls[0].args[2])


async def test_active_slot_keeps_its_notice_then_exit_restores_current_plan(manager):
    original = await _show_started(manager)
    calls = manager._hass.services.async_call
    await manager.reconcile_slot_start_card()
    assert calls.await_count == 2
    manager._controller._current_price_slot_active = False
    await manager.reconcile_slot_start_card()
    assert calls.await_args_list[-2].args[1] == "dismiss"
    assert calls.await_args_list[-1].args[1] == "create"
    assert calls.await_args_list[-1].args[2] == original
    count = calls.await_count
    await manager.reconcile_slot_start_card()
    assert calls.await_count == count


@pytest.mark.parametrize("setting,value", [
    ("predictive_charging_enabled", False),
    ("predictive_charging_notifications_enabled", False),
    ("predictive_charging_overridden", True),
    ("predictive_charging_mode", "time_slot"),
    ("manual_mode_enabled", True),
    ("ev_charging_pause_enabled", True),
])
async def test_override_dismisses_without_restoring_a_plan(manager, setting, value):
    await _show_started(manager)
    setattr(manager._controller, setting, value)
    # A previous active flag must not hide a changed authority or setting.
    await manager.reconcile_slot_start_card()
    calls = manager._hass.services.async_call.await_args_list
    assert len(calls) == 3
    assert calls[-1].args[1] == "dismiss"


async def test_discarded_schedule_is_not_resurrected(manager):
    await _show_started(manager)
    manager._controller._dynamic_pricing_schedule = None
    manager._controller._current_price_slot_active = False
    await manager.reconcile_slot_start_card()
    assert manager._hass.services.async_call.await_args.args[1] == "dismiss"


async def test_dismissal_failure_is_nonfatal_and_retried(manager):
    await _show_started(manager)
    manager._controller._current_price_slot_active = False
    calls = manager._hass.services.async_call
    calls.side_effect = RuntimeError("notification service unavailable")
    await manager.reconcile_slot_start_card()
    calls.side_effect = None
    await manager.reconcile_slot_start_card()
    assert calls.await_args_list[-2].args[1] == "dismiss"
    assert calls.await_args_list[-1].args[1] == "create"


@pytest.mark.parametrize("exit_reason", ["ev", "manual", "dead_meter", "planner_error"])
async def test_real_cycle_reconciles_after_writer_on_early_exit(night, exit_reason):
    ctl = night.controller
    seen = []
    real_run = ctl._phase_runtime.run

    async def writer():
        await real_run()
        seen.append("phase_writer")

    async def reconcile():
        seen.append("notification")

    ctl._phase_runtime.run = writer
    ctl._pricing_mgr.reconcile_slot_start_card = reconcile
    if exit_reason == "ev":
        ctl.ev_charging_pause_enabled = True
    elif exit_reason == "manual":
        ctl.manual_mode_enabled = True
    elif exit_reason == "dead_meter":
        ctl._apply_dead_meter_fallback = AsyncMock(return_value=True)
    else:
        ctl._handle_time_slot_predictive_charging = AsyncMock(side_effect=RuntimeError("plan failed"))
    night.meters()
    await ctl.async_update_charge_discharge(dt_util.now())
    assert seen == ["phase_writer", "notification"]


async def test_notification_exception_cannot_prevent_phase_safety(night):
    ctl = night.controller
    ctl.ev_charging_pause_enabled = True
    ctl._pricing_mgr.reconcile_slot_start_card = AsyncMock(side_effect=RuntimeError("display"))
    night.meters()
    await ctl.async_update_charge_discharge(dt_util.now())
    for battery in night.batteries:
        assert all(call.args[0] == 0 for call in battery.apply_power.await_args_list)
