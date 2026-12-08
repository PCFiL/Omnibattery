"""Battery watts stay separate from household/EV grid import on all phases.

Exercise the real scheduled weekly owner, independent phase runtime, guarded
writer, Zendure coordinator and local JSON driver. Only HTTP transport and the
physical telemetry response are simulated; an accepted request is never treated
as delivered AC power until the fixture publishes it in both grid meters.
"""
from unittest.mock import AsyncMock

import pytest

from tests.test_nightly_charge_orchestration import night  # noqa: F401
from tests.test_zendure_phase_command_feedback import zendure_night  # noqa: F401


@pytest.fixture(autouse=True)
def no_transport_wait(monkeypatch):
    # Transport retry/readback delays do not advance the simulated device or
    # meter clocks; every delayed observation below is published explicitly.
    monkeypatch.setattr(
        "custom_components.omnibattery.drivers.zendure.asyncio.sleep",
        AsyncMock(return_value=None),
    )


async def configure_charge(state, *, mode="weekly", loads=(3000, 3000, 3000)):
    ctl = state.controller
    state.night.freezer.move_to("2026-11-15T21:30:00+00:00")  # Sunday 22:30 Paris
    state.phase_loads[:] = loads
    ctl.max_contracted_power = 30000
    ctl.config_entry.data["max_contracted_power"] = 30000
    ctl.config_entry.data["charging_time_slot"] = [{
        "days": ["sun"], "start_time": "22:30", "end_time": "06:00",
    }]
    ctl.charging_time_slots = ctl.config_entry.data["charging_time_slot"]
    for battery in state.batteries:
        battery.configured_max_charge_power = 3000
        assert battery.effective_max_charge_power == 3000
    ctl._tempo_charge_active = mode == "tempo"
    ctl.predictive_charging_enabled = mode == "predictive"
    ctl.grid_charging_active = mode == "predictive"
    if mode == "weekly":
        ctl.config_entry.data.update({
            "enable_weekly_full_charge": True,
            "weekly_full_charge_day": "sun",
            "weekly_full_charge_start": "22:30",
            "weekly_full_charge_end": "06:00",
            "enable_charge_delay": False,
        })
        ctl.weekly_full_charge_enabled = True
        ctl.weekly_full_charge_day = "sun"
        ctl.charge_delay_enabled = False
        await state.tick(seconds=0, dispatch=False)
        await ctl._weekly_charge_mgr.handle_registers()
        assert ctl._weekly_charge_mgr.is_active()
        assert ctl._weekly_full_charge_unlocked()
        assert ctl._weekly_charge_mgr._cutoff_applied_names == {
            battery.name for battery in state.batteries
        }


def requested_charge(state):
    return [battery.commanded_charge_power for battery in state.batteries]


def delivered_charge(state):
    return [report["properties"]["gridInputPower"] for report in state.reports]


def assert_import_envelope(state, *, global_limit=30000):
    requests = requested_charge(state)
    assert all(0 <= watts <= 3000 for watts in requests), requests
    phase_imports = [load + watts for load, watts in zip(
        state.phase_loads, requests, strict=True,
    )]
    assert all(watts <= 10000 for watts in phase_imports), phase_imports
    assert sum(phase_imports) <= global_limit, phase_imports


async def settle_charge(state, *, global_limit=30000, cycles=9):
    for _ in range(cycles):
        await state.tick()
        assert_import_envelope(state, global_limit=global_limit)
        state.deliver_latest()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["weekly", "tempo", "predictive"])
@pytest.mark.parametrize("legacy_import_cap", [None, 2500, 3000])
async def test_house_and_ev_do_not_consume_the_battery_charge_allowance(
    zendure_night, mode, legacy_import_cap,
):
    state = zendure_night
    if legacy_import_cap is not None:
        state.controller.config_entry.data["tempo_phase_import_limit_w"] = legacy_import_cap
    await configure_charge(state, mode=mode, loads=(3000, 6000, 7000))

    await settle_charge(state)

    assert requested_charge(state) == [3000, 3000, 3000]
    assert delivered_charge(state) == [3000, 3000, 3000]
    assert set(state.controller._phase_runtime._last_grid_charge_owner.values()) == {mode}
    assert [load + watts for load, watts in zip(
        state.phase_loads, delivered_charge(state), strict=True,
    )] == [6000, 9000, 10000]


@pytest.mark.asyncio
async def test_each_phase_uses_only_its_own_remaining_ten_kw(zendure_night):
    state = zendure_night
    await configure_charge(state, loads=(8000, 9500, 10000))

    await settle_charge(state)

    assert delivered_charge(state) == [2000, 500, 0]
    assert sum(state.phase_loads) + sum(delivered_charge(state)) == 30000


