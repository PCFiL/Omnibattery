"""Temperature charge limit status: is charging being throttled by heat right now?

The derate was computed per battery but only shown as an attribute of the
integration status. The status sensor is on while any battery is derated and
lists, per battery, the power it may take as a percentage of normal.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.omnibattery.binary_sensor import TemperatureChargeLimitStatusSensor
from custom_components.omnibattery.control.temperature_limit import TemperatureChargeLimitManager

PANEL = Path("custom_components/omnibattery/frontend/marstek-panel.js")


def _sensor(temperatures, enabled=True):
    controller = SimpleNamespace(
        temp_charge_limit_enabled=enabled,
        temp_limit_apply_discharge=False,
        _temp_charge_limit_c=40,
        _temp_charge_limit_band_c=10,
        _temp_charge_limit_floor_pct=40,
        coordinators=[
            SimpleNamespace(name=name, data={"internal_temperature": temp})
            for name, temp in temperatures.items()
        ],
    )
    controller._temp_limit_mgr = TemperatureChargeLimitManager(None, controller)
    return TemperatureChargeLimitStatusSensor(None, SimpleNamespace(data={}), controller)


@pytest.mark.parametrize(
    ("temperature", "on", "pct"),
    [
        (35, False, 100.0),  # below the limit
        (40, False, 100.0),  # at the limit: still full power
        (45, True, 70.0),  # half way through the band: 1 - 0.5 x 0.6
        (55, True, 40.0),  # past the band: the floor
    ],
)
def test_on_while_a_battery_is_derated(temperature, on, pct):
    sensor = _sensor({"Venus": temperature, "SolarFlow": 30})

    assert sensor.is_on is on
    attrs = sensor.extra_state_attributes
    assert attrs["batteries"]["Venus"]["derate_pct"] == pct
    assert attrs["hottest_battery"] == "Venus"
    assert (attrs["limit_c"], attrs["band_c"]) == (40, 10)


def test_an_unknown_temperature_does_not_derate():
    sensor = _sensor({"Venus": None})

    assert sensor.is_on is None
    assert sensor.extra_state_attributes["hottest_battery"] is None


def test_off_while_the_feature_is_off():
    sensor = _sensor({"Venus": 55}, enabled=False)

    assert sensor.is_on is False
    assert sensor.extra_state_attributes["enabled"] is False
    assert sensor.extra_state_attributes["batteries"]["Venus"]["derate_pct"] == 100.0


def test_the_temperature_card_shows_its_status():
    panel = PANEL.read_text(encoding="utf-8")
    card = panel[panel.index('tk: "secTempLimit"') :]
    card = card[: card.index("],")]
    assert '{ key: "temperature_charge_limit_status", domain: "binary_sensor", lk: "statusTempLimit"' in card
    assert panel.count("statusTempLimit:") == 6


def test_three_phase_heat_and_unknowns():
    sensor = _sensor({"MIX PRO 1": 38, "MIX PRO 2": float("nan"), "MIX AC+": 45})
    assert sensor.is_on is True
    attrs = sensor.extra_state_attributes
    assert attrs["hottest_battery"] == "MIX AC+"
    assert attrs["batteries"]["MIX AC+"]["derate_pct"] == 70.0
    assert attrs["batteries"]["MIX PRO 2"]["derate_pct"] is None
    sensor.controller.coordinators[-1].is_available = False
    assert sensor.is_on is None
    assert sensor.extra_state_attributes["hottest_battery"] == "MIX PRO 1"
    assert {"batteries", "hottest_temperature"} <= sensor._unrecorded_attributes


@pytest.mark.parametrize("configured", [True, False])
async def test_registration_matches_thermal_switch(configured):
    from custom_components.omnibattery.binary_sensor import async_setup_entry
    from custom_components.omnibattery.const import CONF_ENABLE_TEMP_CHARGE_LIMIT, DOMAIN

    entry = SimpleNamespace(
        entry_id="test", data={CONF_ENABLE_TEMP_CHARGE_LIMIT: False} if configured else {}
    )
    controller = _sensor({"L1": 45}, enabled=False).controller
    hass = SimpleNamespace(data={DOMAIN: {"test": {"coordinators": [], "controller": controller}}})
    entities = []
    await async_setup_entry(hass, entry, entities.extend)
    assert len(entities) == int(configured)
    if configured:
        sensor = entities[0]
        assert sensor.entity_id == "binary_sensor.omnibattery_temperature_charge_limit_status"
        assert sensor.is_on is False
        controller.temp_charge_limit_enabled = True
        assert sensor.is_on is True
