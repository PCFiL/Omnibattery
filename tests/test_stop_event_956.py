"""Exercise the registered #956 stop listener on Home Assistant's event bus."""
from __future__ import annotations

from unittest.mock import AsyncMock

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.omnibattery as integration
from custom_components.omnibattery.const import DOMAIN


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
