"""MPPT accounting and ownership-safe Zendure idle/LED backports.

Real driver and consumers, simulated HTTP only; no battery is contacted.
"""
from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant

from custom_components.omnibattery import sensor as sensor_module
from custom_components.omnibattery.const import DOMAIN
from custom_components.omnibattery.control.residual_load import _battery_ac_power_w
from custom_components.omnibattery.drivers import zendure as zendure_module
from custom_components.omnibattery.drivers.base import (
    DELIVERED_AC_POWER_KEY,
    has_connected_mppt_pv,
)
from custom_components.omnibattery.drivers.zendure import ZendureLocalDriver
from custom_components.omnibattery.sensors.aggregate_sensors import MarstekVenusAggregateSensor
from custom_components.omnibattery.sensors.calculated_sensors import (
    MarstekVenusBatteryCellPowerSensor,
    MarstekVenusSolarPowerSensor,
)
from custom_components.omnibattery.tracking.consumption_tracker import ConsumptionTracker
from custom_components.omnibattery.tracking.solar_profile import SolarProfileTracker
from tests.test_zendure_driver import _REPORT, _cm, _resp, _session


def _idle_report(**overrides):
    report = deepcopy(_REPORT)
    report["properties"].update({
        "acMode": 2, "outputLimit": 0, "inputLimit": 1920, "smartMode": 1,
        "packInputPower": 0, "outputPackPower": 0, "solarInputPower": 0,
        "gridInputPower": 0, "outputHomePower": 0,
        "gridOffMode": 2, "socStatus": 0, "pvacSwitch": 0, "lampSwitch": 1,
        **overrides,
    })
    # None requests an absent report field, as on firmware lacking that item.
    for key, value in overrides.items():
        if value is None:
            report["properties"].pop(key, None)
    return report


def _driver(model="4000mix_ac_plus", *, props=None, allowed=None):
    report = _idle_report(**(props or {}))
    session = _session(get_data=report)
    driver = ZendureLocalDriver(
        "192.0.2.1", model=model, session=session,
        maintenance_allowed=allowed if allowed is not None else lambda: True,
    )
    driver._sn = "test"
    return driver, session, report


@pytest.fixture
def clock(monkeypatch):
    value = [1000.0]
    # Replace the driver's clock only, not asyncio's process-wide monotonic clock.
    monkeypatch.setattr(zendure_module, "time", SimpleNamespace(monotonic=lambda: value[0]))
    monkeypatch.setattr(zendure_module.asyncio, "sleep", AsyncMock())
    return value


def _posts(session):
    return [call.kwargs["json"]["properties"] for call in session.post.call_args_list]


_SLEEP = {"smartMode": 0, "outputLimit": 0, "inputLimit": 0}
_LAMP = {"lampSwitch": 1, "smartMode": 1}


@pytest.mark.parametrize("model", [
    "1600ac_plus", "2400ac_plus", "3000mix_ac_plus", "4000mix_ac_plus",
])
async def test_ac_only_sleeps_after_continuous_fifteen_minutes(clock, model):
    driver, session, _ = _driver(model)
    await driver.read_telemetry()
    clock[0] += 899
    await driver.read_telemetry()
    assert _posts(session) == []
    clock[0] += 1
    await driver.read_telemetry()
    assert _posts(session) == [_SLEEP]


@pytest.mark.parametrize("model", [
    "4000mix_pro", "2400ac_pro", "solarflow_800", "solarflow_800_plus", "solarflow_800_pro",
])
async def test_pv_models_never_enter_deep_standby(clock, model):
    driver, session, _ = _driver(model)
    await driver.read_telemetry()
    clock[0] += 900
    await driver.read_telemetry()
    assert _SLEEP not in _posts(session)


