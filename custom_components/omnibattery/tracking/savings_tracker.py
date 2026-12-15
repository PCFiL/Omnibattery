"""Measured electricity costs with and without the managed AC devices.

Adapted from upstream's savings tracker (7a0421a1, 32d7eed7, 961af3a2).
The billing meter is positive on import; battery AC power is positive on
discharge. Removing the managed devices gives ``without = grid + battery``.
Only observed power and explicit prices enter this account: no setpoints,
Time Slot permission prices, hourly control targets or assumed export tariff.

``paid`` and ``without`` cover exactly the same measured, priced intervals.
An unreadable managed AC port pauses both, so an unobserved charging battery
cannot manufacture a saving. Solar has its own coverage: an unavailable PV
sensor pauses only ``bare`` and the two solar lines. DC-coupled production is
inside the device's AC boundary, not a separately measured storage saving.

Amounts are variable energy costs, excluding any unprovided taxes, fixed
charges and subscription. Civil days/months use Home Assistant's time zone;
elapsed seconds use UTC instants and a monotonic-clock cross-check, including
both DST folds (in particular the user's Europe/Paris installation).
This module never issues commands or changes control/ownership state.
"""
from __future__ import annotations

import logging
import math
import re
from dataclasses import asdict, dataclass, fields
from datetime import date, datetime, time, timedelta, timezone
from time import monotonic
from typing import TYPE_CHECKING, Any, NamedTuple
from zoneinfo import ZoneInfo

from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..const import DOMAIN
from ..control.phase_meter import read_phase_power
from ..drivers.base import DELIVERED_AC_POWER_KEY, has_connected_mppt_pv
from ..infra.entity_naming import is_omnibattery_solar_entity
from ..pricing import calculations

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)
PARIS = ZoneInfo("Europe/Paris")
STORE_KEY = f"{DOMAIN}.savings"
STORE_VERSION = 1
_SAVE_EVERY_S = 300.0
_MAX_INTERVAL_S = 60.0
_MAX_POWER_AGE_S = 60.0
_CLOCK_TOLERANCE_S = 2.0
_ENERGY_EPSILON = 1e-12


