"""Read-only energy cost estimates and their measurement coverage."""
from __future__ import annotations

from datetime import datetime
import math

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.util import dt as dt_util

from ..const import DOMAIN
from ..infra.entity_naming import SYSTEM_UNIQUE_ID_PREFIX, system_entity_id


SAVINGS_SENSOR_KINDS = {
    "daily_cost": ("today", "paid", "mdi:cash"),
    "daily_cost_without_battery": ("today", "without", "mdi:cash-off"),
    "daily_savings": ("today", "saving", "mdi:piggy-bank-outline"),
    "total_savings": ("total", "saving", "mdi:piggy-bank"),
}
SOLAR_SAVINGS_SENSOR_KINDS = {
    "daily_cost_without_solar": ("today", "bare", "mdi:cash-off"),
    "daily_solar_savings": ("today", "solar_saving", "mdi:solar-power-variant-outline"),
    "total_solar_savings": ("total", "solar_saving", "mdi:solar-power-variant"),
}
_LINES = ("home_cover", "grid_sale", "grid_charge", "stored_sun", "solar_self", "solar_export")


def _money(value):
    """Unknown must never turn into a reassuring zero."""
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return round(value, 2) + 0.0 if math.isfinite(value) else None


def _device_info():
    return {
        "identifiers": {(DOMAIN, "marstek_venus_system")},
        "name": "Omnibattery System", "manufacturer": "Omnibattery",
        "model": "Multi-Battery System",
    }


def _local_now(tracker):
    local_now = getattr(tracker, "local_now", None)
    return local_now() if callable(local_now) else dt_util.now()


class SavingsSensor(SensorEntity):
    """Signed monetary totals; negative savings are not counter resets."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_suggested_display_precision = 2
    _attr_should_poll = True
    # Keep last_reset recorded for statistics; omit only changing diagnostics.
    _unrecorded_attributes = frozenset({"accounting", *_LINES})

    def __init__(self, controller, tracker, kind, currency):
        self._controller = controller
        self._tracker = tracker
        self._kind = kind
        self._period, self._field, self._attr_icon = (
            SAVINGS_SENSOR_KINDS.get(kind) or SOLAR_SAVINGS_SENSOR_KINDS[kind]
        )
        self._attr_translation_key = f"system_{kind}"
        self._attr_unique_id = f"{SYSTEM_UNIQUE_ID_PREFIX}{kind}"
        self._attr_native_unit_of_measurement = currency
        self.entity_id = system_entity_id("sensor", kind)

    @property
    def native_value(self):
        tracker = self._tracker
        if self._period == "today" and tracker.today_date != _local_now(tracker).date().isoformat():
            return None
        solar = self._kind in SOLAR_SAVINGS_SENSOR_KINDS
        coverage = (
            "solar_covered_s" if solar else "covered_s"
        )
        if self._period == "total":
            coverage = "total_" + coverage
        if getattr(tracker, coverage, 0) <= 0:
            return None
        return _money(getattr(getattr(tracker, self._period), self._field))

    @property
    def last_reset(self) -> datetime | None:
        return _local_now(self._tracker).replace(hour=0, minute=0, second=0, microsecond=0) if self._period == "today" else None

    @property
    def extra_state_attributes(self):
        tracker = self._tracker
        attrs = {"since": tracker.since, "estimate": True, "scope": "managed_ac_devices"}
        if self._kind in {"daily_savings", "total_savings", "daily_solar_savings", "total_solar_savings"}:
            tally = getattr(tracker, self._period)
            attrs.update({name: _money(getattr(tally, name)) for name in _LINES})
        if self._kind == "daily_savings":
            snapshot = tracker.diagnostic_snapshot()
            if "cost_tracking" in getattr(self._controller, "_observational_errors", ()):
                snapshot = {**snapshot, "status": "error", "last_skip_reason": "diagnostic_error"}
            attrs["accounting"] = snapshot
        return attrs

    @property
    def device_info(self):
        return _device_info()


class SavingsHistorySensor(SensorEntity):
    """Calendar-month estimates; a month may contain only partial coverage."""

    _attr_has_entity_name = True
    _attr_translation_key = "system_savings_history"
    _attr_unique_id = f"{SYSTEM_UNIQUE_ID_PREFIX}savings_history"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_suggested_display_precision = 2
    _attr_icon = "mdi:calendar-month"
    _attr_should_poll = True
    _unrecorded_attributes = frozenset({"months"})

    def __init__(self, tracker, currency):
        self._tracker = tracker
        self._attr_native_unit_of_measurement = currency
        self.entity_id = system_entity_id("sensor", "savings_history")

    def _row(self, month, tally):
        coverage = self._tracker.month_coverage.get(month, {})
        covered = coverage.get("covered_s", 0) > 0
        solar = coverage.get("solar_covered_s", 0) > 0
        return {
            "month": month,
            "paid": _money(tally.paid) if covered else None,
            "without": _money(tally.without) if covered else None,
            "battery": _money(tally.saving) if covered else None,
            "bare": _money(tally.bare) if solar else None,
            "solar": _money(tally.solar_saving) if solar else None,
            "coverage": dict(coverage),
        }

    @property
    def native_value(self):
        month = _local_now(self._tracker).strftime("%Y-%m")
        tally = self._tracker.months.get(month)
        coverage = self._tracker.month_coverage.get(month, {})
        if tally is None or coverage.get("covered_s", 0) <= 0:
            return None
        # The state is battery savings; solar is a separate, possibly shorter
        # observation period and must not silently be treated as zero.
        return _money(tally.saving)

    @property
    def extra_state_attributes(self):
        return {
            "since": self._tracker.since, "estimate": True,
            "months": [self._row(month, tally) for month, tally in sorted(
                self._tracker.months.items(), reverse=True
            )],
        }

    @property
    def device_info(self):
        return _device_info()