@pytest.mark.parametrize("props", [
    {"packInputPower": 10}, {"outputPackPower": 10}, {"solarInputPower": 10},
    {"packInputPower": None}, {"outputPackPower": None}, {"solarInputPower": None},
    {"gridOffMode": 0}, {"gridOffMode": 1}, {"gridOffMode": None},
    {"socStatus": 1}, {"socStatus": None}, {"pvacSwitch": 1}, {"pvacSwitch": None},
    {"acMode": 1}, {"outputLimit": 5}, {"smartMode": 0},
    {"packInputPower": False}, {"outputPackPower": False}, {"solarInputPower": False},
    {"outputLimit": False}, {"pvacSwitch": False}, {"socStatus": False}, {"smartMode": True},
])
async def test_active_or_unknown_report_cannot_prove_idle(clock, props):
    driver, session, _ = _driver(props=props)
    await driver.read_telemetry()
    clock[0] += 900
    await driver.read_telemetry()
    assert _SLEEP not in _posts(session)


async def test_failed_poll_breaks_idle_stretch(clock):
    driver, session, report = _driver()
    await driver.read_telemetry()
    clock[0] += 899
    session.get.return_value = _cm(_resp(500))
    assert await driver.read_telemetry() == {}
    session.get.return_value = _cm(_resp(json_data=report))
    clock[0] += 1
    await driver.read_telemetry()
    assert _SLEEP not in _posts(session)


@pytest.mark.parametrize("power", [4000, -4000])
async def test_requested_power_wakes_sleep_and_stale_idle_echo_cannot_undo_it(clock, power):
    driver, session, _ = _driver()
    await driver.read_telemetry()
    clock[0] += 900
    await driver.read_telemetry()
    result = await driver.apply_setpoint(power, read_back=False)
    assert result.ok and result.net_power_w == power
    assert _posts(session)[-1] == (
        {"acMode": 1, "inputLimit": 4000, "smartMode": 1} if power > 0
        else {"acMode": 2, "outputLimit": 4000, "smartMode": 1}
    )
    await driver.read_telemetry()  # still the old idle echo
    clock[0] += 900
    await driver.read_telemetry()
    assert _posts(session).count(_SLEEP) == 1


async def test_led_refresh_cannot_wake_standby_on_same_or_stale_poll(clock):
    driver, session, _ = _driver()
    await driver.read_telemetry()
    clock[0] += 1200  # both maintenance deadlines are now due
    await driver.read_telemetry()
    clock[0] += 1200
    await driver.read_telemetry()  # deliberately stale smartMode=1 report
    assert _posts(session) == [_SLEEP]


@pytest.mark.parametrize("props,fires", [
    ({}, True), ({"lampSwitch": 0}, False), ({"smartMode": 0}, False),
    ({"gridOffMode": 0}, False), ({"gridOffMode": 1}, False),
    ({"gridOffMode": None}, False), ({"socStatus": 1}, False),
])
async def test_led_refresh_obeys_state_and_twenty_minute_interval(clock, props, fires):
    driver, session, _ = _driver("4000mix_pro", props=props)
    await driver.read_telemetry()
    clock[0] += 1199
    await driver.read_telemetry()
    assert _posts(session) == []
    clock[0] += 1
    await driver.read_telemetry()
    assert _posts(session) == ([_LAMP] if fires else [])


async def test_repeated_pd_setpoints_do_not_starve_led_refresh(clock):
    driver, session, _ = _driver("4000mix_pro")
    await driver.read_telemetry()
    for minute in range(1, 21):
        clock[0] = 1000.0 + minute * 60
        await driver.apply_setpoint(500 + minute, read_back=False)
        await driver.read_telemetry()
    assert _posts(session).count(_LAMP) == 1


async def test_pending_led_off_write_cannot_be_undone_by_old_report(clock):
    driver, session, _ = _driver("4000mix_pro")
    await driver.read_telemetry()
    clock[0] += 1200
    await driver.write_control("lamp_switch", 0)
    await driver.read_telemetry()  # old lampSwitch=1, smartMode=1
    assert _posts(session) == [{"lampSwitch": 0, "smartMode": 0}]