def _finite(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _stamp(value: Any, tz: Any = PARIS) -> float | None:
    """Convert a dated value; parser-produced naive slots use HA's time zone."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        local = value.replace(tzinfo=tz)
        # Reject the missing spring hour. ``fold`` survives the upstream
        # parsers' replace(tzinfo=None), so repeated autumn slots stay distinct.
        restored = local.astimezone(timezone.utc).astimezone(tz)
        if restored.replace(tzinfo=None) != value:
            return None
        value = local
    try:
        return value.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _observed_power(data: dict, times: dict, field: str, now_ts: float) -> float | None:
    """Read one fresh measurement using the shared timestamp of this sample."""
    observed = times.get(field)
    if not isinstance(observed, datetime) or observed.tzinfo is None:
        return None
    stamp = _stamp(observed)
    if stamp is None or not -5.0 <= now_ts - stamp <= _MAX_POWER_AGE_S:
        return None
    return _finite(data.get(field))


def _now() -> datetime:
    return dt_util.utcnow().astimezone(PARIS)


class TradePrices(NamedTuple):
    """Known prices in major currency/kWh; None means genuinely unknown."""

    buy: float | None
    sell_solar: float | None
    sell_battery: float | None


@dataclass
class Tally:
    """Money on a common observation window; all values may be negative."""

    paid: float = 0.0
    without: float = 0.0
    bare: float = 0.0
    home_cover: float = 0.0
    grid_sale: float = 0.0
    grid_charge: float = 0.0
    stored_sun: float = 0.0
    solar_self: float = 0.0
    solar_export: float = 0.0

    @property
    def saving(self) -> float:
        return self.without - self.paid

    @property
    def solar_saving(self) -> float:
        # Solar coverage can be shorter than the battery comparison's.
        return self.solar_self + self.solar_export

    def add(self, other: Tally) -> None:
        values = {f.name: getattr(self, f.name) + getattr(other, f.name) for f in fields(self)}
        if not all(math.isfinite(value) for value in values.values()):
            raise ValueError("Non-finite savings total")
        for key, value in values.items():
            setattr(self, key, value)

    @classmethod
    def from_dict(cls, data: Any) -> Tally:
        if not isinstance(data, dict):
            return cls()
        return cls(**{f.name: _finite(data.get(f.name)) or 0.0 for f in fields(cls)})


class MissingPrice(ValueError):
    """An energy flow cannot be valued from the configured price sources."""


def split_energy(prev_w: float, curr_w: float, hours: float) -> tuple[float, float]:
    """Separate import/export kWh, splitting the trapezoid at zero."""
    if not all(_finite(value) is not None for value in (prev_w, curr_w, hours)) or hours < 0:
        raise ValueError("Invalid power interval")
    if (prev_w >= 0) == (curr_w >= 0):
        kwh = (prev_w + curr_w) / 2000.0 * hours
        return (kwh, 0.0) if kwh >= 0 else (0.0, -kwh)
    fraction = abs(prev_w) / (abs(prev_w) + abs(curr_w))
    first = prev_w / 2000.0 * hours * fraction
    second = curr_w / 2000.0 * hours * (1.0 - fraction)
    return max(first, 0.0) + max(second, 0.0), max(-first, 0.0) + max(-second, 0.0)


def _priced(energy: float, price: float | None, kind: str) -> float:
    if abs(energy) <= _ENERGY_EPSILON:
        return 0.0
    if _finite(price) is None:
        raise MissingPrice(f"{kind}_price_unavailable")
    return energy * price


def interval_tally(
    grid_prev_w: float,
    grid_curr_w: float,
    battery_prev_w: float,
    battery_curr_w: float,
    hours: float,
    prices: TradePrices,
    solar_prev_w: float | None = None,
    solar_curr_w: float | None = None,
) -> Tally:
    """Price linear power samples, retaining charge/discharge and export signs.

    Splits at every relevant zero crossing, including the battery's. Therefore
    a change from charging to discharging cannot cancel the two detailed lines
    or assign battery-export energy a solar-only tariff.
    """
    values = (grid_prev_w, grid_curr_w, battery_prev_w, battery_curr_w, hours)
    if not all(_finite(value) is not None for value in values) or hours < 0:
        raise ValueError("Invalid power interval")
    with_solar = solar_prev_w is not None and solar_curr_w is not None
    if with_solar and any(_finite(value) is None or value < 0 for value in (solar_prev_w, solar_curr_w)):
        raise ValueError("Invalid solar power")
    pairs = [
        (grid_prev_w, grid_curr_w),
        (grid_prev_w + battery_prev_w, grid_curr_w + battery_curr_w),
        (battery_prev_w, battery_curr_w),
    ]
    if with_solar:
        pairs.append((pairs[1][0] + solar_prev_w, pairs[1][1] + solar_curr_w))
    cuts = {0.0, 1.0}
    for left, right in pairs:
        if left * right < 0:
            cuts.add(left / (left - right))
    ordered = sorted(cuts)
    result = Tally()
    for start, end in zip(ordered, ordered[1:]):
        duration = hours * (end - start)
        energy = [split_energy(a + (b - a) * start, a + (b - a) * end, duration) for a, b in pairs]
        imp, exp = energy[0]
        imp_wo, exp_wo = energy[1]
        less_import, more_export = imp_wo - imp, exp - exp_wo
        part = Tally(
            paid=_priced(imp, prices.buy, "import")
            - _priced(min(exp, exp_wo), prices.sell_solar, "export")
            - _priced(max(more_export, 0.0), prices.sell_battery, "export"),
            without=_priced(imp_wo, prices.buy, "import") - _priced(exp_wo, prices.sell_solar, "export"),
        )
        if less_import >= 0:
            part.home_cover = _priced(less_import, prices.buy, "import")
        else:
            part.grid_charge = _priced(less_import, prices.buy, "import")
        if more_export >= 0:
            part.grid_sale = _priced(more_export, prices.sell_battery, "export")
        else:
            part.stored_sun = _priced(more_export, prices.sell_solar, "export")
        if with_solar:
            imp_bare, exp_bare = energy[3]
            part.bare = _priced(imp_bare, prices.buy, "import") - _priced(exp_bare, prices.sell_solar, "export")
            part.solar_self = _priced(imp_bare - imp_wo, prices.buy, "import")
            part.solar_export = _priced(exp_wo - exp_bare, prices.sell_solar, "export")
        result.add(part)
    return result


@dataclass(frozen=True)
class _Rate:
    value: float
    start: float | None
    end: float | None
    source: str

    def covers(self, timestamp: float) -> bool:
        return (self.start is None or self.start <= timestamp) and (self.end is None or timestamp < self.end)


@dataclass(frozen=True)
class _Sample:
    now: datetime
    mono: float
    grid_w: float | None
    battery_w: float | None
    solar_w: float | None
    buy: _Rate | None
    sell: _Rate | None
    scope: tuple
    reason: str | None


def normalize_price(value: Any, attributes: dict, currency: str | None) -> float | None:
    """Normalize an explicitly dimensioned current-price sensor to currency/kWh.

    Currency mismatch and missing/ambiguous units fail closed. Native provider
    slot parsers are handled separately, since they already return major/kWh.
    """
    number = _finite(value)
    if number is None or not currency:
        return None
    currency = currency.upper()
    declared = str(attributes.get("currency") or "").upper()
    if declared and declared != currency:
        return None
    unit = str(attributes.get("unit_of_measurement") or "").replace(" ", "")
    if "/" not in unit:
        return None
    money, energy = unit.rsplit("/", 1)
    factor = {"kwh": 1.0, "mwh": 0.001, "wh": 1000.0}.get(energy.lower())
    if factor is None:
        return None
    lower = money.lower()
    major = {"€": "EUR", "eur": "EUR", "£": "GBP", "gbp": "GBP", "chf": "CHF"}
    if money == "$":
        source_currency = currency if currency in {"USD", "CAD", "AUD", "NZD", "SGD", "HKD"} else None
    elif lower in {"ct", "cts", "cent", "cents", "¢"}:
        source_currency = declared or currency
        factor /= 100.0
    elif lower in {"c€", "€ct", "eurct", "eurcent", "eurocent", "eurocents", "eur_cent"}:
        source_currency = "EUR"
        factor /= 100.0
    else:
        source_currency = major.get(lower, money.upper() if re.fullmatch(r"[A-Za-z]{3}", money) else None)
    if source_currency != currency:
        return None
    if "price_in_cents" in attributes:
        # HACS Nordpool's explicit display-scale metadata is authoritative for
        # its scalar too. Reuse its native normalization exactly once, whether
        # selected as the dedicated current-price sensor or as planner fallback.
        return _finite(calculations.normalize_nordpool_hacs_price(number, attributes))
    return _finite(number * factor)


def has_price_source(controller: Any) -> bool:
    """Informational only: create the tracker even before a price is selected."""
    entry = getattr(controller, "config_entry", None)
    options = getattr(entry, "data", {}) or {}
    return bool(
        options.get("savings_import_price_sensor")
        or options.get("savings_export_price_sensor")
        or _finite(options.get("savings_export_price")) is not None
        or getattr(controller, "price_sensor", None)
        or getattr(controller, "price_integration_type", None) == "tibber"
    )


class SavingsTracker:
    """Read-only financial account on measured, explicitly priced intervals."""

    def __init__(self, hass: HomeAssistant, controller: Any) -> None:
        self._hass = hass
        self._controller = controller
        self._store: Store = Store(hass, STORE_VERSION, STORE_KEY)
        self.currency: str | None = getattr(getattr(hass, "config", None), "currency", None)
        if self.currency:
            self.currency = str(self.currency).upper()
        tz_name = getattr(getattr(hass, "config", None), "time_zone", None)
        self._timezone = dt_util.get_time_zone(tz_name) if tz_name else dt_util.DEFAULT_TIME_ZONE
        self._timezone = self._timezone or timezone.utc
        self._price_timezone = self._timezone
        self.today = Tally()
        self.total = Tally()
        self.months: dict[str, Tally] = {}
        self.month_coverage: dict[str, dict[str, Any]] = {}
        self.today_date: str | None = None
        self.today_started: datetime | None = None
        self.since: str | None = None
        self.covered_s = 0.0
        self.solar_covered_s = 0.0
        self.partial_s = 0.0
        self.total_covered_s = 0.0
        self.total_solar_covered_s = 0.0
        self.status = "waiting_for_sample"
        self.last_skip_reason: str | None = None
        self._last: _Sample | None = None
        self._last_save_mono = monotonic()
        self._storage_currency: str | None = None
        self._currency_blocked = False
        self._storage_error: str | None = None
        self._readonly_batteries: list[str] = []
        self._dc_coupled_batteries: list[str] = []
        self._managed_batteries: list[str] = []
        self._dc_pv_reason: str | None = None
        self._backup_reason: str | None = None
        self._scope_changes = 0
        self._timezone_changes = 0
        self._scope: tuple | None = None
        self._buy: _Rate | None = None
        self._sell: _Rate | None = None
        self._price_reasons: dict[str, str | None] = {}

    @property
    def has_solar(self) -> bool:
        return bool(getattr(self._controller, "solar_production_sensor", None))

    @property
    def net_balance(self) -> bool:
        """Financial settlement is independent of the hourly control switch."""
        return False

    def local_now(self) -> datetime:
        """The same local clock used by accounting and its sensor resets."""
        return _now().astimezone(self._timezone)

    def _options(self) -> dict:
        return getattr(getattr(self._controller, "config_entry", None), "data", {}) or {}

    def _grid_entity_id(self) -> str | None:
        return getattr(self._controller, "primary_consumption_sensor", None) or getattr(self._controller, "consumption_sensor", None)

    def _state(self, entity_id: str | None) -> Any:
        return self._hass.states.get(entity_id) if entity_id else None

    def _sensor_rate(self, entity_id: str, now: datetime) -> tuple[_Rate | None, str | None]:
        state = self._state(entity_id)
        attrs = getattr(state, "attributes", {}) or {}
        value = normalize_price(getattr(state, "state", None), attrs, self.currency)
        if value is None:
            return None, "price_sensor_invalid_unit_currency_or_value"
        # A configured *current tariff* is authoritative while available. A
        # Tempo HP price may remain unchanged for sixteen hours; the timestamp
        # rules for physical power must not expire that legitimate tariff.
        start = _stamp(getattr(state, "last_changed", None) or getattr(state, "last_updated", None))
        if "valid_from" in attrs:
            start = _stamp(attrs["valid_from"], self._price_timezone)
            if start is None:
                return None, "price_sensor_invalid_validity"
        end = None
        expiry = attrs.get("valid_until", attrs.get("valid_to"))
        if expiry is not None:
            end = _stamp(expiry, self._price_timezone)
            if end is None:
                return None, "price_sensor_invalid_validity"
        rate = _Rate(value, start, end, entity_id)
        if not rate.covers(now.timestamp()):
            return None, "price_sensor_outside_validity"
        return rate, None

    def _provider_rate(self, entity_id: str | None, provider: str | None, now: datetime, *, export: bool = False) -> tuple[_Rate | None, str | None]:
        """Read genuine cached tariff slots, never synthetic Time Slot prices."""
        state = self._state(entity_id)
        attrs = getattr(state, "attributes", {}) or {}
        ctrl = self._controller
        slots = []
        try:
            if not export and provider == "tibber":
                slots = getattr(ctrl, "_tibber_price_slots", ()) or ()
            elif not export and provider == "nordpool" and getattr(ctrl, "_nordpool_price_slots", None):
                slots = ctrl._nordpool_price_slots
            elif provider == "energyzero":
                manager = getattr(ctrl, "_pricing_mgr", None)
                read = getattr(manager, "_energyzero_price_slots", None)
                slots = read(entity_id) if callable(read) else ()
            elif state is not None and getattr(state, "state", None) not in ("unknown", "unavailable"):
                slots = calculations.parse_prices_for_integration(provider, attrs)
        except Exception:  # noqa: BLE001 - malformed provider data is not a control error
            _LOGGER.debug("Savings tariff slots unavailable", exc_info=True)
        native_currency = str(attrs.get("currency") or ("CHF" if provider == "ckw" else self.currency or "")).upper()
        # Explicit currency in a sensor's unit must agree even when its parser
        # normalizes cents/MWh itself. A bare provider cache is already major/kWh.
        unit = attrs.get("unit_of_measurement")
        if native_currency != self.currency or (unit and normalize_price(1.0, attrs, self.currency) is None):
            return None, "price_currency_or_unit_mismatch"
        timestamp = now.timestamp()
        matches = []
        for slot in slots or ():
            start = _stamp(getattr(slot, "start", None), self._price_timezone)
            end = _stamp(getattr(slot, "end", None), self._price_timezone)
            value = _finite(getattr(slot, "price", None))
            if start is not None and end is not None and start <= timestamp < end and value is not None:
                matches.append(_Rate(value, start, end, entity_id or provider or "provider"))
        if matches:
            if len({(rate.value, rate.start, rate.end) for rate in matches}) != 1:
                return None, "price_slots_ambiguous"
            return matches[0], None
        # A stale provider schedule must not become an undated current scalar.
        if slots:
            return None, "price_slot_unavailable"
        if entity_id:
            return self._sensor_rate(entity_id, now)
        return None, "price_source_not_configured"

    def _prices(self, now: datetime) -> tuple[_Rate | None, _Rate | None]:
        ctrl, options = self._controller, self._options()
        import_id = options.get("savings_import_price_sensor")
        if import_id:
            buy, buy_reason = self._sensor_rate(import_id, now)
        else:
            buy, buy_reason = self._provider_rate(getattr(ctrl, "price_sensor", None), getattr(ctrl, "price_integration_type", None), now)
        export_id = options.get("savings_export_price_sensor")
        fixed = _finite(options.get("savings_export_price"))
        if export_id:
            sell, sell_reason = self._sensor_rate(export_id, now)
        elif fixed is not None and self.currency:
            sell, sell_reason = _Rate(fixed, None, None, "fixed"), None
        else:
            sell, sell_reason = None, "price_source_not_configured"
        self._buy, self._sell = buy, sell
        self._price_reasons = {"import": buy_reason, "export": sell_reason}
        return buy, sell

    def _power(self, entity_id: str | None, now: datetime, *, inverted: bool = False, nonnegative: bool = False) -> tuple[float | None, str | None]:
        reading = read_phase_power(self._state(entity_id), now=now, max_age_s=_MAX_POWER_AGE_S, inverted=inverted)
        if reading.power_w is not None and nonnegative and reading.power_w < 0:
            return None, "negative_power"
        return reading.power_w, reading.reason

    def _unmetered_loads(self, now: datetime) -> tuple[float | None, tuple]:
        """Loads inside the billing perimeter but outside the selected sensor.

        Enabled/exclusion percentages are control settings, not meter topology.
        No-telemetry loads outside that perimeter cannot be guessed as zero.
        """
        total, identities = 0.0, []
        for device in self._options().get("excluded_devices", ()):
            if device.get("included_in_consumption", True):
                continue
            entity_id = device.get("power_sensor")
            identities.append(entity_id or "unmeasured_load")
            if device.get("ev_charger_no_telemetry", False) or not entity_id:
                return None, tuple(identities)
            power, _ = self._power(entity_id, now, nonnegative=True)
            if power is None:
                return None, tuple(identities)
            total += power
        return total, tuple(sorted(identities))

    def _battery_power(self, now: datetime) -> tuple[float | None, tuple]:
        now_ts = now.timestamp()
        total, sources = 0.0, []
        readonly, managed, dc = [], [], []
        missing = False
        self._dc_pv_reason = None
        self._backup_reason = None
        for index, coordinator in enumerate(getattr(self._controller, "coordinators", ())):
            name = str(getattr(coordinator, "name", index))
            key = str(getattr(coordinator, "device_key", None) or name)
            capabilities = getattr(coordinator, "capabilities", None)
            if getattr(capabilities, "supports_power_setpoint", True) is False:
                readonly.append(name)
                continue
            managed.append(name)
            has_pv = has_connected_mppt_pv(coordinator) or getattr(capabilities, "has_solar_telemetry", False)
            if has_pv:
                dc.append(name)
            data = getattr(coordinator, "data", None) or {}
            times = getattr(coordinator, "_key_update_times", {}) or {}

            backup = _observed_power(data, times, "ac_offgrid_power", now_ts)
            armed = (
                _finite(data.get("grid_off_mode")) in (0.0, 1.0)
                or _finite(data.get("backup_function")) == 0.0
                or data.get("backup_function") in ("Off-grid", "Ready")
            )
            # Some AC measurements may include grid passthrough to the EPS
            # port. Its load is not battery charging. With no proven split,
            # do not invent a subtraction or credit its energy as a saving.
            if backup is not None and backup != 0:
                self._backup_reason = "backup_power_active" if backup > 0 else "backup_power_unavailable"
                missing = True
            elif backup is None and armed:
                self._backup_reason = "backup_power_unavailable"
                missing = True

            if has_pv:
                pv = _observed_power(data, times, "solar_power", now_ts)
                if pv is None:
                    channels = [_observed_power(data, times, f"mppt{number}_power", now_ts) for number in range(1, 5)]
                    if all(value is not None and value >= 0 for value in channels):
                        pv = sum(channels)
                if pv is None or pv < 0:
                    self._dc_pv_reason = "battery_dc_pv_unavailable"
                    missing = True
                elif pv > 0:
                    self._dc_pv_reason = "battery_dc_pv_active"
                    missing = True
            value = None
            if getattr(coordinator, "is_available", False):
                for field, sign in ((DELIVERED_AC_POWER_KEY, -1.0), ("ac_power", 1.0)):
                    number = _observed_power(data, times, field, now_ts)
                    if number is not None:
                        value = number * sign
                        break
            sources.append(key)
            if value is None:
                missing = True
            else:
                total += value
        self._readonly_batteries, self._managed_batteries, self._dc_coupled_batteries = readonly, managed, dc
        return (None if missing else total), tuple(sorted(sources))

    def _read_sample(self, now: datetime, mono: float) -> _Sample:
        ctrl = self._controller
        grid_id = self._grid_entity_id()
        grid, reason = self._power(grid_id, now, inverted=bool(getattr(ctrl, "meter_inverted", False)))
        if grid is None:
            reason = f"grid_{reason}"
        unmetered, load_scope = self._unmetered_loads(now)
        if unmetered is None:
            grid, reason = None, "unmetered_load_unavailable"
        elif grid is not None:
            grid += unmetered
        battery, battery_scope = self._battery_power(now)
        if battery is None and reason is None:
            reason = self._backup_reason or self._dc_pv_reason or "battery_ac_unavailable"
        solar_id = getattr(ctrl, "solar_production_sensor", None)
        solar = None
        if solar_id and not is_omnibattery_solar_entity(self._hass, solar_id):
            solar, _ = self._power(solar_id, now, nonnegative=True)
        buy, sell = self._prices(now)
        options = self._options()
        scope = (
            grid_id, bool(getattr(ctrl, "meter_inverted", False)), load_scope,
            battery_scope, solar_id,
            options.get("savings_import_price_sensor"), options.get("savings_export_price_sensor"),
            options.get("savings_export_price"), getattr(ctrl, "price_sensor", None),
            getattr(ctrl, "export_price_sensor", None), self.currency,
        )
        return _Sample(now, mono, grid, battery, solar, buy, sell, scope, reason)

    def _roll_to(self, current: datetime) -> None:
        day = current.date().isoformat()
        if self.today_date == day:
            return
        self.today_started = current.replace(hour=0, minute=0, second=0, microsecond=0) if self.today_date is not None or self.since is not None else current
        self.today_date, self.today = day, Tally()
        self.covered_s = self.solar_covered_s = self.partial_s = 0.0

    def _set_timezone(self, current: datetime) -> None:
        """Close the old scope; historical months keep their original dates."""
        configured = getattr(getattr(self._hass, "config", None), "time_zone", None)
        if configured and configured == getattr(self._timezone, "key", None):
            return
        zone = dt_util.get_time_zone(configured) if configured else dt_util.DEFAULT_TIME_ZONE
        zone = zone or timezone.utc
        if str(zone) == str(self._timezone):
            return
        self._timezone = self._price_timezone = zone
        self._last = None
        self._timezone_changes += 1
        self._scope_changes += 1
        self._reset_day(current.astimezone(zone))

    def _reset_day(self, current: datetime) -> None:
        self.today_date = current.date().isoformat()
        self.today_started = current
        self.today = Tally()
        self.covered_s = self.solar_covered_s = self.partial_s = 0.0

    def _coverage(self, current: datetime) -> dict[str, Any]:
        return self.month_coverage.setdefault(current.strftime("%Y-%m"), {
            "covered_s": 0.0, "solar_covered_s": 0.0, "partial_s": 0.0,
            "started_at": current.isoformat(),
        })

    @staticmethod
    def _rate_between(previous: _Rate | None, current: _Rate | None, middle: float, previous_stamp: float) -> float | None:
        if previous is None or current is None:
            return None
        changed = previous.value != current.value or previous.source != current.source
        if changed and (current.start is None or current.start <= previous_stamp):
            # An undated configuration change cannot retroactively price the gap.
            return None
        if current.covers(middle) and (not changed or current.start is not None and middle >= current.start):
            return current.value
        return previous.value if previous.covers(middle) else None

    @staticmethod
    def _boundaries(previous: _Sample, current: _Sample) -> list[float]:
        start, end = previous.now.timestamp(), current.now.timestamp()
        cuts = {start, end}
        day = previous.now.date() + timedelta(days=1)
        midnight = datetime.combine(day, time(), previous.now.tzinfo).timestamp()
        if start < midnight < end:
            cuts.add(midnight)
        for rate in (previous.buy, current.buy, previous.sell, current.sell):
            if rate is not None:
                cuts.update(point for point in (rate.start, rate.end) if point is not None and start < point < end)
        return sorted(cuts)

    def sample(self, now: datetime | None = None) -> None:
        """Sample physical inputs. Safe to run irrespective of PD/manual modes."""
        now = now or self.local_now()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Savings samples require an aware datetime")
        self._set_timezone(now)
        now = now.astimezone(self._timezone)
        mono = monotonic()
        if self._currency_blocked:
            self.status = self.last_skip_reason = self._storage_error or "stored_currency_mismatch"
            return
        current = self._read_sample(now, mono)
        previous, self._last = self._last, current
        self._roll_to(previous.now if previous is not None and previous.now.timestamp() < now.timestamp() else now)
        self._coverage(previous.now if previous is not None else now)
        try:
            if previous is None:
                self.status = current.reason or ("no_price" if current.buy is None and current.sell is None else "waiting_for_sample")
                self.last_skip_reason = current.reason
                return
            seconds = mono - previous.mono
            wall_seconds = now.timestamp() - previous.now.timestamp()
            if not 0 < seconds <= _MAX_INTERVAL_S or wall_seconds <= 0 or abs(seconds - wall_seconds) > _CLOCK_TOLERANCE_S:
                self.status, self.last_skip_reason = "paused", "sample_gap_or_clock_change"
                return
            if previous.scope != current.scope:
                self._scope_changes += 1
                self.status, self.last_skip_reason = "paused", "measurement_scope_changed"
                return
            self._scope = current.scope
            bounds = self._boundaries(previous, current)
            booked, partial, last_reason = False, False, None
            for left, right in zip(bounds, bounds[1:]):
                at = datetime.fromtimestamp(left, self._timezone)
                self._roll_to(at)
                coverage = self._coverage(at)
                duration = (right - left) * seconds / wall_seconds
                reason = previous.reason or current.reason
                fraction_a = (left - previous.now.timestamp()) / wall_seconds
                fraction_b = (right - previous.now.timestamp()) / wall_seconds
                middle = (left + right) / 2.0
                buy = self._rate_between(previous.buy, current.buy, middle, previous.now.timestamp())
                sell = self._rate_between(previous.sell, current.sell, middle, previous.now.timestamp())
                prices = TradePrices(buy, sell, sell)
                tally = None
                solar_counted = False
                if reason is None:
                    def lerp(first: float, second: float, fraction: float) -> float:
                        return first + (second - first) * fraction

                    powers = (
                        lerp(previous.grid_w, current.grid_w, fraction_a),
                        lerp(previous.grid_w, current.grid_w, fraction_b),
                        lerp(previous.battery_w, current.battery_w, fraction_a),
                        lerp(previous.battery_w, current.battery_w, fraction_b),
                    )
                    try:
                        tally = interval_tally(*powers, duration / 3600.0, prices)
                    except (MissingPrice, ValueError) as exc:
                        reason = str(exc)
                    if tally is not None and self.has_solar:
                        if previous.solar_w is not None and current.solar_w is not None:
                            try:
                                with_solar = interval_tally(
                                    *powers, duration / 3600.0, prices,
                                    lerp(previous.solar_w, current.solar_w, fraction_a),
                                    lerp(previous.solar_w, current.solar_w, fraction_b),
                                )
                                tally = with_solar
                                solar_counted = True
                            except (MissingPrice, ValueError):
                                reason = "solar_price_unavailable"
                        else:
                            reason = "solar_power_unavailable"
                if tally is not None:
                    self.today.add(tally)
                    self.total.add(tally)
                    self.months.setdefault(at.strftime("%Y-%m"), Tally()).add(tally)
                    self.covered_s += duration
                    self.total_covered_s += duration
                    coverage["covered_s"] += duration
                    if solar_counted:
                        self.solar_covered_s += duration
                        self.total_solar_covered_s += duration
                        coverage["solar_covered_s"] += duration
                    if self.since is None:
                        self.since = at.date().isoformat()
                    booked = True
                if reason is not None:
                    partial, last_reason = True, reason
                    self.partial_s += duration
                    coverage["partial_s"] += duration
            self.status = "partial" if partial and booked else "ok" if booked else last_reason or "paused"
            self.last_skip_reason = last_reason
        finally:
            self._roll_to(now)
            if mono - self._last_save_mono >= _SAVE_EVERY_S:
                self._last_save_mono = mono
                self._store.async_delay_save(self._data, 0)

    def hours_without_data(self, now: datetime | None = None) -> float:
        if self.today_started is None:
            return 0.0
        current = now or self.local_now()
        return max(0.0, current.timestamp() - self.today_started.timestamp() - self.covered_s) / 3600.0

    def diagnostic_snapshot(self) -> dict[str, Any]:
        """Stable JSON-only surface for entities and the frontend."""
        options = self._options()
        export_source = options.get("savings_export_price_sensor")
        if options.get("savings_export_price_sensor"):
            valuation = "sensor"
        elif _finite(options.get("savings_export_price")) is not None:
            valuation, export_source = "fixed", "fixed"
        else:
            valuation = "sensor" if export_source else "unknown"
        return {
            "status": self.status,
            "last_skip_reason": self.last_skip_reason,
            "currency": self.currency,
            "timezone": str(self._timezone),
            "since": self.since,
            "today_date": self.today_date,
            "today_started": self.today_started.isoformat() if self.today_started else None,
            "covered_s": self.covered_s,
            "solar_covered_s": self.solar_covered_s,
            "partial_s": self.partial_s,
            "total_covered_s": self.total_covered_s,
            "total_solar_covered_s": self.total_solar_covered_s,
            "hours_without_data": self.hours_without_data(),
            "sources": {
                "grid": self._grid_entity_id(),
                "solar": getattr(self._controller, "solar_production_sensor", None),
                "import_price": options.get("savings_import_price_sensor") or getattr(self._controller, "price_sensor", None) or getattr(self._controller, "price_integration_type", None),
                "export_price": export_source,
            },
            "import_price": self._buy.value if self._buy else None,
            "export_price": self._sell.value if self._sell else None,
            "export_valuation": valuation,
            "price_reasons": dict(self._price_reasons),
            "scope": "managed_ac_devices",
            "managed_batteries": list(self._managed_batteries),
            "readonly_batteries": list(self._readonly_batteries),
            "dc_coupled_batteries": list(self._dc_coupled_batteries),
            "dc_pv_reason": self._dc_pv_reason,
            "backup_reason": self._backup_reason,
            "scope_changes": self._scope_changes,
            "timezone_changes": self._timezone_changes,
            "stored_currency": self._storage_currency,
            "max_power_age_s": _MAX_POWER_AGE_S,
            "price_freshness": "sensor_availability_or_explicit_validity",
            "settlement": "instantaneous_net_grid",
            "has_solar": self.has_solar,
            "month_coverage": {key: dict(value) for key, value in self.month_coverage.items()},
        }

    def _data(self) -> dict[str, Any]:
        return {
            "schema": 2,
            "currency": self.currency,
            "timezone": str(self._timezone),
            "since": self.since,
            "total": asdict(self.total),
            "months": {key: asdict(value) for key, value in self.months.items()},
            "month_coverage": self.month_coverage,
            "today_date": self.today_date,
            "today_started": self.today_started.isoformat() if self.today_started else None,
            "today": asdict(self.today),
            "covered_s": self.covered_s,
            "solar_covered_s": self.solar_covered_s,
            "partial_s": self.partial_s,
            "total_covered_s": self.total_covered_s,
            "total_solar_covered_s": self.total_solar_covered_s,
            "scope_changes": self._scope_changes,
            "timezone_changes": self._timezone_changes,
        }

    async def async_save(self) -> None:
        if not self._currency_blocked:
            await self._store.async_save(self._data())

    async def async_load(self) -> None:
        try:
            data = await self._store.async_load()
        except Exception:  # noqa: BLE001 - a bad financial file cannot stop control
            _LOGGER.exception("Could not load savings totals")
            self._currency_blocked = True
            self._storage_error = "storage_load_failed"
            self.status, self.last_skip_reason = "paused", "storage_load_failed"
            return
        if not isinstance(data, dict):
            return
        self._storage_currency = data.get("currency")
        if self._storage_currency != self.currency or data.get("schema") != 2:
            # Old upstream totals have no currency or reliable coverage. Keep
            # that file intact instead of relabelling or silently discarding it.
            self._currency_blocked = True
            self._storage_error = "stored_currency_mismatch" if data.get("schema") == 2 else "stored_schema_unsupported"
            self.status = self.last_skip_reason = self._storage_error
            return
        self.total = Tally.from_dict(data.get("total"))
        try:
            self.since = date.fromisoformat(data["since"]).isoformat()
        except (KeyError, ValueError, TypeError):
            self.since = None
        months = data.get("months")
        if isinstance(months, dict):
            self.months = {key: Tally.from_dict(value) for key, value in months.items() if isinstance(key, str) and re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", key)}
        stored_coverage = data.get("month_coverage")
        if isinstance(stored_coverage, dict):
            for key, value in stored_coverage.items():
                if key not in self.months or not isinstance(value, dict):
                    continue
                self.month_coverage[key] = {field: max(0.0, _finite(value.get(field)) or 0.0) for field in ("covered_s", "solar_covered_s", "partial_s")}
                stamp = _stamp(value.get("started_at"))
                self.month_coverage[key]["started_at"] = datetime.fromtimestamp(stamp, self._timezone).isoformat() if stamp is not None else None
        for field in ("total_covered_s", "total_solar_covered_s"):
            setattr(self, field, max(0.0, _finite(data.get(field)) or 0.0))
        self._scope_changes = int(max(0.0, _finite(data.get("scope_changes")) or 0.0))
        self._timezone_changes = int(max(0.0, _finite(data.get("timezone_changes")) or 0.0))
        if data.get("timezone") != str(self._timezone):
            self._scope_changes += 1
            self._timezone_changes += 1
            self._reset_day(self.local_now())
        elif data.get("today_date") == self.local_now().date().isoformat():
            self.today_date = data["today_date"]
            self.today = Tally.from_dict(data.get("today"))
            for field in ("covered_s", "solar_covered_s", "partial_s"):
                setattr(self, field, max(0.0, _finite(data.get(field)) or 0.0))
            stamp = _stamp(data.get("today_started"))
            if stamp is not None:
                self.today_started = datetime.fromtimestamp(stamp, self._timezone)
        self._last = None
