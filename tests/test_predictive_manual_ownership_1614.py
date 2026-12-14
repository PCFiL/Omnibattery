"""Predictive planning distinguishes manual ownership from missing data."""
from __future__ import annotations

import pytest

from tests.test_min_soc_floor import _Coord, _ctrl, _run


def _manual(*, calibration=False):
    coord = _Coord(soc=16, capacity_kwh=5.12)
    coord.battery_manual_mode_enabled = not calibration
    if calibration:
        coord.data["soc_status"] = 1
    return coord


@pytest.mark.parametrize("calibration", [False, True])
def test_three_batteries_outside_automatic_control_are_not_missing_data(caplog, calibration):
    result = _run(_ctrl([_manual(calibration=calibration) for _ in range(3)], floor=0))
    assert result["should_charge"] is False
    assert result["reason"] == "no_controllable_battery"
    assert not [record for record in caplog.records if record.levelname == "ERROR"]


@pytest.mark.parametrize("include_manual", [False, True])
def test_missing_automatic_battery_data_still_logs_an_error(caplog, include_manual):
    automatic = _Coord(soc=16, capacity_kwh=5.12)
    automatic.data = None
    result = _run(_ctrl([automatic] + ([_manual()] if include_manual else []), floor=0))
    assert result["should_charge"] is False
    assert result["reason"] == "No battery data available"
    assert any("No battery coordinators with valid data" in r.message for r in caplog.records)


def test_empty_fleet_still_logs_missing_data(caplog):
    result = _run(_ctrl([], floor=0))
    assert result["reason"] == "No battery data available"
    assert any(r.levelname == "ERROR" for r in caplog.records)


def test_manual_batteries_do_not_remove_the_remaining_automatic_floor(caplog):
    result = _run(_ctrl([_manual(), _Coord(15, 10), _manual(calibration=True)], floor=30))
    assert result["should_charge"] is True
    assert result["energy_deficit_kwh"] == pytest.approx(1.5)
    assert not [record for record in caplog.records if record.levelname == "ERROR"]