async def test_led_off_then_pd_write_cannot_relight_from_stale_report(clock):
    driver, session, _ = _driver("4000mix_pro")
    await driver.read_telemetry()
    clock[0] += 1200
    await driver.write_control("lamp_switch", 0)
    await driver.apply_setpoint(500, read_back=False)
    await driver.read_telemetry()  # both reported properties still predate LED off
    assert _posts(session) == [
        {"lampSwitch": 0, "smartMode": 0},
        {"acMode": 1, "inputLimit": 500, "smartMode": 1},
    ]


async def test_uncertain_sleep_write_does_not_trigger_immediate_led_wake(clock):
    driver, session, _ = _driver()
    await driver.read_telemetry()
    clock[0] += 1200
    session.post.return_value = _cm(_resp(500))
    await driver.read_telemetry()
    await driver.read_telemetry()  # still pre-write echo; sleep may have applied
    assert _posts(session) == [_SLEEP]


@pytest.mark.parametrize("model", ["4000mix_pro", "4000mix_ac_plus"])
async def test_live_ownership_revocation_suppresses_all_maintenance(clock, model):
    allowed = [True]
    driver, session, _ = _driver(model, allowed=lambda: allowed[0])
    await driver.read_telemetry()
    allowed[0] = False  # global/per-battery manual, VE pause, or another owner
    clock[0] += 1200
    await driver.read_telemetry()
    assert _posts(session) == []
    allowed[0] = True
    await driver.read_telemetry()  # the previous idle interval is not inherited
    assert _posts(session) == []


async def test_unbound_or_shutting_down_driver_never_writes_while_polled(clock):
    for shutting_down in (False, True):
        driver, session, _ = _driver()
        driver._maintenance_allowed = None if not shutting_down else lambda: True
        driver.set_shutting_down(shutting_down)
        await driver.read_telemetry()
        clock[0] += 1200
        await driver.read_telemetry()
        assert _posts(session) == []


@pytest.mark.parametrize("payload", [_SLEEP, _LAMP])
async def test_http_retry_rechecks_ownership_before_resending(clock, payload):
    allowed = [True]
    driver, session, _ = _driver(allowed=lambda: allowed[0])
    first = _resp(431)
    async def revoke(_exc_type, _exc, _tb):
        allowed[0] = False
        return False
    cm = _cm(first)
    cm.__aexit__.side_effect = revoke
    session.post.return_value = cm
    assert await driver._post_write(payload, maintenance=True) is False
    assert _posts(session) == [payload]


async def test_three_batteries_keep_separate_idle_and_led_state(clock):
    devices = [_driver(model) for model in ("4000mix_pro", "4000mix_pro", "4000mix_ac_plus")]
    for driver, _, _ in devices:
        await driver.read_telemetry()
    clock[0] += 900
    for driver, _, _ in devices:
        await driver.read_telemetry()
    assert [_posts(s) for _, s, _ in devices] == [[], [], [_SLEEP]]
    await devices[0][0].apply_setpoint(700, read_back=False)
    await devices[1][0].apply_setpoint(-1300, read_back=False)
    assert [_posts(s) for _, s, _ in devices] == [
        [{"acMode": 1, "inputLimit": 700, "smartMode": 1}],
        [{"acMode": 2, "outputLimit": 1300, "smartMode": 1}], [_SLEEP],
    ]


def _solar_coordinator(phase, model="4000mix_pro"):
    driver = ZendureLocalDriver("192.0.2.1", model=model)
    report = deepcopy(_REPORT)
    report["properties"].update({
        "solarPower1": 250, "solarPower2": 150, "solarPower3": 0, "solarPower4": 0,
        "solarInputPower": 400, "packInputPower": 0, "outputPackPower": 500,
        "gridInputPower": 100, "outputHomePower": 0,
    })
    return SimpleNamespace(
        name=phase, phase=phase, brand="zendure", battery_version="v3",
        driver=driver, capabilities=driver.capabilities, dc_pv_connected=False,
        sensor_definitions=driver.sensor_definitions, data=driver._snapshot_from_report(report),
        is_available=True, device_key=phase, battery_manual_mode_enabled=False,
        min_soc=10, max_soc=100, battery_capacity_kwh=10,
        async_add_listener=lambda _callback: lambda: None,
    )


