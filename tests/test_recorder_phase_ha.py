"""Register the real phase sensors in HA and exercise its Recorder serializer."""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from homeassistant.components.recorder.db_schema import StateAttributes, States
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event
from homeassistant.helpers.entity_component import EntityComponent
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.omnibattery.const import DOMAIN
from custom_components.omnibattery.control.phase_performance import PhasePerformanceTracker
from custom_components.omnibattery.phase_diagnostics import (
    PhaseDryRunMetricSensor, PhaseDryRunSensor, PhasePerformanceSensor,
)


@pytest.mark.parametrize("phase", ["L1", "L2", "L3"])
async def test_registered_phase_sensors_keep_live_values_and_record_numeric_history(hass, phase):
    grid_entity_id = f"sensor.grid_{phase.lower()}"
    battery_name = f"Battery {phase}"
    entry = MockConfigEntry(domain=DOMAIN, data={"phase_pd_channels": [{
        "phase": phase, "battery": battery_name, "grid_sensor": grid_entity_id,
        "enabled": False, "target_w": 0, "deadband_w": 50, "kp": 1,
    }]})
    entry.add_to_hass(hass)
    tracker = PhasePerformanceTracker()
    hass.data[DOMAIN] = {entry.entry_id: {"phase_performance": tracker}}
    hass.states.async_set(grid_entity_id, 200, {"unit_of_measurement": "W"})
    batteries = [SimpleNamespace(name=battery_name, is_available=True, data={"battery_power": 75})]
    sensors = [
        PhaseDryRunSensor(hass, entry, phase, batteries),
        PhaseDryRunMetricSensor(hass, entry, phase, batteries, "grid_power"),
        PhaseDryRunMetricSensor(hass, entry, phase, batteries, "error"),
        PhaseDryRunMetricSensor(hass, entry, phase, batteries, "proposed_delta"),
        PhasePerformanceSensor(hass, entry, phase, tracker),
    ]
    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    await component.async_add_entities(sensors)
    await hass.async_block_till_done()

    try:
        def recorded(sensor):
            state = hass.states.get(sensor.entity_id)
            assert state is not None
            event = Event(EVENT_STATE_CHANGED, {
                "entity_id": state.entity_id, "old_state": None, "new_state": state,
            })
            return state, States.from_event(event).state, json.loads(
                StateAttributes.shared_attrs_bytes_from_event(event, None)
            )

        live, state, history = recorded(sensors[0])
        assert live.attributes["grid_power_w"] == 200
        assert live.attributes["error_w"] == 200
        assert live.attributes["battery_measured_power_w"] == 75
        assert "grid_power_w" not in history
        assert "error_w" not in history
        assert "battery_measured_power_w" not in history
        assert history["phase"] == phase
        assert history["meter_source"] == "primary"
        assert state == live.state == "ready"
        for sensor, expected in zip(sensors[1:4], (200, 200, -200), strict=True):
            live, value, history = recorded(sensor)
            assert float(value) == expected
            assert history["unit_of_measurement"] == "W"
            assert history["phase"] == phase

        # Subsequent input changes stay live and independently graphable.
        hass.states.async_set(grid_entity_id, -150, {"unit_of_measurement": "W"})
        await hass.async_block_till_done()
        live, _, _ = recorded(sensors[0])
        assert live.attributes["grid_power_w"] == -150
        for sensor, expected in zip(sensors[1:4], (-150, -150, 150), strict=True):
            _, value, _ = recorded(sensor)
            assert float(value) == expected

        tracker.phase(phase).observe(error_w=30, source="primary", deadband_w=50, enabled=True)
        tracker.phase(phase).command(accepted=True)
        tracker.phase(phase).command(accepted=False)
        sensors[4].async_write_ha_state()
        live, _, history = recorded(sensors[4])
        assert live.attributes["commands_accepted"] == 1
        assert "commands_accepted" not in history
        assert history["commands_rejected"] == 1
        assert history["windows"]["5"]["rms_error_w"] == 30
    finally:
        for sensor in sensors:
            await sensor.async_remove()


async def test_thermal_status_records_state_without_live_battery_samples(hass):
    from custom_components.omnibattery.binary_sensor import TemperatureChargeLimitStatusSensor
    from custom_components.omnibattery.control.temperature_limit import TemperatureChargeLimitManager

    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    battery = SimpleNamespace(name="MIX AC+", is_available=True, data={"internal_temperature": 45})
    ctrl = SimpleNamespace(
        coordinators=[battery], temp_charge_limit_enabled=True, temp_limit_apply_discharge=False,
        _temp_charge_limit_c=40, _temp_charge_limit_band_c=10, _temp_charge_limit_floor_pct=40,
    )
    ctrl._temp_limit_mgr = TemperatureChargeLimitManager(hass, ctrl)
    sensor = TemperatureChargeLimitStatusSensor(hass, entry, ctrl)
    component = EntityComponent(logging.getLogger(__name__), "binary_sensor", hass)
    component._platforms["binary_sensor"].config_entry = entry
    await component.async_add_entities([sensor])
    await hass.async_block_till_done()
    try:
        live = hass.states.get(sensor.entity_id)
        assert live.state == "on"
        assert live.attributes["batteries"][battery.name]["derate_pct"] == 70.0
        event = Event(EVENT_STATE_CHANGED, {
            "entity_id": sensor.entity_id, "old_state": None, "new_state": live,
        })
        history = json.loads(StateAttributes.shared_attrs_bytes_from_event(event, None))
        assert States.from_event(event).state == "on"
        assert "batteries" not in history
        assert "hottest_temperature" not in history
        assert history["limit_c"] == 40
        battery.is_available = False
        sensor.async_write_ha_state()
        assert hass.states.get(sensor.entity_id).state == "unknown"
    finally:
        await component._async_reset()