@pytest.mark.asyncio
async def test_three_simultaneous_batteries_share_the_thirty_kw_contract(zendure_night):
    state = zendure_night
    await configure_charge(state, loads=(7000, 7000, 7000))

    await settle_charge(state)

    assert delivered_charge(state) == [3000, 3000, 3000]
    assert sum(state.phase_loads) + sum(delivered_charge(state)) == 30000


@pytest.mark.asyncio
async def test_lower_global_protection_is_not_divided_into_phase_limits(zendure_night):
    state = zendure_night
    # L2/L3 are full: the whole 3 kW spare global allowance is available on L1.
    for report in state.reports[1:]:
        report["properties"]["electricLevel"] = 100
    await configure_charge(state, loads=(6000, 0, 0))
    state.controller.capacity_protection_enabled = True
    state.controller.capacity_protection_limit = 9000

    await settle_charge(state, global_limit=9000)

    assert delivered_charge(state) == [3000, 0, 0]
    assert state.controller._predictive_charge_ceiling() == 9000


@pytest.mark.asyncio
async def test_ev_load_can_coexist_but_explicit_ev_pause_still_stops_every_phase(zendure_night):
    state = zendure_night
    await configure_charge(state, loads=(6500, 6500, 6500))
    await settle_charge(state)
    assert delivered_charge(state) == [3000, 3000, 3000]

    state.controller.ev_charging_pause_enabled = True
    await state.controller._enforce_ev_charging_pause(force=True)
    state.deliver_latest()
    assert requested_charge(state) == [0, 0, 0]
    assert delivered_charge(state) == [0, 0, 0]
    before = [session.post.call_count for session in state.sessions]
    await state.tick()
    assert [session.post.call_count for session in state.sessions] == before
    accepted = await state.controller._set_battery_power(
        state.batteries[0], 3000, 0, owner="phase:L1",
    )
    assert not accepted
    assert [session.post.call_count for session in state.sessions] == before

    state.controller.ev_charging_pause_enabled = False
    await settle_charge(state)
    assert delivered_charge(state) == [3000, 3000, 3000]


@pytest.mark.asyncio
async def test_house_load_increase_reduces_charge_before_the_next_ramp_interval(zendure_night):
    state = zendure_night
    await configure_charge(state)
    await settle_charge(state)
    before = state.sessions[0].post.call_count
    state.phase_loads[0] = 8500

    await state.tick(seconds=1)

    assert requested_charge(state) == [1500, 3000, 3000]
    assert state.sessions[0].post.call_count > before
    assert_import_envelope(state)
    state.deliver_latest()
    assert delivered_charge(state) == [1500, 3000, 3000]


@pytest.mark.asyncio
@pytest.mark.parametrize("lost_ack", [False, True])
async def test_delayed_ac_and_grid_feedback_cannot_spend_the_same_headroom_twice(
    zendure_night, lost_ack,
):
    state = zendure_night
    await configure_charge(state, loads=(7000, 7000, 7000))
    state.controller.capacity_protection_enabled = True
    state.controller.capacity_protection_limit = 24500
    await state.tick()  # Accepted startup zero on every physical battery.
    if lost_ack:
        state.sessions[0].post.return_value.__aenter__.return_value.status = 500
    for _ in range(5):
        await state.tick()
        assert_import_envelope(state, global_limit=24500)
    assert all(watts > 0 for watts in requested_charge(state))
    assert delivered_charge(state) == [0, 0, 0]
    if lost_ack:
        assert not state.controller._phase_runtime._grid_charge_attempts["L1"].accepted

    # The inverter finally applies the old requests, including a request whose
    # HTTP acknowledgement was lost. AC telemetry leads both Shelly meters.
    state.deliver_latest()
    state.sessions[0].post.return_value.__aenter__.return_value.status = 200
    await state.tick(seconds=5, meters=False)
    assert_import_envelope(state, global_limit=24500)
    # Then only phase meters catch up; the global sample is still pre-command.
    await state.tick(seconds=5, global_meter=False)
    assert_import_envelope(state, global_limit=24500)

    await settle_charge(state, global_limit=24500)

    assert sum(delivered_charge(state)) == 3500
    assert sum(state.phase_loads) + sum(delivered_charge(state)) == 24500


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_contract", [0, -30000, float("nan"), "unknown", True])
async def test_invalid_contract_stops_existing_weekly_charge(zendure_night, invalid_contract):
    state = zendure_night
    await configure_charge(state)
    await settle_charge(state)
    state.controller.max_contracted_power = invalid_contract

    await state.tick(seconds=1)
    state.deliver_latest()

    assert requested_charge(state) == [0, 0, 0]
    assert delivered_charge(state) == [0, 0, 0]
    assert set(state.controller._phase_runtime.safety_status.values()) == {
        "weekly_grid_contract_invalid",
    }
