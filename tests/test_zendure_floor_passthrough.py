"""A SolarFlow 2400 Pro at its minimum SOC passes its own panels to the house (#848).

At the floor the battery was commanded 0 W, so its panel power charged it or
was lost while the house imported. On hardware a small discharge command at
the floor sends that power straight to the house with the SOC held where it is.
The controller keeps the battery in the discharge pool there, capped at what
its panels give, and only there.

Driven through the real blocker registry, availability, per-battery limit and
load sharing; only the managers around them are stubbed.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace, MethodType

import pytest

from custom_components.omnibattery import ChargeDischargeController
from custom_components.omnibattery.control.power_distribution import PowerDistribution
from custom_components.omnibattery.control.phase_runtime import PhaseRuntime
from custom_components.omnibattery.control.solar_passthrough import floor_passthrough_w
from custom_components.omnibattery.drivers.zendure import (
    ZENDURE_MODEL_2400AC_PRO,
    ZendureLocalDriver,
)
from tests.conftest import FakeCoordinator


class _ProCoord(FakeCoordinator):
    """A coordinator whose driver is a real (unconnected) SolarFlow 2400 Pro."""

    _driver = ZendureLocalDriver("192.0.2.48", model=ZENDURE_MODEL_2400AC_PRO)

    @property
    def driver(self):
        return self._driver


def _pro(soc=10, solar=122):
    return _ProCoord(
        name="pro", max_discharge_power=2400, min_soc=10,
        data={"battery_soc": soc, "solar_power": solar, "battery_power": 0},
    )


def _controller(coords, *, min_discharge_power=0):
    identity = lambda coordinator, limit: limit  # noqa: E731
    ctrl = ChargeDischargeController.__new__(ChargeDischargeController)
    ctrl.__dict__.update(
        coordinators=list(coords),
        _global_discharge_blockers={},
        _battery_discharge_blockers={},
        _non_responsive=SimpleNamespace(is_excluded=lambda c: False),
        _is_backup_function_active=lambda c: False,
        _is_manual_slot_owned=lambda c: False,
        _get_active_slot=lambda c, direction="any": None,
        _temp_limit_mgr=SimpleNamespace(apply_discharge_limit=identity),
        _apply_slot_power_ceiling=lambda c, is_charging, limit: limit,
        enable_system_power_limits=False,
        min_discharge_power=min_discharge_power,
        _active_charge_batteries=[],
        _active_discharge_batteries=[],
        _phase_power_limiter=None,
    )
    ctrl._power_distribution = PowerDistribution(
        SimpleNamespace(), SimpleNamespace(data={}), ctrl
    )
    return ctrl


def _discharge(ctrl, demand_w):
    """One discharge step of the PD loop: floor blockers, pool, clamp, split."""
    ctrl._refresh_battery_discharge_limit_blocks()
    available = ctrl._get_available_batteries(is_charging=False)
    demand = min(demand_w, ctrl._effective_system_capacity(available, is_charging=False))
    pd = ctrl._power_distribution
    selected = pd._select_batteries_for_operation(demand, available, False)
    return pd._distribute_power_by_limits(demand, selected, False)


def test_at_the_floor_the_panels_cover_the_house():
    """Solar 122 W, house importing 320 W: 102 W through (100 W after 5 W rounding)."""
    pro = _pro(solar=122)
    ctrl = _controller([pro])
    assert _discharge(ctrl, 320) == {pro: 100}
    assert ctrl._battery_power_limit(pro, False) == 102


def test_passthrough_never_exceeds_the_house_demand():
    """Solar 500 W, house 300 W: 300 W, nothing exported."""
    pro = _pro(solar=500)
    assert _discharge(_controller([pro]), 300) == {pro: 300}


@pytest.mark.parametrize(
    ("solar", "min_discharge_power"),
    [(0, 0), (None, 0), (122, 150)],
    ids=["no-sun", "no-reading", "below-pd-minimum"],
)
def test_no_usable_panel_power_keeps_the_floor_at_zero(solar, min_discharge_power):
    # Positive control: the same battery with sun passes through.
    sunny = _pro(solar=500)
    assert _discharge(_controller([sunny]), 320) == {sunny: 320}

    pro = _pro(solar=solar)
    assert _discharge(_controller([pro], min_discharge_power=min_discharge_power), 320) == {}


@pytest.mark.parametrize(
    ("source", "per_battery"),
    [
        ("price_discharge", False),
        ("time_slot_discharge", True),
        ("ev_charging", False),
        ("user_battery_discharge_disabled", True),
    ],
)
def test_another_block_keeps_the_floor_at_zero(source, per_battery):
    pro = _pro(solar=500)
    ctrl = _controller([pro])
    assert _discharge(ctrl, 320) == {pro: 320}  # positive control

    ctrl.set_discharge_block(source, source, coordinator=pro if per_battery else None)
    assert _discharge(ctrl, 320) == {}


def test_below_the_floor_the_panels_recharge_it():
    pro = _pro(soc=10, solar=500)
    ctrl = _controller([pro])
    assert _discharge(ctrl, 320) == {pro: 320}  # positive control: at the floor

    pro.data["battery_soc"] = 9
    assert _discharge(ctrl, 320) == {}


def test_re_entry_band_keeps_the_cap():
    """Panels nudging the SOC 1 % above the floor keep it capped, not released."""
    pro = _pro(soc=10, solar=122)
    ctrl = _controller([pro])
    assert _discharge(ctrl, 320) == {pro: 100}
    pro.data["battery_soc"] = 11
    assert _discharge(ctrl, 320) == {pro: 100}


def test_a_refused_passthrough_backs_off():
    """A unit that did not deliver at the floor (_check_non_delivery) stays out."""
    pro = _pro(solar=500)
    ctrl = _controller([pro])
    assert _discharge(ctrl, 320) == {pro: 320}  # positive control
    pro._discharge_refused_soc = 10
    assert _discharge(ctrl, 320) == {}


def test_passthrough_with_idle_cells_is_not_a_non_delivery():
    """The cells read ~0 W while the AC port carries the panels to the house."""
    pro = _pro(solar=122)
    pro.data["ac_delivered_power"] = -100  # AC port out, battery_power 0
    calls = []
    ctrl = _controller([pro])
    ctrl._high_soc_taper_started = {}
    ctrl._non_responsive = SimpleNamespace(
        clear=lambda c: calls.append("clear"),
        record_non_delivery=lambda *a, **k: calls.append("record"),
    )
    asyncio.run(ctrl._check_non_delivery(pro, 100, 0, attempt=0))
    assert calls == ["clear"]


@pytest.mark.parametrize("soc", [None, float("nan"), float("inf"), True])
def test_missing_or_invalid_soc_never_grants_passthrough(soc):
    pro = _pro(soc=soc, solar=500)
    assert floor_passthrough_w(_controller([pro]), pro) is None


def test_slot_minimum_soc_override_cannot_be_bypassed():
    pro = _pro(soc=10, solar=500)
    ctrl = _controller([pro])
    assert floor_passthrough_w(ctrl, pro) == 480
    ctrl._effective_discharge_min_soc = lambda _c: (20.0, "slot_min_soc")
    assert floor_passthrough_w(ctrl, pro) is None


def test_passthrough_expires_at_the_top_of_the_reentry_band():
    from custom_components.omnibattery.const import DISCHARGE_MIN_SOC_REENTRY_MARGIN

    pro = _pro(soc=10, solar=122)
    ctrl = _controller([pro])
    pro._discharge_min_soc_latched = True
    pro.data["battery_soc"] = 10 + DISCHARGE_MIN_SOC_REENTRY_MARGIN
    assert floor_passthrough_w(ctrl, pro) is None


@pytest.mark.parametrize("phase", ["L1", "L2", "L3"])
@pytest.mark.parametrize("blocker", [None, "weekly_schedule", "price_reserve", "ev_charging"])
async def test_independent_phase_owner_respects_passthrough_and_other_blocks(phase, blocker):
    """The real phase dispatcher applies the same per-battery solar ceiling.

    Each phase can only serve its own import. Weekly/reserve/EV holds remain
    authoritative even when panels are producing at the battery's SOC floor.
    """
    pro = _pro(soc=10, solar=122)
    pro.data["battery_total_energy"] = 5.12
    ctrl = _controller([pro])
    ctrl._global_charge_blockers = {}
    ctrl._battery_charge_blockers = {}
    ctrl.manual_mode_enabled = False
    ctrl.ev_charging_pause_enabled = False
    ctrl._temp_limit_mgr.apply_temperature_limit = lambda _c, limit: limit
    ctrl._max_soc_mgr = SimpleNamespace(apply_charge_taper=lambda _c, limit: limit)
    ctrl.config_entry = SimpleNamespace(entry_id="floor_phase", data={
        "phase_pd_channels": [{
            "phase": phase, "battery": pro.name, "grid_sensor": "sensor.phase",
            "enabled": True,
        }],
    })
    ctrl.hass = SimpleNamespace(states=SimpleNamespace(get=lambda _id: SimpleNamespace(
        state="320", attributes={"unit_of_measurement": "W"},
        last_reported=datetime.now(timezone.utc),
    )))
    writes = []

    async def write(_self, battery, charge, discharge, *, owner, force_write=False):
        writes.append((battery.name, charge, discharge, owner))
        # This accepted transport double implements the production writer's
        # final-command receipt contract; a bare bool is not an ACK anymore.
        runtime.record_accepted_command(owner, battery, charge - discharge)
        return True

    ctrl._set_battery_power = MethodType(write, ctrl)
    ctrl._refresh_battery_discharge_limit_blocks()
    if blocker:
        ctrl.set_discharge_block(blocker, blocker, coordinator=pro)
    runtime = PhaseRuntime(ctrl)
    await runtime.run()
    runtime.manager.planner.states[pro.name].last_command_at -= 6
    await runtime.run()
    assert all(name == pro.name and owner == f"phase:{phase}" for name, _, _, owner in writes)
    if blocker:
        assert all(charge == discharge == 0 for _, charge, discharge, _ in writes)
    else:
        assert 0 < writes[-1][2] <= 102
        assert writes[-1][1] == 0
        # A solar-driven SOC rebound must not admit cell discharge once the
        # panels stop. Phase PD does not call the fleet availability selector.
        pro.data["battery_soc"] = 11
        for unavailable_solar in (0, None):
            pro.data["solar_power"] = unavailable_solar
            ctrl._refresh_battery_discharge_limit_blocks()
            await runtime.run()
            assert writes[-1][1:3] == (0, 0)
            assert "min_soc" in ctrl.get_discharge_blockers(pro)

    ctrl.ev_charging_pause_enabled = True
    before_pause = len(writes)
    await runtime.run()
    assert all(charge == discharge == 0 for _, charge, discharge, _ in writes[before_pause:])
