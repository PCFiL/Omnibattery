"""One-way house vacation input. Never operate the helper or heating devices."""
from __future__ import annotations

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event

from ..const import CONF_VACATION_BASELINE_W, CONF_VACATION_MODE_ENABLED, vacation_watts

HOUSE_VACATION = "input_boolean.mode_vacances"


def vacation_signal(entry):
    return f"omnibattery_vacation_{entry.entry_id}"


def _invalidate_targets(controller, reason="vacation mode changed"):
    """Retire the old forecast, leaving protection and full-charge owners alone."""
    controller._time_slot_last_inputs = None
    controller._time_slot_current_inputs = None
    controller._time_slot_inputs_checked_at = None
    controller._time_slot_last_evaluation_at = None
    controller._time_slot_chronological_plan = None
    controller._time_slot_chronological_preview_date = None
    controller._active_time_slot_quota_kwh = None
    controller._phase_predictive_allocation = {}
    if not (controller._tempo_charge_active or controller._weekly_grid_active):
        controller._phase_predictive_targets = {}
        controller._predictive_charge_target_soc = None
        controller._predictive_deficit_target_soc = None
        controller._grid_charging_initialized = False
        controller.grid_charging_active = False
    controller.invalidate_predictive_plan(reason, immediate=True)
    # The update listener must not debounce the same change a second time.
    controller._predictive_balance_fingerprint = controller.predictive_balance_fingerprint()


def _plan_key(controller):
    if not controller.vacation_mode_enabled:
        return None
    return controller._consumption_tracker.vacation_plan_key()


def refresh_vacation_plan(controller):
    """Replan only on a material change to the active vacation estimate.

    Called under the control lock by the number or the metering cycle.
    """
    key = _plan_key(controller)
    changed = key is not None and key != getattr(controller, "_vacation_plan_key", None)
    if changed:
        controller._vacation_plan_key = key
        _invalidate_targets(controller, "vacation demand updated")
    async_dispatcher_send(controller.hass, vacation_signal(controller.config_entry))
    return changed


async def async_set_vacation_watts(controller, watts):
    """Persist the starting load without toggling vacation or erasing history."""
    async with controller._control_lock:
        entry = controller.config_entry
        if controller._unloading or watts == vacation_watts(entry.data):
            return
        controller.hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_VACATION_BASELINE_W: watts}
        )
        changed = refresh_vacation_plan(controller)
    if changed and not controller._unloading:
        controller.schedule_control_cycle()


async def async_set_vacation(controller, requested: bool | None = None, *, startup=False):
    """Follow a valid helper, or accept a native switch request without a helper.

    Read the current state *after* waiting for battery I/O. Rapid changes must
    not replay stale events. An unknown/restoring helper is never an OFF order.
    """
    hass = controller.hass
    entry = controller.config_entry
    async with controller._control_lock:
        if controller._unloading:
            return
        state = hass.states.get(HOUSE_VACATION)
        enabled = requested
        if state is not None:
            if state.state not in ("on", "off") or state.attributes.get("restored"):
                if requested is not None:
                    raise HomeAssistantError(f"{HOUSE_VACATION} is unavailable")
                return
            enabled = state.state == "on"
            if requested is not None and enabled != requested:
                raise HomeAssistantError(f"Use {HOUSE_VACATION} to change vacation mode")
        if enabled is None or enabled == controller.vacation_mode_enabled:
            return

        controller.vacation_mode_enabled = enabled
        controller._phase_demand_profile.break_sample()
        _invalidate_targets(controller)
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_VACATION_MODE_ENABLED: enabled}
        )
        await controller._consumption_tracker.async_set_vacation_mode(enabled)
        controller._vacation_plan_key = _plan_key(controller)

    if not startup and not controller._unloading:
        async_dispatcher_send(hass, vacation_signal(entry))
        controller.schedule_control_cycle()


async def async_setup_vacation(controller):
    """Subscribe before reading the initial state, including on entry reload."""
    async def on_change(_event):
        await async_set_vacation(controller)

    controller.config_entry.async_on_unload(
        async_track_state_change_event(controller.hass, [HOUSE_VACATION], on_change)
    )
    await async_set_vacation(controller, startup=True)
    controller._vacation_plan_key = _plan_key(controller)
