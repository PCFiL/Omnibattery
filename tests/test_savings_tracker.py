"""Measured financial accounting, independent from battery control.

Uses real Home Assistant State objects and the coordinator's actual datetime
telemetry timestamps. No device I/O, synthetic Time Slot prices or setpoints.
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import State

from custom_components.omnibattery.pricing import PriceSlot
from custom_components.omnibattery.tracking import savings_tracker as module
from custom_components.omnibattery.tracking.savings_tracker import (
    MissingPrice,
    SavingsTracker,
    Tally,
    TradePrices,
    interval_tally,
    normalize_price,
    split_energy,
)

PARIS = ZoneInfo("Europe/Paris")
PRICES = TradePrices(0.30, 0.10, 0.10)
LINES = ("home_cover", "grid_sale", "grid_charge", "stored_sun")


@pytest.mark.parametrize("start,end,result", [(1000, 1000, (1, 0)), (-1000, -1000, (0, 1)), (1000, -1000, (0.25, 0.25)), (0, 1000, (0.5, 0))])
def test_import_and_export_energy_stay_separate(start, end, result):
    assert split_energy(start, end, 1.0) == pytest.approx(result)


@pytest.mark.parametrize("grid,battery,paid,without,line,amount", [
    (0, 1000, 0, 0.30, "home_cover", 0.30),
    (-1000, 1000, -0.10, 0, "grid_sale", 0.10),
    (1500, -1000, 0.45, 0.15, "grid_charge", -0.30),
    (-200, -1000, -0.02, -0.12, "stored_sun", -0.10),
    (300, -1000, 0.09, -0.07, "grid_charge", -0.09),
    (800, 0, 0.24, 0.24, "home_cover", 0),
])
def test_physical_flows_and_detailed_lines(grid, battery, paid, without, line, amount):
    result = interval_tally(grid, grid, battery, battery, 1, PRICES)
    assert result.paid == pytest.approx(paid)
    assert result.without == pytest.approx(without)
    assert getattr(result, line) == pytest.approx(amount)
    assert sum(getattr(result, name) for name in LINES) == pytest.approx(result.saving)


@pytest.mark.parametrize("buy", [-0.20, 0, 0.30])
@pytest.mark.parametrize("sell_solar,sell_battery", [(-0.15, -0.10), (0, 0), (0.12, 0.08)])
@pytest.mark.parametrize("grid,battery", [((900, -700), (500, 1200)), ((-300, 400), (-800, -100)), ((-200, -200), (-900, 900))])
def test_negative_prices_and_crossings_balance_exactly(buy, sell_solar, sell_battery, grid, battery):
    result = interval_tally(*grid, *battery, 1, TradePrices(buy, sell_solar, sell_battery), 1500, 2000)
    assert result.saving == pytest.approx(sum(getattr(result, name) for name in LINES), abs=1e-12)
    assert result.solar_saving == pytest.approx(result.bare - result.without, abs=1e-12)


def test_both_charge_and_discharge_lines_survive_one_interval():
    result = interval_tally(2000, 2000, -1000, 1000, 1, PRICES)
    assert result.grid_charge == pytest.approx(-0.075)
    assert result.home_cover == pytest.approx(0.075)
    assert result.saving == pytest.approx(0)


def test_distinct_export_rates_are_not_netted_across_charge_discharge():
    result = interval_tally(-1000, -1000, -500, 500, 1, TradePrices(0.3, 0.12, 0.08))
    assert result.stored_sun == pytest.approx(-0.015)
    assert result.grid_sale == pytest.approx(0.010)
    assert result.saving == pytest.approx(-0.005)


def test_unknown_export_tariff_only_blocks_intervals_that_need_it():
    assert interval_tally(200, 200, 1000, 1000, 1, TradePrices(0.3, None, None)).saving == pytest.approx(0.3)
    with pytest.raises(MissingPrice, match="export_price_unavailable"):
        interval_tally(-100, -100, 1000, 1000, 1, TradePrices(0.3, None, None))
    # Even actual zero import/export needs a sale tariff when stored solar
    # would have been exported without the battery.
    with pytest.raises(MissingPrice, match="export_price_unavailable"):
        interval_tally(0, 0, -1000, -1000, 1, TradePrices(0.3, None, None))


def test_no_buy_price_does_not_invent_import_cost():
    result = interval_tally(-1000, -1000, 500, 500, 1, TradePrices(None, 0.1, 0.1))
    assert result.saving == pytest.approx(0.05)
    with pytest.raises(MissingPrice, match="import_price_unavailable"):
        interval_tally(1, 1, 0, 0, 1, TradePrices(None, 0.1, 0.1))


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf")])
def test_nonfinite_data_cannot_poison_money(bad):
    with pytest.raises(ValueError):
        interval_tally(bad, 0, 1000, 1000, 1, PRICES)
    with pytest.raises(MissingPrice):
        interval_tally(100, 100, 1000, 1000, 1, TradePrices(bad, 0.1, 0.1))
    assert Tally.from_dict({"paid": bad, "without": "2.5", "bare": "invalid"}) == Tally(without=2.5)


@pytest.mark.parametrize("raw,unit,expected", [
    (0.3, "€/kWh", 0.3), (300, "EUR/MWh", 0.3), (30, "ct/kWh", 0.3),
    (30, "c€/kWh", 0.3), (30, "EUR_cent/kWh", 0.3), (0.0003, "EUR/Wh", 0.3),
    (-5, "¢/kWh", -0.05), (0, "€ / kWh", 0),
])
def test_price_units_are_normalized_once(raw, unit, expected):
    assert normalize_price(raw, {"unit_of_measurement": unit}, "EUR") == pytest.approx(expected)


@pytest.mark.parametrize("attributes", [{}, {"unit_of_measurement": "EUR"}, {"unit_of_measurement": "W"}, {"unit_of_measurement": "USD/kWh"}, {"unit_of_measurement": "EUR/kWh", "currency": "CHF"}])
def test_ambiguous_units_or_different_currency_are_not_assumed(attributes):
    assert normalize_price(0.3, attributes, "EUR") is None


class MemoryStore:
    saved = None
    writes = 0
    fail_load = False

    def __init__(self, *args):
        pass

    async def async_load(self):
        if self.fail_load:
            raise OSError("disk is not readable")
        return copy.deepcopy(self.saved)

    async def async_save(self, data):
        MemoryStore.saved = copy.deepcopy(data)
        MemoryStore.writes += 1

    def async_delay_save(self, callback, delay):
        assert delay == 0
        MemoryStore.saved = copy.deepcopy(callback())
        MemoryStore.writes += 1


class World:
    def __init__(self, monkeypatch):
        self.now = datetime(2026, 12, 1, 12, tzinfo=PARIS)
        self.mono = 1000.0
        self.states = {}
        self.power_values = {"sensor.grid": (200.0, "W")}
        self.frozen_batteries = set()
        self.batteries = []
        self.controller = SimpleNamespace(
            primary_consumption_sensor="sensor.grid",
            consumption_sensor="sensor.offgrid",
            offgrid_mode_enabled=False,
            meter_inverted=False,
            solar_production_sensor=None,
            coordinators=self.batteries,
            price_sensor=None,
            price_integration_type="nordpool",
            manual_mode_enabled=False,
            ev_charging_pause_enabled=False,
            hourly_balance_enabled=False,
            config_entry=SimpleNamespace(data={
                "savings_import_price_sensor": "sensor.buy",
                "savings_export_price": 0.10,
            }),
        )
        self.hass = SimpleNamespace(
            config=SimpleNamespace(currency="EUR", time_zone="Europe/Paris"),
            states=SimpleNamespace(get=self.states.get),
        )
        self.controller.hass = self.hass
        MemoryStore.saved, MemoryStore.writes, MemoryStore.fail_load = None, 0, False
        monkeypatch.setattr(module, "Store", MemoryStore)
        monkeypatch.setattr(module, "monotonic", lambda: self.mono)
        monkeypatch.setattr(module, "_now", lambda: self.now)
        # HA initializes its shared datetime helpers from config.time_zone.
        monkeypatch.setattr(module.dt_util, "DEFAULT_TIME_ZONE", PARIS)
        self.state("sensor.buy", 0.30, "EUR/kWh")
        self.battery("mix_ac_l3", 1000)
        self.refresh()

    def state(self, entity_id, value, unit=None, *, at=None, attributes=None):
        timestamp = at or self.now
        attrs = dict(attributes or {})
        if unit is not None:
            attrs["unit_of_measurement"] = unit
        old = self.states.get(entity_id)
        changed = old.last_changed if at is None and old is not None and old.state == str(value) else timestamp
        state = State(entity_id, str(value), attrs, last_changed=changed, last_reported=timestamp, last_updated=timestamp)
        self.states[entity_id] = state
        return state

    def battery(self, name, discharge, *, mppt=False, pv=0):
        battery = SimpleNamespace(
            name=name, device_key=name, brand="zendure", dc_pv_connected=False,
            data={"ac_delivered_power": -discharge, "battery_power": 9999},
            is_available=True, battery_manual_mode_enabled=False,
            rs485_user_disabled=False,
            capabilities=SimpleNamespace(has_mppt_pv=mppt, has_solar_telemetry=False),
            _key_update_times={}, apply_power=AsyncMock(), write_control=AsyncMock(),
            commanded_charge_power=-9000,
        )
        if mppt and pv is not None:
            battery.data["solar_power"] = pv
        battery._key_update_times = {key: self.now.astimezone(timezone.utc) for key in battery.data}
        self.batteries.append(battery)
        return battery

    def refresh(self):
        for entity_id, (value, unit) in self.power_values.items():
            self.state(entity_id, value, unit)
        for battery in self.batteries:
            if battery.name not in self.frozen_batteries:
                battery._key_update_times = {key: self.now.astimezone(timezone.utc) for key in battery.data}

    def tracker(self):
        return SavingsTracker(self.hass, self.controller)

    def tick(self, tracker, seconds=10, *, refresh=True):
        self.mono += seconds
        self.now = datetime.fromtimestamp(self.now.timestamp() + seconds, self.now.tzinfo)
        if refresh:
            self.refresh()
        tracker.sample(self.now)

    def run(self, tracker, seconds, *, step=10):
        for _ in range(round(seconds / step)):
            self.tick(tracker, step)


@pytest.fixture
def world(monkeypatch):
    yield World(monkeypatch)
    # The HA plugin verifies globals before monkeypatch's later teardown.
    module.dt_util.set_default_time_zone(timezone.utc)


def test_real_ha_state_and_datetime_ac_timestamps_count_an_hour(world):
    tracker = world.tracker()
    tracker.sample()
    world.run(tracker, 3600, step=60)
    assert tracker.today.paid == pytest.approx(0.06)
    assert tracker.today.without == pytest.approx(0.36)
    assert tracker.total.saving == pytest.approx(0.30)
    assert tracker.covered_s == 3600
    assert tracker.solar_covered_s == 0
    assert tracker.hours_without_data() == 0
    assert tracker.status == "ok"
    assert MemoryStore.writes == 12
    assert MemoryStore.saved["total"]["home_cover"] == pytest.approx(0.30)
    world.batteries[0].apply_power.assert_not_called()
    world.batteries[0].write_control.assert_not_called()


@pytest.mark.parametrize("manual,individual,pause", [(True, False, False), (False, True, False), (False, False, True), (True, True, True)])
def test_manual_and_ev_modes_do_not_remove_physical_trades(world, manual, individual, pause):
    world.controller.manual_mode_enabled = manual
    world.controller.ev_charging_pause_enabled = pause
    world.batteries[0].battery_manual_mode_enabled = individual
    tracker = world.tracker()
    tracker.sample()
    world.run(tracker, 60)
    assert tracker.today.saving == pytest.approx(0.30 / 60)
    world.batteries[0].apply_power.assert_not_called()


def test_backup_port_and_cell_power_never_become_grid_savings(world):
    world.batteries[0].data.update(ac_delivered_power=0, battery_power=-5000, ac_offgrid_power=0, backup_function=0)
    world.refresh()
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    assert tracker.today.saving == 0
    assert tracker.today.paid == pytest.approx(0.2 * 0.3 * 10 / 3600)
    del world.batteries[0].data["ac_delivered_power"]
    world.tick(tracker)
    assert tracker.covered_s == 10
    assert tracker.last_skip_reason == "battery_ac_unavailable"


def test_grid_passthrough_to_eps_cannot_be_charged_to_the_battery(world):
    # 500 W household + 200 W EPS passthrough, cells idle. Depending on the
    # device's AC-meter boundary the 200 W may appear in gridInputPower.
    world.power_values["sensor.grid"] = (700, "W")
    world.batteries[0].data.update(ac_delivered_power=200, battery_power=0, ac_offgrid_power=200, grid_off_mode=0)
    world.refresh()
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    assert tracker.covered_s == 0
    assert tracker.total == Tally()
    assert tracker.last_skip_reason == "backup_power_active"


@pytest.mark.parametrize("mode,power,expected_coverage", [(0, None, 0), (1, None, 0), (2, None, 10), (0, 0, 10), (1, 0, 10)])
def test_eps_zero_or_disabled_allows_counting_but_unknown_armed_port_does_not(world, mode, power, expected_coverage):
    world.batteries[0].data.update(ac_offgrid_power=power, grid_off_mode=mode)
    world.refresh()
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    assert tracker.covered_s == expected_coverage
    if not expected_coverage:
        assert tracker.last_skip_reason == "backup_power_unavailable"


@pytest.mark.parametrize("stamp_kind", ["stale", "future", "missing", "naive", "float"])
def test_bad_ac_timestamps_suspend_both_sides_of_the_comparison(world, stamp_kind):
    battery = world.batteries[0]
    stamp = {
        "stale": world.now - timedelta(seconds=90),
        "future": world.now + timedelta(seconds=90),
        "missing": None,
        "naive": world.now.replace(tzinfo=None),
        "float": world.mono,
    }[stamp_kind]
    battery._key_update_times["ac_delivered_power"] = stamp
    world.frozen_batteries.add(battery.name)
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    assert tracker.total == Tally()
    assert tracker.covered_s == 0
    assert tracker.last_skip_reason == "battery_ac_unavailable"


def test_stale_primary_ac_can_use_another_fresh_measured_ac_source(world):
    battery = world.batteries[0]
    battery.data["ac_power"] = 1000
    battery._key_update_times["ac_delivered_power"] = world.now - timedelta(seconds=100)
    battery._key_update_times["ac_power"] = world.now
    world.frozen_batteries.add(battery.name)
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    assert tracker.today.saving == pytest.approx(0.3 / 360)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "unavailable"])
def test_invalid_ac_or_meter_values_are_not_integrated(world, bad):
    world.batteries[0].data["ac_delivered_power"] = bad
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    assert tracker.covered_s == 0
    world.batteries[0].data["ac_delivered_power"] = -1000
    world.power_values["sensor.grid"] = (bad, "W")
    world.tick(tracker)
    world.tick(tracker)
    assert tracker.covered_s == 0
    assert tracker.today == Tally()


def test_stale_grid_reading_does_not_freeze_a_saving(world):
    del world.power_values["sensor.grid"]
    world.state("sensor.grid", 200, "W", at=world.now - timedelta(seconds=61))
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    assert tracker.covered_s == 0
    assert tracker.last_skip_reason == "grid_sensor_stale"


def test_offgrid_meter_switch_is_not_a_billing_meter_switch(world):
    world.controller.offgrid_mode_enabled = True
    world.controller.offgrid_meter_inverted = True
    world.power_values["sensor.offgrid"] = (9000, "W")
    world.refresh()
    tracker = world.tracker()
    tracker.sample()
    world.run(tracker, 60)
    assert tracker.today.paid == pytest.approx(0.06 / 60)
    assert tracker.diagnostic_snapshot()["sources"]["grid"] == "sensor.grid"


def test_shelly_aggregate_kw_and_inversion_are_applied_once(world):
    world.controller.meter_inverted = True
    world.power_values["sensor.grid"] = (-0.2, "kW")
    # Phase readings are intentionally irrelevant to monetary settlement.
    for phase, watts in (("l1", 2000), ("l2", -1500), ("l3", -300)):
        world.power_values[f"sensor.{phase}"] = (watts, "W")
    world.refresh()
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    assert tracker.today.paid == pytest.approx(0.2 * 0.3 * 10 / 3600)


def test_load_outside_selected_sensor_is_counted_even_when_control_disabled(world):
    world.controller.config_entry.data["excluded_devices"] = [{
        "power_sensor": "sensor.ev", "included_in_consumption": False, "enabled": False,
    }]
    world.power_values.update({"sensor.grid": (-1000, "W"), "sensor.ev": (1, "kW")})
    world.refresh()
    tracker = world.tracker()
    tracker.sample()
    world.run(tracker, 60)
    assert tracker.today.paid == 0
    assert tracker.today.grid_sale == 0
    assert tracker.today.home_cover == pytest.approx(0.3 / 60)


def test_unmeasured_load_outside_selected_meter_makes_scope_incomplete(world):
    world.controller.config_entry.data["excluded_devices"] = [{
        "included_in_consumption": False, "enabled": False, "ev_charger_no_telemetry": True,
    }]
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    assert tracker.covered_s == 0
    assert tracker.last_skip_reason == "unmetered_load_unavailable"


def test_missing_solar_pauses_only_solar_and_does_not_create_zero_pv_triangle(world):
    world.controller.solar_production_sensor = "sensor.solar"
    world.power_values["sensor.solar"] = (1000, "W")
    world.refresh()
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    solar_before = tracker.total.solar_saving
    bare_before = tracker.total.bare
    world.power_values["sensor.solar"] = ("unavailable", "W")
    world.tick(tracker)
    world.tick(tracker)
    assert tracker.covered_s == 30
    assert tracker.solar_covered_s == 10
    assert tracker.partial_s == 20
    assert tracker.total.solar_saving == solar_before
    assert tracker.total.bare == bare_before
    assert tracker.total.saving == pytest.approx(0.3 * 30 / 3600)


def test_internal_aggregate_solar_sensor_cannot_be_fed_back_into_bare_cost(world):
    world.controller.solar_production_sensor = "sensor.omnibattery_solar_power"
    world.power_values["sensor.omnibattery_solar_power"] = (3000, "W")
    world.refresh()
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    assert tracker.covered_s == 10
    assert tracker.solar_covered_s == 0


def test_two_mixpro_with_zero_dc_and_mix_ac_work_with_external_enphase(world):
    world.battery("mix_pro_l1", 400, mppt=True, pv=0)
    world.battery("mix_pro_l2", 600, mppt=True, pv=0)
    world.controller.solar_production_sensor = "sensor.enphase"
    world.power_values["sensor.enphase"] = (1000, "W")
    world.refresh()
    tracker = world.tracker()
    tracker.sample()
    world.run(tracker, 60)
    assert tracker.covered_s == tracker.solar_covered_s == 60
    assert tracker.today.saving == pytest.approx(2 * 0.3 / 60)
    assert tracker.today.solar_saving == pytest.approx(0.3 / 60)
    assert tracker.diagnostic_snapshot()["dc_coupled_batteries"] == ["mix_pro_l1", "mix_pro_l2"]


@pytest.mark.parametrize("pv,reason", [(1000, "battery_dc_pv_active"), (None, "battery_dc_pv_unavailable"), (float("nan"), "battery_dc_pv_unavailable")])
def test_dc_solar_is_not_falsely_labelled_as_storage_saving(world, pv, reason):
    # Zendure's coordinator dc_pv_connected=False is not an installation fact.
    world.battery("mix_pro", 800, mppt=True, pv=pv)
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    assert tracker.covered_s == 0
    assert tracker.last_skip_reason == reason


def test_unknown_export_and_explicit_zero_export_are_different(world):
    world.controller.config_entry.data.pop("savings_export_price")
    world.controller.export_price_sensor = "sensor.legacy_export"
    world.state("sensor.legacy_export", 1, "EUR/kWh")
    world.power_values["sensor.grid"] = (-500, "W")
    world.refresh()
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    assert tracker.covered_s == 0
    assert tracker.last_skip_reason == "export_price_unavailable"
    assert tracker.diagnostic_snapshot()["export_valuation"] == "unknown"
    world.controller.config_entry.data["savings_export_price"] = 0
    world.tick(tracker)  # close the tariff configuration boundary
    world.tick(tracker)
    assert tracker.covered_s == 10
    assert tracker.today.paid == 0
    assert tracker.today.saving == pytest.approx(0.5 * 0.3 * 10 / 3600)


def test_export_sensor_has_priority_and_failure_does_not_fall_back_to_fixed(world):
    world.controller.config_entry.data["savings_export_price_sensor"] = "sensor.sell"
    world.state("sensor.sell", -10, "ct/kWh")
    world.power_values["sensor.grid"] = (-500, "W")
    world.refresh()
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    assert tracker.today.paid == pytest.approx(0.5 * 0.1 * 10 / 3600)
    assert tracker.diagnostic_snapshot()["export_price"] == -0.1
    world.state("sensor.sell", "unavailable", "ct/kWh")
    world.tick(tracker)
    assert tracker.covered_s == 10


def test_current_tempo_price_remains_authoritative_for_sixteen_hours(world):
    world.now = datetime(2026, 12, 1, 6, tzinfo=PARIS)
    world.state("sensor.buy", 0.40, "EUR/kWh")
    world.refresh()
    tracker = world.tracker()
    tracker.sample()
    world.run(tracker, 16 * 3600, step=60)
    assert tracker.covered_s == 16 * 3600
    assert tracker.today.saving == pytest.approx(16 * 0.4)


@pytest.mark.parametrize("hour,new_price", [(6, 0.40), (22, 0.10)])
def test_tariff_change_inside_an_interval_is_split_at_ha_change_time(world, hour, new_price):
    world.now = datetime(2026, 12, 1, hour - 1, 59, 50, tzinfo=PARIS)
    world.state("sensor.buy", 0.30, "EUR/kWh", at=world.now - timedelta(hours=5))
    world.refresh()
    tracker = world.tracker()
    tracker.sample()
    boundary = world.now + timedelta(seconds=10)
    world.state("sensor.buy", new_price, "EUR/kWh", at=boundary)
    world.tick(tracker, 20)
    assert tracker.today.saving == pytest.approx((0.3 + new_price) * 10 / 3600)
    assert tracker.covered_s == 20


def test_explicit_expired_price_validity_is_respected(world):
    world.state("sensor.buy", 0.3, "EUR/kWh", attributes={"valid_until": (world.now - timedelta(seconds=1)).isoformat()})
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    assert tracker.covered_s == 0
    assert tracker.last_skip_reason == "import_price_unavailable"


def test_time_slot_without_a_real_price_cannot_value_power(world):
    world.controller.config_entry.data.pop("savings_import_price_sensor")
    world.controller.predictive_charging_mode = "time_slot"
    world.controller._pricing_mgr = SimpleNamespace(
        _time_slot_price_slots_for_horizon=lambda *a: [PriceSlot(world.now, world.now + timedelta(hours=1), 0.0)],
        _get_current_price=lambda: None,
    )
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    assert tracker.covered_s == 0
    assert tracker.last_skip_reason == "import_price_unavailable"


def test_predictive_provider_slots_are_normalized_and_expire(world):
    world.controller.config_entry.data.pop("savings_import_price_sensor")
    world.controller.price_sensor = "sensor.nordpool"
    end = world.now + timedelta(seconds=20)
    world.state("sensor.nordpool", 30, "EUR/kWh", attributes={
        "currency": "EUR", "price_in_cents": True, "unit": "kWh",
        "raw_today": [{"start": world.now, "end": end, "value": 30}],
    })
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    assert tracker.today.saving == pytest.approx(0.3 * 10 / 3600)
    world.tick(tracker, 20)
    assert tracker.covered_s == 10
    assert tracker.diagnostic_snapshot()["price_reasons"]["import"] == "price_slot_unavailable"


@pytest.mark.parametrize("dedicated", [True, False])
@pytest.mark.parametrize("raw,unit,energy_unit", [(30, "EUR/kWh", "kWh"), (30000, "EUR/MWh", "MWh")])
def test_hacs_nordpool_current_scalar_scales_cents_and_energy_once(world, dedicated, raw, unit, energy_unit):
    if not dedicated:
        world.controller.config_entry.data.pop("savings_import_price_sensor")
        world.controller.price_sensor = "sensor.buy"
    world.state("sensor.buy", raw, unit, attributes={
        "currency": "EUR", "price_in_cents": True, "unit": energy_unit,
    })
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    assert tracker.today.saving == pytest.approx(0.3 * 10 / 3600)
    assert tracker.diagnostic_snapshot()["import_price"] == pytest.approx(0.3)


def test_midnight_and_month_boundary_split_the_actual_interval(world):
    world.now = datetime(2026, 12, 31, 23, 59, 50, tzinfo=PARIS)
    world.refresh()
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker, 20)
    assert tracker.today_date == "2027-01-01"
    assert tracker.today.saving == pytest.approx(0.3 * 10 / 3600)
    assert tracker.months["2026-12"].saving == pytest.approx(0.3 * 10 / 3600)
    assert tracker.months["2027-01"].saving == pytest.approx(0.3 * 10 / 3600)
    assert tracker.month_coverage["2027-01"]["covered_s"] == 10
    assert tracker.total_covered_s == 20


@pytest.mark.parametrize("start,expected_hours", [(datetime(2026, 3, 29, tzinfo=PARIS), 23), (datetime(2026, 10, 25, tzinfo=PARIS), 25)])
def test_full_paris_civil_day_counts_23_or_25_real_hours(world, start, expected_hours):
    world.now = start
    world.state("sensor.buy", 0.30, "EUR/kWh", at=start - timedelta(days=1))
    world.refresh()
    tracker = world.tracker()
    tracker.sample()
    world.run(tracker, expected_hours * 3600, step=60)
    assert tracker.total.saving == pytest.approx(expected_hours * 0.3)
    assert tracker.total_covered_s == expected_hours * 3600
    assert tracker.today_date == (start.date() + timedelta(days=1)).isoformat()
    assert tracker.covered_s == 0
    assert tracker.hours_without_data() == 0


def test_ha_timezone_wins_over_paris_and_execution_host(world):
    world.hass.config.time_zone = "UTC"
    world.now = datetime(2026, 12, 31, 23, 59, 50, tzinfo=timezone.utc)
    world.refresh()
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker, 20)
    assert tracker.today_date == "2027-01-01"
    assert tracker.month_coverage["2026-12"]["covered_s"] == 10
    assert tracker.month_coverage["2027-01"]["covered_s"] == 10
    assert tracker.diagnostic_snapshot()["timezone"] == "UTC"


def test_timezone_change_closes_interval_and_does_not_rebucket_old_month(world):
    world.now = datetime(2027, 1, 1, 0, 30, tzinfo=PARIS)
    world.refresh()
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    previous_total = tracker.total.saving
    world.hass.config.time_zone = "UTC"
    world.tick(tracker)
    assert tracker.covered_s == 0
    assert tracker.today_date == "2026-12-31"
    assert tracker.total.saving == previous_total
    assert tracker.month_coverage["2027-01"]["covered_s"] == 10
    world.tick(tracker)
    assert tracker.month_coverage["2026-12"]["covered_s"] == 10


def test_gap_and_clock_reversal_are_not_integrated(world):
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker, 120)
    assert tracker.total_covered_s == 0
    assert tracker.last_skip_reason == "sample_gap_or_clock_change"
    world.now -= timedelta(minutes=5)
    world.tick(tracker)
    assert tracker.total_covered_s == 0


def test_hourly_control_net_balance_does_not_change_french_settlement(world):
    world.controller.hourly_balance_enabled = True
    tracker = world.tracker()
    tracker.sample()
    world.run(tracker, 60)
    assert tracker.today.saving == pytest.approx(0.3 / 60)
    assert tracker.net_balance is False
    assert tracker.diagnostic_snapshot()["settlement"] == "instantaneous_net_grid"


async def test_restart_preserves_totals_months_and_skips_downtime(world):
    tracker = world.tracker()
    tracker.sample()
    world.run(tracker, 60)
    await tracker.async_save()
    world.now += timedelta(hours=2)
    world.mono += 7200
    world.refresh()
    restored = world.tracker()
    await restored.async_load()
    assert restored.today == tracker.today
    assert restored.total == tracker.total
    assert restored.month_coverage == tracker.month_coverage
    restored.sample()
    assert restored.total_covered_s == 60
    world.tick(restored)
    assert restored.total_covered_s == 70
    assert restored.hours_without_data() == pytest.approx(2)


async def test_tariff_configuration_reload_keeps_earlier_money(world):
    tracker = world.tracker()
    tracker.sample()
    world.run(tracker, 60)
    await tracker.async_save()
    world.controller.config_entry.data["savings_import_price_sensor"] = "sensor.new_buy"
    world.state("sensor.new_buy", 0.60, "EUR/kWh")
    restored = world.tracker()
    await restored.async_load()
    restored.sample()
    world.run(restored, 60)
    assert restored.total.saving == pytest.approx((0.3 + 0.6) / 60)


async def test_next_day_restore_keeps_months_but_no_yesterday_daily_amount(world):
    tracker = world.tracker()
    tracker.sample()
    world.run(tracker, 60)
    await tracker.async_save()
    world.now += timedelta(days=1)
    restored = world.tracker()
    await restored.async_load()
    assert restored.today == Tally()
    assert restored.total == tracker.total
    assert restored.months == tracker.months


async def test_timezone_change_at_restart_keeps_historical_month_assignment(world):
    world.now = datetime(2027, 1, 1, 0, 30, tzinfo=PARIS)
    world.refresh()
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    await tracker.async_save()
    world.hass.config.time_zone = "UTC"
    restored = world.tracker()
    await restored.async_load()
    assert restored.today == Tally()
    assert restored.today_date == "2026-12-31"
    assert restored.months["2027-01"].saving == tracker.total.saving


async def test_currency_change_preserves_file_without_mixing_values(world):
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    await tracker.async_save()
    original = copy.deepcopy(MemoryStore.saved)
    world.hass.config.currency = "USD"
    restored = world.tracker()
    await restored.async_load()
    restored.sample()
    world.run(restored, 360, step=60)
    await restored.async_save()
    assert restored.status == "stored_currency_mismatch"
    assert restored.total == Tally()
    assert MemoryStore.saved == original


async def test_unreadable_storage_is_never_overwritten_with_zeroes(world):
    MemoryStore.saved = {"valuable": "unreadable file must remain intact"}
    original = copy.deepcopy(MemoryStore.saved)
    MemoryStore.fail_load = True
    tracker = world.tracker()
    await tracker.async_load()
    world.run(tracker, 360, step=60)
    await tracker.async_save()
    assert MemoryStore.saved == original
    assert tracker.status == "storage_load_failed"


async def test_nonfinite_persisted_numbers_are_sanitized(world):
    tracker = world.tracker()
    tracker.sample()
    world.tick(tracker)
    await tracker.async_save()
    MemoryStore.saved["today"]["paid"] = float("nan")
    MemoryStore.saved["covered_s"] = float("inf")
    MemoryStore.saved["month_coverage"]["2026-12"]["partial_s"] = float("nan")
    restored = world.tracker()
    await restored.async_load()
    assert restored.today.paid == 0
    assert restored.covered_s == 0
    assert restored.month_coverage["2026-12"]["partial_s"] == 0
    json.dumps(restored.diagnostic_snapshot(), allow_nan=False)


async def test_real_home_assistant_store_round_trip(hass, monkeypatch):
    """The real HA storage path preserves amounts and does not restore a sample."""
    hass.config.time_zone = "Europe/Paris"
    hass.config.currency = "EUR"
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(module, "_now", lambda: now)
    controller = SimpleNamespace(config_entry=SimpleNamespace(data={}), coordinators=[])
    tracker = SavingsTracker(hass, controller)
    tracker.total = Tally(paid=-0.2, without=0.3)
    tracker.today_date = now.astimezone(PARIS).date().isoformat()
    tracker.today_started = now.astimezone(PARIS)
    tracker.today = Tally(paid=0.1, without=0.3)
    tracker.total_covered_s = tracker.covered_s = 10
    tracker.since = tracker.today_date
    await tracker.async_save()
    restored = SavingsTracker(hass, controller)
    await restored.async_load()
    assert restored.total.saving == pytest.approx(0.5)
    assert restored.today.saving == pytest.approx(0.2)
    assert restored.covered_s == 10
    assert restored._last is None
