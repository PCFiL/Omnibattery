"""Exercise HA's real Recorder serialization for the adapted #990 exclusions."""
from __future__ import annotations

import json

import pytest

from homeassistant.components.recorder.db_schema import StateAttributes, States
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, State

from custom_components.omnibattery.binary_sensor import CurtailmentStatusSensor
from custom_components.omnibattery.phase_diagnostics import (
    PhaseDryRunMetricSensor,
    PhaseDryRunSensor,
    PhasePerformanceSensor,
)
from custom_components.omnibattery.select import ChargePrioritySelect
from custom_components.omnibattery.sensor import (
    ActiveBatteriesSensor,
    ConsumptionProfileCaptureSensor,
    ConsumptionProfileSensor,
    IntegrationStatusSensor,
    ThreePhaseProtectionSensor,
)
from custom_components.omnibattery.sensors.aggregate_sensors import (
    MarstekVenusAggregateSensor,
    PdControlQualitySensor,
)
from custom_components.omnibattery.sensors.balance_sensors import CellDeltaSensor
from custom_components.omnibattery.sensors.hourly_balance_sensors import NetBalanceSensor
from custom_components.omnibattery.switch import PrimaryFeedforwardSwitch


def _event(cls, value, attrs):
    state = State(
        "sensor.recorder_test", value, attrs,
        state_info={
            "unrecorded_attributes": (
                cls._entity_component_unrecorded_attributes | cls._unrecorded_attributes
            )
        },
    )
    return Event(
        EVENT_STATE_CHANGED,
        {"entity_id": state.entity_id, "old_state": None, "new_state": state},
    )


@pytest.mark.parametrize(
    ("cls", "volatile"),
    [
        (IntegrationStatusSensor, {"previous_power_w", "phase_predictive_soc_hold"}),
        (ThreePhaseProtectionSensor, {"phases", "limited_battery_details"}),
        (ConsumptionProfileSensor, {"hourly_profile_kwh", "interval_profile_kwh"}),
        (ConsumptionProfileCaptureSensor, {"interval_capture_kwh", "interval_coverage_s"}),
        (MarstekVenusAggregateSensor, {"raw_balance_w", "balance_quality"}),
        (PdControlQualitySensor, {"rms_error_w", "oscillation_per_min", "metric_age_s"}),
        (CellDeltaSensor, {"history", "packs_mV", "worst_pack"}),
        (NetBalanceSensor, {"imp_wh", "exp_wh", "remaining_min", "target_net_wh"}),
        (ActiveBatteriesSensor, {"MIX PRO 1_soc", "MIX PRO 2_energy"}),
        (CurtailmentStatusSensor, {"evaluation_time", "active_export_target_w"}),
        (ChargePrioritySelect, {"order", "hours_to_full"}),
        (PrimaryFeedforwardSwitch, {"feedforward_w", "residual_demand_w"}),
        (PhaseDryRunSensor, {"grid_power_w", "error_w", "proposed_delta_w", "battery_measured_power_w"}),
        (PhasePerformanceSensor, {"commands_accepted"}),
    ],
)
def test_volatile_updates_reuse_recorded_attributes_and_keep_live_data(cls, volatile):
    """New numerical readings need not duplicate Recorder's attributes blob."""
    metadata = {
        "device_class": "power",
        "state_class": "measurement",
        "unit_of_measurement": "W",
        "friendly_name": "Omnibattery test",
    }
    before = _event(cls, "120", {**metadata, **dict.fromkeys(volatile, 10)})
    after = _event(cls, "150", {**metadata, **dict.fromkeys(volatile, 20)})

    recorded_before = StateAttributes.shared_attrs_bytes_from_event(before, None)
    recorded_after = StateAttributes.shared_attrs_bytes_from_event(after, None)

    assert recorded_after == recorded_before
    assert json.loads(recorded_after) == metadata
    # Recorder's state row and HA's live attributes remain untouched.
    assert States.from_event(before).state == "120"
    assert States.from_event(after).state == "150"
    assert all(after.data["new_state"].attributes[key] == 20 for key in volatile)


@pytest.mark.parametrize("cls", [MarstekVenusAggregateSensor, NetBalanceSensor])
def test_total_sensor_metadata_and_reset_markers_survive(cls):
    attrs = {
        "device_class": "energy", "state_class": "total_increasing",
        "unit_of_measurement": "kWh", "friendly_name": "Daily energy",
        "last_reset": "2026-12-08T00:00:00+01:00", "reset_date": "2026-12-08",
    }
    event = _event(cls, "2.5", attrs)

    assert json.loads(StateAttributes.shared_attrs_bytes_from_event(event, None)) == attrs
    assert States.from_event(event).state == "2.5"


def test_phase_quality_windows_and_fault_counters_remain_recordable():
    # Unlike the global PD-quality sensor, these windows are the only history
    # of the independent controllers' RMS, MAE and deadband performance.
    attrs = {
        "phase": "L2",
        "windows": {"5": {"rms_error_w": 41.0, "mean_abs_error_w": 30.0,
                          "within_deadband_pct": 80.0, "eligible_pct": 90.0}},
        "commands_accepted": 150,
        "commands_rejected": 2,
        "standby_unconfirmed": 1,
        "failovers": 3,
        "complete_meter_losses": 1,
    }
    event = _event(PhasePerformanceSensor, "active", attrs)

    recorded = json.loads(StateAttributes.shared_attrs_bytes_from_event(event, None))

    assert recorded == {key: value for key, value in attrs.items() if key != "commands_accepted"}
    assert event.data["new_state"].attributes["commands_accepted"] == 150


@pytest.mark.parametrize("phase", ["L1", "L2", "L3"])
def test_phase_numeric_sensor_states_and_safety_metadata_survive(phase):
    attrs = {"phase": phase, "meter_source": "fallback", "dry_run_status": "ready",
             "unit_of_measurement": "W"}
    event = _event(PhaseDryRunMetricSensor, "-225", attrs)

    assert json.loads(StateAttributes.shared_attrs_bytes_from_event(event, None)) == attrs
    assert States.from_event(event).state == "-225"


def test_integration_ownership_and_mode_flags_remain_recordable():
    attrs = {
        "manual_mode_enabled": False, "manual_batteries": ["MIX PRO 1"],
        "automatic_batteries": ["MIX PRO 2", "MIX AC+ 1"],
        "grid_charging_active": True, "predictive_charging_mode": "time_slot",
        "charge_blockers": ["ev_pause"], "discharge_blockers": ["ev_pause"],
        "previous_power_w": 0,
    }
    event = _event(IntegrationStatusSensor, "ev_charging", attrs)
    recorded = json.loads(StateAttributes.shared_attrs_bytes_from_event(event, None))

    assert recorded == {key: value for key, value in attrs.items() if key != "previous_power_w"}
    assert States.from_event(event).state == "ev_charging"
