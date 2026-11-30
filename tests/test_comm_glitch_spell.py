"""A short write glitch must not raise "battery not delivering" (#945).

A ``modbus_write_failed`` exclusion opens the non-delivery spell the Repair is
timed from. Only a real delivery used to end it, so a battery that was idle or
waiting its turn in the rotation kept the spell open while every later write
went through, and the Repair fired 30 minutes later on a healthy battery.
"""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.util import dt as dt_util

from custom_components.omnibattery import ChargeDischargeController
from custom_components.omnibattery.drivers import SetpointResult
from custom_components.omnibattery.tracking import non_responsive_tracker as nrt
from custom_components.omnibattery.tracking.non_responsive_tracker import (
    NON_DELIVERY_REPAIR_AFTER_S,
    NonResponsiveTracker,
)
from tests.test_set_battery_power_skip import _Coord, _SlowCoordFake, _controller, _ok

IDLE = {"force_mode": 0, "set_charge_power": 0, "set_discharge_power": 0}


def _comm_excluded(coord):
    tracker = NonResponsiveTracker(fail_threshold=3)
    for _ in range(3):
        tracker.record_comm_failure(coord, "modbus_write_failed")
    assert tracker.is_excluded(coord) is True
    info = tracker.batteries[coord]
    info["degraded_since"] = dt_util.utcnow() - timedelta(
        seconds=NON_DELIVERY_REPAIR_AFTER_S + 60
    )
    return tracker


def _controller_with(tracker):
    ctrl = _controller()
    ctrl._non_responsive = tracker
    return ctrl


async def test_a_successful_idle_write_ends_a_comm_glitch_spell():
    coord = _Coord({"force_mode": 2, "set_charge_power": 0, "set_discharge_power": 800})
    coord.apply_power = AsyncMock(return_value=_ok(0))
    tracker = _comm_excluded(coord)
    ctrl = _controller_with(tracker)

    assert await ChargeDischargeController._set_battery_power(ctrl, coord, 0, 0)

    coord.apply_power.assert_called()
    assert tracker.batteries[coord]["degraded_since"] is None


async def test_an_idle_battery_already_at_its_set_points_ends_the_spell():
    coord = _Coord(dict(IDLE))
    tracker = _comm_excluded(coord)
    ctrl = _controller_with(tracker)

    assert await ChargeDischargeController._set_battery_power(ctrl, coord, 0, 0)

    coord.apply_power.assert_not_called()
    assert tracker.batteries[coord]["degraded_since"] is None


async def test_a_failing_write_keeps_the_spell():
    coord = _Coord({"force_mode": 2, "set_charge_power": 0, "set_discharge_power": 800})
    coord.apply_power = AsyncMock(
        return_value=SetpointResult(
            ok=False, net_power_w=0, confirmed=False,
            failure_reason="modbus_write_failed",
        )
    )
    coord._is_shutting_down = False
    tracker = _comm_excluded(coord)
    ctrl = _controller_with(tracker)

    assert not await ChargeDischargeController._set_battery_power(ctrl, coord, 0, 0)

    assert tracker.batteries[coord]["degraded_since"] is not None


def test_a_working_link_does_not_end_a_non_delivery_spell():
    """A write that goes through says nothing about power flowing (#452)."""
    coord = _Coord(dict(IDLE))
    tracker = NonResponsiveTracker(fail_threshold=3)
    for _ in range(6):
        tracker.record_non_delivery(coord, 1625, 5)
    assert tracker.is_excluded(coord) is True

    tracker.record_write_ok(coord)

    assert tracker.batteries[coord]["degraded_since"] is not None


def test_an_isolated_earlier_non_delivery_does_not_pin_a_comm_spell():
    coord = _Coord(dict(IDLE))
    tracker = NonResponsiveTracker(fail_threshold=3)
    tracker.record_non_delivery(coord, 1625, 5)
    for _ in range(2):
        tracker.record_comm_failure(coord, "modbus_write_failed")
    assert tracker.is_excluded(coord) is True

    tracker.record_write_ok(coord)

    assert tracker.batteries[coord]["degraded_since"] is None


def test_a_comm_failure_inside_a_non_delivery_spell_keeps_it():
    coord = _Coord(dict(IDLE))
    tracker = NonResponsiveTracker(fail_threshold=3)
    for _ in range(6):
        tracker.record_non_delivery(coord, 1625, 5)
    tracker.record_comm_failure(coord, "modbus_write_failed")

    tracker.record_write_ok(coord)

    assert tracker.batteries[coord]["degraded_since"] is not None