@pytest.mark.parametrize("phase", ["L1", "L2", "L3"])
def test_mppt_counts_once_without_replacing_actual_ac_or_cell_power(phase):
    coord = _solar_coordinator(phase)
    assert has_connected_mppt_pv(coord)
    assert coord.data[DELIVERED_AC_POWER_KEY] == 100
    assert _battery_ac_power_w(coord) == -100
    tracker = ConsumptionTracker.__new__(ConsumptionTracker)
    tracker._controller = SimpleNamespace(coordinators=[coord], solar_production_sensor=None)
    assert tracker._read_total_solar_power_kw() == 0.4  # aggregate 400W is not counted twice
    profile = SolarProfileTracker.__new__(SolarProfileTracker)
    profile._controller = tracker._controller
    assert profile.telemetry_source() == "mppt"
    aggregate = MarstekVenusAggregateSensor.__new__(MarstekVenusAggregateSensor)
    aggregate.coordinators = [coord]
    aggregate.definition = {"precision": 0}
    assert aggregate._calculate_battery_cell_power() == 500
    coord.data[DELIVERED_AC_POWER_KEY] = None
    assert _battery_ac_power_w(coord) is None  # cells cannot stand in for missing AC


def test_three_phase_solar_is_additive_and_excludes_unavailable_phase():
    coords = [_solar_coordinator(p) for p in ("L1", "L2", "L3")]
    tracker = ConsumptionTracker.__new__(ConsumptionTracker)
    tracker._controller = SimpleNamespace(coordinators=coords, solar_production_sensor="sensor.external")
    tracker._read_power_kw = lambda _entity: 2.0
    assert tracker._read_total_solar_power_kw() == pytest.approx(3.2)
    coords[1].is_available = False
    assert tracker._read_total_solar_power_kw() == pytest.approx(2.8)


def test_marstek_optional_input_and_non_mppt_models_keep_their_topology():
    marstek = SimpleNamespace(brand="marstek", capabilities=SimpleNamespace(has_mppt_pv=True), dc_pv_connected=False)
    assert not has_connected_mppt_pv(marstek)
    marstek.dc_pv_connected = True
    assert has_connected_mppt_pv(marstek)
    assert not has_connected_mppt_pv(_solar_coordinator("L3", "4000mix_ac_plus"))
    assert has_connected_mppt_pv(SimpleNamespace(capabilities=SimpleNamespace(has_mppt_pv=True)))


async def test_sensor_setup_preserves_native_solar_id_and_marstek_calculation(monkeypatch, tmp_path):
    coords = [_solar_coordinator(p) for p in ("L1", "L2", "L3")]
    marstek = _solar_coordinator("VenusA")
    marstek.brand = "marstek"
    marstek.battery_version = "vA"
    marstek.dc_pv_connected = True
    marstek.sensor_definitions = [d for d in marstek.sensor_definitions if d["key"] != "solar_power"]
    coords.append(marstek)
    entry = SimpleNamespace(entry_id="mppt", data={}, options={})
    hass = HomeAssistant(str(tmp_path))
    hass.data[DOMAIN] = {entry.entry_id: {"coordinators": coords}}
    # Registry cleanup is unrelated to registration of the actual entities.
    monkeypatch.setattr(sensor_module, "_remove_obsolete_solar_entities", lambda *_: None)
    added = []
    await sensor_module.async_setup_entry(hass, entry, added.extend)
    for coord in coords[:3]:
        solar = [entity for entity in added if entity.unique_id == f"{coord.device_key}_solar_power"]
        assert len(solar) == 1
        assert isinstance(solar[0], sensor_module.MarstekVenusSensor)
        assert not any(isinstance(entity, MarstekVenusBatteryCellPowerSensor) and entity.coordinator is coord for entity in added)
    assert any(isinstance(entity, MarstekVenusSolarPowerSensor) and entity.coordinator is marstek for entity in added)
    assert any(isinstance(entity, MarstekVenusBatteryCellPowerSensor) and entity.coordinator is marstek for entity in added)
