"""Accounting tariffs are optional, clearable, and independent from control."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import voluptuous as vol

from custom_components.omnibattery.config_flow import (
    MarstekVenusConfigFlow,
    OptionsFlowHandler,
)
from custom_components.omnibattery.const import (
    CONF_SAVINGS_EXPORT_PRICE,
    CONF_SAVINGS_EXPORT_PRICE_SENSOR,
    CONF_SAVINGS_IMPORT_PRICE_SENSOR,
)
from custom_components.omnibattery.infra.lifecycle import is_reload_pending


SAVINGS_KEYS = (
    CONF_SAVINGS_IMPORT_PRICE_SENSOR,
    CONF_SAVINGS_EXPORT_PRICE_SENSOR,
    CONF_SAVINGS_EXPORT_PRICE,
)
CONTROL_SETTINGS = {
    "enable_balance_monitor": True,
    "enable_predictive_charging": True,
    "predictive_charging_mode": "time_slot",
    "price_sensor": "sensor.predictive_import",
    "price_integration_type": "nordpool",
    "export_price_sensor": "sensor.predictive_export",
    "export_price_integration_type": "nordpool",
    "tempo_grid_charge_enabled": True,
    "charging_time_slot": "night",
    "time_slots": [{"start_time": "22:00", "end_time": "06:00"}],
    "phase_pd_config": {"enabled": True},
}


@pytest.fixture
async def make_flow():
    """Use the real save/reload path with an isolated Home Assistant surface."""
    tasks = []

    def create(data=None):
        entry = SimpleNamespace(
            entry_id="savings-options-test",
            data=deepcopy(CONTROL_SETTINGS if data is None else data),
            options={},
            version=16,
        )
        updated = []
        reload_entry = AsyncMock(return_value=True)

        def update_entry(target, *, data):
            assert target is entry
            updated.append(deepcopy(data))
            entry.data = data

        def create_task(coro, name):
            task = asyncio.create_task(coro, name=name)
            tasks.append(task)
            return task

        flow = OptionsFlowHandler(entry)
        flow.handler = entry.entry_id
        flow.hass = SimpleNamespace(
            config=SimpleNamespace(currency="EUR"),
            data={},
            states=SimpleNamespace(get=lambda _entity_id: None),
            config_entries=SimpleNamespace(
                async_get_known_entry=lambda entry_id: (
                    entry if entry_id == entry.entry_id else None
                ),
                async_update_entry=update_entry,
                async_reload=reload_entry,
            ),
            async_create_task=create_task,
        )
        return flow, entry, updated, reload_entry

    yield create
    await asyncio.gather(*tasks)


def _fields(form):
    return {marker.schema: marker for marker in form["data_schema"].schema}


async def test_accounting_has_its_own_options_menu_and_keeps_schema_16(make_flow):
    flow, _, _, _ = make_flow()

    menu = await flow.async_step_init()

    assert "cost_tracking" in menu["menu_options"]
    assert "predictive_charging" in menu["menu_options"]
    assert "edf_tempo" in menu["menu_options"]
    assert MarstekVenusConfigFlow.VERSION == 16


async def test_empty_form_has_no_implicit_free_export_or_required_sensor(make_flow):
    flow, _, _, _ = make_flow()

    form = await flow.async_step_cost_tracking()

    assert form["step_id"] == "cost_tracking"
    assert form["data_schema"]({}) == {}
    assert set(_fields(form)) == set(SAVINGS_KEYS)
    assert all(isinstance(marker, vol.Optional) for marker in _fields(form).values())
    number = form["data_schema"].schema[_fields(form)[CONF_SAVINGS_EXPORT_PRICE]]
    assert number.config["unit_of_measurement"] == "EUR/kWh"
    assert number.config["step"] == "any"
    assert "min" not in number.config


async def test_stored_values_are_suggestions_and_can_all_be_cleared(make_flow):
    existing = {
        **CONTROL_SETTINGS,
        CONF_SAVINGS_IMPORT_PRICE_SENSOR: "sensor.accounting_import",
        CONF_SAVINGS_EXPORT_PRICE_SENSOR: "sensor.accounting_export",
        CONF_SAVINGS_EXPORT_PRICE: 0.0,
    }
    flow, entry, updated, reload_entry = make_flow(existing)
    form = await flow.async_step_cost_tracking()

    for key in SAVINGS_KEYS:
        assert _fields(form)[key].description == {"suggested_value": existing[key]}
    # This is what HA submits when the user clears optional selector fields.
    assert form["data_schema"]({}) == {}
    result = await flow.async_step_cost_tracking(form["data_schema"]({}))

    assert result["type"] == "create_entry"
    assert all(key not in updated[0] for key in SAVINGS_KEYS)
    assert updated[0] == CONTROL_SETTINGS
    assert is_reload_pending(flow.hass, entry.entry_id)
    await asyncio.sleep(0)
    reload_entry.assert_awaited_once_with(entry.entry_id)
    assert not is_reload_pending(flow.hass, entry.entry_id)


async def test_saving_accounting_prices_preserves_tempo_slots_and_predictive_tariffs(make_flow):
    flow, entry, updated, reload_entry = make_flow()
    submitted = {
        CONF_SAVINGS_IMPORT_PRICE_SENSOR: "sensor.edf_current_tariff",
        CONF_SAVINGS_EXPORT_PRICE_SENSOR: "sensor.sale_tariff",
        CONF_SAVINGS_EXPORT_PRICE: -0.02,
    }

    await flow.async_step_cost_tracking(submitted)

    assert updated == [{**CONTROL_SETTINGS, **submitted}]
    # A configured sensor may be temporarily unavailable; runtime coverage
    # handles it without blocking the configuration or inventing a zero price.
    assert flow.hass.states.get(submitted[CONF_SAVINGS_IMPORT_PRICE_SENSOR]) is None
    await asyncio.sleep(0)
    reload_entry.assert_awaited_once_with(entry.entry_id)
    assert entry.version == 16


@pytest.mark.parametrize("value", [0, -0.025, 0.123456, " -0.05 "])
async def test_explicit_zero_and_negative_finite_export_tariffs_are_preserved(make_flow, value):
    flow, _, updated, _ = make_flow()
    await flow.async_step_cost_tracking({CONF_SAVINGS_EXPORT_PRICE: value})

    assert updated[0][CONF_SAVINGS_EXPORT_PRICE] == float(value)
    assert isinstance(updated[0][CONF_SAVINGS_EXPORT_PRICE], float)
    assert CONF_SAVINGS_IMPORT_PRICE_SENSOR not in updated[0]
    assert CONF_SAVINGS_EXPORT_PRICE_SENSOR not in updated[0]
    assert updated[0]["price_sensor"] == CONTROL_SETTINGS["price_sensor"]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), "NaN", "inf", "invalid", True, False, []])
async def test_invalid_export_tariffs_are_rejected_without_writes_or_reload(make_flow, value):
    flow, entry, updated, reload_entry = make_flow()

    result = await flow.async_step_cost_tracking({CONF_SAVINGS_EXPORT_PRICE: value})

    assert result["errors"] == {CONF_SAVINGS_EXPORT_PRICE: "savings_export_price_invalid"}
    assert updated == []
    assert entry.data == CONTROL_SETTINGS
    assert flow.config_data == {}
    reload_entry.assert_not_awaited()


@pytest.mark.parametrize("empty", [None, "", "  "])
async def test_explicit_empty_values_remove_previous_accounting_fields(make_flow, empty):
    flow, _, updated, _ = make_flow({
        **CONTROL_SETTINGS,
        CONF_SAVINGS_IMPORT_PRICE_SENSOR: "sensor.old_import",
        CONF_SAVINGS_EXPORT_PRICE_SENSOR: "sensor.old_export",
        CONF_SAVINGS_EXPORT_PRICE: 0.15,
    })

    await flow.async_step_cost_tracking(dict.fromkeys(SAVINGS_KEYS, empty))

    assert updated == [CONTROL_SETTINGS]


async def test_invalid_submission_does_not_restore_cleared_optional_fields(make_flow):
    flow, _, _, _ = make_flow({
        **CONTROL_SETTINGS,
        CONF_SAVINGS_IMPORT_PRICE_SENSOR: "sensor.old_import",
        CONF_SAVINGS_EXPORT_PRICE_SENSOR: "sensor.old_export",
        CONF_SAVINGS_EXPORT_PRICE: 0.15,
    })

    result = await flow.async_step_cost_tracking({CONF_SAVINGS_EXPORT_PRICE: "invalid"})

    assert result["errors"]
    assert _fields(result)[CONF_SAVINGS_IMPORT_PRICE_SENSOR].description == {}
    assert _fields(result)[CONF_SAVINGS_EXPORT_PRICE_SENSOR].description == {}
    assert result["data_schema"]({}) == {}


@pytest.mark.parametrize("key", SAVINGS_KEYS[:2])
@pytest.mark.parametrize("invalid", ["number.tariff", "not an entity id", 0, []])
async def test_only_sensor_entity_ids_are_accepted(make_flow, key, invalid):
    flow, _, updated, reload_entry = make_flow()

    result = await flow.async_step_cost_tracking({key: invalid})

    assert result["errors"] == {key: "savings_price_sensor_invalid"}
    assert updated == []
    reload_entry.assert_not_awaited()


async def test_unrelated_options_save_preserves_accounting_settings(make_flow):
    settings = {
        **CONTROL_SETTINGS,
        CONF_SAVINGS_IMPORT_PRICE_SENSOR: "sensor.accounting_import",
        CONF_SAVINGS_EXPORT_PRICE_SENSOR: "sensor.accounting_export",
        CONF_SAVINGS_EXPORT_PRICE: 0.0,
    }
    flow, _, updated, _ = make_flow(settings)
    flow.config_data["tempo_grid_charge_enabled"] = False

    await flow._save_and_finish()

    assert updated == [{**settings, "tempo_grid_charge_enabled": False}]