async def test_a_successful_write_only_cycle_ends_a_comm_glitch_spell():
    """Zendure skips per-command readback, but a successful HTTP write counts."""
    coord = _SlowCoordFake({"force_mode": 2, "set_charge_power": 0, "set_discharge_power": 800})
    coord.apply_power = AsyncMock(return_value=_ok(0, confirmed=False))
    tracker = _comm_excluded(coord)
    ctrl = _controller_with(tracker)

    assert await ChargeDischargeController._set_battery_power(ctrl, coord, 0, 0)

    coord.apply_power.assert_awaited_once_with(0, read_back=False)
    assert tracker.batteries[coord]["degraded_since"] is None


def test_successful_communication_does_not_change_exclusion_or_cooldown():
    coord = _Coord(dict(IDLE))
    tracker = _comm_excluded(coord)
    before = dict(tracker.batteries[coord])

    tracker.record_write_ok(coord)

    assert tracker.batteries[coord] == {**before, "degraded_since": None}
    assert tracker.is_excluded(coord)


def test_non_delivery_during_a_comm_spell_requires_real_delivery():
    coord = _Coord(dict(IDLE))
    tracker = _comm_excluded(coord)
    since = tracker.batteries[coord]["degraded_since"]
    tracker.record_non_delivery(coord, 600, 0)

    tracker.record_write_ok(coord)

    assert tracker.batteries[coord]["degraded_since"] == since
    assert tracker.batteries[coord]["delivery_fault"] is True


def test_real_delivery_resets_fault_type_for_the_next_comm_spell():
    coord = _Coord(dict(IDLE))
    tracker = _comm_excluded(coord)
    tracker.record_non_delivery(coord, 600, 0)
    tracker.clear(coord, delivering=True)
    for _ in range(3):
        tracker.record_comm_failure(coord, "http_write_failed")

    tracker.record_write_ok(coord)

    assert tracker.batteries[coord]["degraded_since"] is None
    assert tracker.batteries[coord]["delivery_fault"] is False


def test_a_recovered_comm_spell_resolves_an_already_raised_repair(monkeypatch):
    coord = _Coord(dict(IDLE))
    tracker = _comm_excluded(coord)
    registry = MagicMock()
    monkeypatch.setattr(nrt, "ir", registry)
    hass = object()
    tracker.update_repairs(hass, "entry1")
    registry.async_create_issue.assert_called_once()

    tracker.record_write_ok(coord)
    tracker.update_repairs(hass, "entry1")
    tracker.update_repairs(hass, "entry1")

    registry.async_delete_issue.assert_called_once_with(
        hass, "omnibattery", f"battery_not_delivering_entry1_{coord.device_key}"
    )


def _phase_controller():
    """Use the real shared writer and its phase ownership boundary."""
    coordinates = {phase: _Coord(dict(IDLE)) for phase in ("L1", "L2", "L3")}
    tracker = NonResponsiveTracker(fail_threshold=3)
    for phase, coord in coordinates.items():
        coord.name = f"BAT_{phase}"
        for _ in range(3):
            tracker.record_comm_failure(coord, "http_write_failed")
    ctrl = _controller_with(tracker)
    ctrl._phase_runtime = SimpleNamespace(
        active_batteries={coord.name for coord in coordinates.values()},
        by_phase={
            phase: SimpleNamespace(enabled=True, battery_key=coord.name)
            for phase, coord in coordinates.items()
        },
    )
    return ctrl, tracker, coordinates


@pytest.mark.parametrize("phase", ("L1", "L2", "L3"))
async def test_phase_recovery_only_clears_its_own_communication_fault(phase):
    ctrl, tracker, coordinates = _phase_controller()
    other_faults = {
        key: dict(tracker.batteries[coord])
        for key, coord in coordinates.items() if key != phase
    }

    assert await ChargeDischargeController._set_battery_power(
        ctrl, coordinates[phase], 0, 0, owner=f"phase:{phase}"
    )

    assert tracker.batteries[coordinates[phase]]["degraded_since"] is None
    for key, before in other_faults.items():
        assert tracker.batteries[coordinates[key]] == before


@pytest.mark.parametrize("phase", ("L1", "L2", "L3"))
@pytest.mark.parametrize("takeover", ("ev_charging_pause_enabled", "manual_mode_enabled"))
async def test_rejected_phase_write_does_not_claim_communication_recovery(phase, takeover):
    ctrl, tracker, coordinates = _phase_controller()
    coord = coordinates[phase]
    setattr(ctrl, takeover, True)
    before = dict(tracker.batteries[coord])

    assert not await ChargeDischargeController._set_battery_power(
        ctrl, coord, 600, 0, owner=f"phase:{phase}"
    )

    coord.apply_power.assert_not_awaited()
    assert tracker.batteries[coord] == before
