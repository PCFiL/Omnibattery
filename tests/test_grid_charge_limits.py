"""Separate battery charge watts from a physical three-phase grid contract."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

from custom_components.omnibattery.control.edf_tempo import publish_tempo_diagnostics
from custom_components.omnibattery.control.grid_charge_limits import phase_grid_import_limit_w
from custom_components.omnibattery.control.phase_runtime import PhaseRuntime
from tests.test_phase_runtime import FakeController
from tests.test_three_phase_config_flow import _options_flow


@pytest.mark.parametrize("enabled_phases", [1, 2, 3])
@pytest.mark.parametrize("obsolete_tempo_limit", [0, 2500, 3000])
def test_contract_is_shared_by_physical_phases_not_active_batteries(
    enabled_phases, obsolete_tempo_limit,
):
    controller = SimpleNamespace(
        max_contracted_power=30000,
        _predictive_charge_ceiling=lambda: 9000,
        config_entry=SimpleNamespace(data={
            "tempo_phase_import_limit_w": obsolete_tempo_limit,
            "phase_pd_channels": [
                {"phase": f"L{i}", "enabled": i <= enabled_phases}
                for i in (1, 2, 3)
            ],
        }),
    )
    # A lower GLOBAL peak-shaving cap must not become a 3000 W phase cap.
    assert phase_grid_import_limit_w(controller) == 10000


@pytest.mark.asyncio
@pytest.mark.parametrize("contract", [None, "invalid", float("nan"), float("inf"), 0, -30000, True])
async def test_invalid_contract_refuses_weekly_charge_even_with_pv(contract):
    controller = FakeController(sensor_value="-1000")
    controller.max_contracted_power = contract
    controller.coordinators[0].data = {"battery_soc": 15, "battery_power": 0}
    controller.weekly_full_charge_enabled = True
    controller._weekly_charge_mgr = SimpleNamespace(
        is_battery_full=lambda _battery: False,
        charge_requested=lambda _battery: True,
    )
    controller._weekly_full_charge_unlocked = lambda: True
    controller.consumption_sensor = "sensor.grid"
    controller._apply_meter_transform = lambda state: float(state.state)
    controller._sensor_is_within_stale_tolerance = lambda _stamp: True
    controller._predictive_charge_ceiling = lambda: 30000
    runtime = PhaseRuntime(controller)
    await runtime.run()
    runtime.manager.planner.states["mix_ac_1"].last_command_at -= 6
    await runtime.run()
    assert all(charge == discharge == 0 for _name, charge, discharge, _owner in controller.writes)
    assert runtime.safety_status["L3"] == "weekly_grid_contract_invalid"


def test_tempo_diagnostic_reports_the_same_contractual_phase_limit():
    states = SimpleNamespace(get=lambda _entity_id: None, async_set=Mock())
    controller = SimpleNamespace(
        max_contracted_power=30000,
        config_entry=SimpleNamespace(data={"tempo_phase_import_limit_w": 3000}),
    )
    publish_tempo_diagnostics(
        SimpleNamespace(states=states),
        datetime(2026, 12, 6, 23, tzinfo=ZoneInfo("Europe/Paris")), controller,
    )
    assert states.async_set.call_args.args[2]["phase_import_limit_w"] == 10000


@pytest.mark.asyncio
async def test_tempo_form_uses_existing_battery_and_contract_settings():
    entry = SimpleNamespace(entry_id="tempo-options", options={}, data={
        "tempo_phase_import_limit_w": 2500,
        "max_contracted_power": 30000,
        "enable_predictive_charging": True,
        "batteries": [{"name": "MIX1", "max_charge_power": 3000}],
    })
    flow = _options_flow(entry)
    result = await flow.async_step_edf_tempo()
    assert {str(key) for key in result["data_schema"].schema} == {"tempo_grid_charge_enabled"}
    flow._save_and_finish = AsyncMock(return_value={"type": "create_entry"})
    await flow.async_step_edf_tempo({"tempo_grid_charge_enabled": True})
    assert flow.config_data == {"tempo_grid_charge_enabled": True}
    assert entry.data["max_contracted_power"] == 30000
    assert entry.data["batteries"][0]["max_charge_power"] == 3000
    # Keep stored data readable on upgrades; it no longer controls power.
    assert entry.data["tempo_phase_import_limit_w"] == 2500
    flow._save_and_finish.assert_awaited_once()
