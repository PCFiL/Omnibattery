"""Keep acquired reserves without reauthorizing a failed plan on any phase."""
from unittest.mock import AsyncMock

import pytest
from homeassistant.util import dt as dt_util

from custom_components.omnibattery.control.phase_soc_recovery import KEY, RecoverySettings
from tests.test_nightly_charge_orchestration import night  # noqa: F401
from tests.test_predictive_dispatch_error import _running_charge


@pytest.mark.parametrize("recovery_phase", ["L1", "L2", "L3"])
async def test_failed_plan_keeps_reserve_but_only_recovery_may_recharge(night, recovery_phase):
    await _running_charge(night)
    ctl = night.controller
    hold = ctl._phase_runtime._predictive_soc_hold
    targets = {phase: record["target_soc"] for phase, record in hold.records.items()}
    assert set(targets) == {"L1", "L2", "L3"}
    index = int(recovery_phase[-1]) - 1
    ctl.config_entry.data[KEY] = {recovery_phase: RecoverySettings(True).to_dict()}
    night.batteries[index].data["battery_soc"] = 7
    ctl._handle_time_slot_predictive_charging = AsyncMock(side_effect=RuntimeError("planner failure"))
    for minute in (7, 8):
        night.freezer.move_to(f"2026-11-13T21:{minute:02d}:00+00:00")
        night.meters()
        await ctl.async_update_charge_discharge(dt_util.now())
    assert {phase: record["target_soc"] for phase, record in hold.records.items()} == targets
    assert ctl._phase_runtime._last_grid_charge_owner[recovery_phase] == "soc_recovery"
    assert not ctl._phase_runtime.predictive_reserve_recharge_status
    assert any(call.args[0] > 0 for call in night.batteries[index].apply_power.await_args_list)
    for i, battery in enumerate(night.batteries):
        if i != index:
            assert all(call.args[0] <= 0 for call in battery.apply_power.await_args_list)
