"""A poll must preserve a newer command without treating its echo as telemetry."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from custom_components.omnibattery.drivers import SetpointResult
from custom_components.omnibattery.drivers.base import ReadGroup
from custom_components.omnibattery.infra.coordinator import (
    MarstekVenusDataUpdateCoordinator as Coordinator,
)
from tests.test_coordinator_critical_telemetry import _coordinator


async def _poll_with_commands(*, write_behind, powers=(-265,), failure=None):
    device = {"force_mode": 0, "set_charge_power": 0, "set_discharge_power": 0}
    reading, answer = asyncio.Event(), asyncio.Event()
    setpoints = ReadGroup("high", tuple(device))
    other = ReadGroup("high", ("battery_soc",))

    async def read_telemetry(keys):
        snapshot = dict(device) if "force_mode" in keys else {"battery_soc": 80}
        if (write_behind == "setpoints") == ("force_mode" in keys):
            reading.set()
            await answer.wait()
        return snapshot

    async def apply_setpoint(net, read_back=True):
        if failure == "exception":
            raise OSError("Simulated transport failure")
        if failure:
            return SetpointResult(
                ok=failure == "feedback_timeout", net_power_w=net, confirmed=False,
                applied={"force_mode": 2}, failure_reason=failure,
            )
        device.update(
            force_mode=1 if net > 0 else 2 if net < 0 else 0,
            set_charge_power=max(0, net), set_discharge_power=max(0, -net),
        )
        # Deliberately distinguish the optimistic echo from the later read.
        echo = {**device, "set_discharge_power": 999 if net < 0 else 0}
        return SetpointResult(ok=True, net_power_w=net, confirmed=False, applied=echo)

    coordinator, _ = _coordinator(critical_succeeds=True)
    coordinator.driver.read_groups = (
        [setpoints, other] if write_behind == "setpoints" else [other, setpoints]
    )
    coordinator.driver.read_telemetry = read_telemetry
    coordinator.driver.apply_setpoint = apply_setpoint
    coordinator._def_by_key.update({key: {"key": key} for key in device})
    coordinator.data = {**device, "battery_soc": 75}
    old_stamp = datetime(2026, 12, 1, tzinfo=timezone.utc)
    coordinator._key_update_times = dict.fromkeys(coordinator.data, old_stamp)
    coordinator.max_charge_power = coordinator.max_discharge_power = 3000

    async def write():
        for power in powers:
            await Coordinator.apply_power(coordinator, power, read_back=False)

    async def run():
        poll = asyncio.create_task(Coordinator._async_update_data(coordinator))
        await reading.wait()
        writer = asyncio.create_task(write())
        await asyncio.sleep(0)  # put the writer behind the read lock
        answer.set()
        await asyncio.gather(poll, writer)

    await asyncio.wait_for(run(), timeout=3)
    return device, coordinator, old_stamp


@pytest.mark.parametrize("power", [-265, 3000])
async def test_poll_cannot_undo_a_command_made_after_its_setpoint_read(power):
    device, coordinator, _ = await _poll_with_commands(
        write_behind="setpoints", powers=(power,),
    )
    assert coordinator.data["force_mode"] == device["force_mode"]
    key = "set_discharge_power" if power < 0 else "set_charge_power"
    assert coordinator.data[key] == (999 if power < 0 else power)
    assert coordinator.data["battery_soc"] == 80


async def test_rejected_old_read_does_not_stamp_the_command_echo_as_telemetry():
    _, coordinator, old_stamp = await _poll_with_commands(write_behind="setpoints")
    assert "force_mode" not in coordinator._key_update_times
    assert "set_discharge_power" not in coordinator._key_update_times
    assert coordinator._key_update_times["battery_soc"] > old_stamp
    assert not Coordinator.readings_from_same_poll(
        coordinator, "force_mode", "battery_soc",
    )


async def test_read_taken_after_the_command_still_wins_and_is_stamped():
    device, coordinator, old_stamp = await _poll_with_commands(write_behind="other")
    assert coordinator.data["set_discharge_power"] == device["set_discharge_power"] == 265
    assert coordinator._key_update_times["set_discharge_power"] > old_stamp
    assert Coordinator.readings_from_same_poll(
        coordinator, "force_mode", "set_discharge_power",
    )


async def test_a_later_stop_wins_over_the_in_flight_poll():
    _, coordinator, _ = await _poll_with_commands(
        write_behind="setpoints", powers=(-265, 0),
    )
    assert coordinator.data["force_mode"] == 0
    assert coordinator.data["set_discharge_power"] == 0
    assert "force_mode" not in coordinator._key_update_times


@pytest.mark.parametrize("failure", ["write_failed", "feedback_timeout", "exception"])
async def test_failed_write_does_not_discard_successful_telemetry(failure):
    _, coordinator, old_stamp = await _poll_with_commands(
        write_behind="setpoints", failure=failure,
    )
    assert coordinator.data["force_mode"] == 0
    assert coordinator._key_update_times["force_mode"] > old_stamp


async def test_three_coordinators_keep_their_own_read_write_order():
    results = await asyncio.gather(
        _poll_with_commands(write_behind="setpoints", powers=(-100,)),
        _poll_with_commands(write_behind="other", powers=(-200,)),
        _poll_with_commands(write_behind="setpoints", powers=(3000,)),
    )
    first, second, third = [item[1] for item in results]
    assert first.data["set_discharge_power"] == 999
    assert second.data["set_discharge_power"] == 200
    assert third.data["set_charge_power"] == 3000
    assert "set_discharge_power" not in first._key_update_times
    assert "set_discharge_power" in second._key_update_times
    assert "set_charge_power" not in third._key_update_times


@pytest.mark.parametrize("missing_data", [{}, None])
async def test_command_echo_preserves_the_missing_telemetry_sentinel(missing_data):
    coordinator, _ = _coordinator(critical_succeeds=True)
    coordinator.data = missing_data
    coordinator.max_charge_power = coordinator.max_discharge_power = 3000

    async def apply_setpoint(net, read_back=True):
        return SetpointResult(
            ok=True, net_power_w=net, confirmed=False, applied={"force_mode": 1},
        )

    coordinator.driver.apply_setpoint = apply_setpoint
    await Coordinator.apply_power(coordinator, 3000, read_back=False)
    assert coordinator.data is missing_data
    assert not coordinator.data
    assert "force_mode" not in coordinator._key_update_times
