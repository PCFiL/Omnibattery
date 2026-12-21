"""Exercise entry lifecycle listeners on Home Assistant's event bus."""
from __future__ import annotations

from unittest.mock import AsyncMock, Mock

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.omnibattery as integration
from custom_components.omnibattery.const import CONF_VACATION_MODE_ENABLED, DOMAIN
from custom_components.omnibattery.control.vacation import HOUSE_VACATION


async def test_setup_registers_stop_flush_and_unload_removes_listener(hass, monkeypatch):
    # An empty coordinator list exercises real setup, managers and event wiring
    # without opening a device connection. Entity platform setup is independent.
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"batteries": [], "consumption_sensor": "sensor.grid_power"},
    )
    entry.add_to_hass(hass)
    monkeypatch.setattr(integration, "_async_register_frontend_panel", AsyncMock())
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", AsyncMock())

    try:
        assert await integration._async_setup_entry(hass, entry, []) is True
        controller = hass.data[DOMAIN][entry.entry_id]["controller"]
        flush = AsyncMock(wraps=controller.async_on_homeassistant_stop)
        monkeypatch.setattr(controller, "async_on_homeassistant_stop", flush)

        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()

        flush.assert_awaited_once()
        assert controller._accumulation_frozen is True
        assert controller._unloading is True
    finally:
        # Direct setup bypasses the entry's LOADED state, so run HA's actual
        # unload-callback processor to remove subscriptions and interval timers.
        await entry._async_process_on_unload(hass)

    flush.reset_mock()
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    flush.assert_not_awaited()


async def test_house_helper_reconciles_real_config_entry_and_detaches(hass, monkeypatch):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"batteries": [], "consumption_sensor": "sensor.grid_power"},
    )
    entry.add_to_hass(hass)
    monkeypatch.setattr(integration, "_async_register_frontend_panel", AsyncMock())
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", AsyncMock())
    hass.states.async_set(HOUSE_VACATION, "on")
    try:
        assert await integration._async_setup_entry(hass, entry, [])
        ctl = hass.data[DOMAIN][entry.entry_id]["controller"]
        assert ctl.vacation_mode_enabled and entry.data[CONF_VACATION_MODE_ENABLED]
        assert ctl._consumption_tracker.is_vacation_active()
        monkeypatch.setattr(ctl, "schedule_control_cycle", Mock())
        from custom_components.omnibattery import number
        entities = []
        await number.async_setup_entry(hass, entry, entities.extend)
        watts, = (e for e in entities if e.translation_key == "vacation_baseline_w")
        monkeypatch.setattr(watts, "async_write_ha_state", Mock())
        assert watts.native_value == 400
        await watts.async_set_native_value(550)
        await hass.async_block_till_done()
        assert watts.native_value == entry.data["vacation_baseline_w"] == 550
        assert ctl._consumption_tracker.vacation_diagnostics()["vacation_daily_kwh"] == 13.2
        assert ctl._dp_config_dirty_at is None
        ctl.schedule_control_cycle.assert_called_once()
        hass.states.async_set(HOUSE_VACATION, "off")
        await hass.async_block_till_done()
        assert not entry.data[CONF_VACATION_MODE_ENABLED]
        assert not ctl.vacation_mode_enabled
        assert ctl._dp_config_dirty_at is None
        assert ctl._consumption_tracker._vacation_periods[-1]["end"] is not None
        assert entry.data["consumption_sensor"] == "sensor.grid_power"
    finally:
        await entry._async_process_on_unload(hass)
    hass.states.async_set(HOUSE_VACATION, "on")
    await hass.async_block_till_done()
    assert not entry.data[CONF_VACATION_MODE_ENABLED]
