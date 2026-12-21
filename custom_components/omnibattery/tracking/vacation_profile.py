"""Separate vacation evidence, independent of the normal Recorder backfill."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import isfinite
from statistics import median

from .consumption_profile import (
    INTERVAL_COUNT,
    INTERVAL_SECONDS,
    ConsumptionForecast,
    ConsumptionProfileTracker,
    ProfileDay,
    _local_segments,
    split_sample_across_bins,
)

# Keep evidence across trips, but do not extrapolate indefinitely from old loads.
MAX_DAYS = 28
MAX_AGE = timedelta(days=365)
MIN_DAYS = 3
RECENT_DAYS = 7
MIN_NIGHT_SECONDS = 3 * 3600
BASELINE_NIGHTS = 3


@dataclass(frozen=True)
class VacationBaseline:
    """Blend the configured whole-house load with up to three distinct nights."""

    configured_w: int
    dates: tuple[str, ...]
    median_kw: float | None
    valid_this_stay: int

    @property
    def weight(self):
        return len(self.dates) / BASELINE_NIGHTS

    @property
    def kw(self):
        initial = self.configured_w / 1000
        return (1 - self.weight) * initial + self.weight * (self.median_kw or 0)

    @property
    def source(self):
        if not self.dates:
            return "configured"
        if len(self.dates) < BASELINE_NIGHTS:
            return "vacation_blend"
        return "vacation_night_median" if self.valid_this_stay else "prior_vacation_nights"

    @property
    def plan_key(self):
        # A new valid date can retire an old provisional reservation. Meter
        # noise, a restart and an unused setting change cannot do so.
        initial = self.configured_w if self.weight < 1 else 0
        return f"{initial}/{'/'.join(self.dates)}"


def ev_learning_paused(controller):
    """Keep both the EV startup pause and ongoing charging out of training."""
    if getattr(controller, "ev_charging_pause_enabled", False):
        return True
    loads = getattr(controller, "_external_loads", None)
    if loads is not None:
        try:
            pause, charging = loads.check_ev_charger_state()
            return pause or charging
        except (AttributeError, TypeError, ValueError):
            pass
    return False


def vacation_dates(keys, today):
    """Retain the same observation horizon for household and phase profiles."""
    return sorted(d for d in keys if today - MAX_AGE <= d <= today)[-MAX_DAYS:]


class VacationProfile:
    """Quarter-hour household energy while away, before solar production."""

    def __init__(self):
        self.days: dict[date, ProfileDay] = {}
        self._cached_date = None

    def load(self, rows, today):
        if not isinstance(rows, list):
            return
        for row in rows:
            day = ConsumptionProfileTracker._parse_day(row)
            if day is not None:
                self.days[day.local_date] = day
        self._prune(today)
        self._cached_date = None

    def _prune(self, today):
        self.days = {d: self.days[d] for d in vacation_dates(self.days, today)}

    def dump(self, today):
        self._prune(today)
        return [day.as_dict() for day in self.days.values()]

    def record(self, start, end, previous_kw, current_kw):
        for part in split_sample_across_bins(start, end, previous_kw, current_kw):
            if part.local_date not in self.days:
                self.days[part.local_date] = ProfileDay(part.local_date)
                # Importing older observations must never prune newer dates.
                self._prune(max(self.days))
                if part.local_date not in self.days:
                    continue
            day = self.days[part.local_date]
            day.energy_kwh[part.interval_index] += part.energy_kwh
            day.coverage_s[part.interval_index] += part.coverage_s
            if part.local_date != self._cached_date:
                self._cached_date = None

    def _calculate(self, today):
        # Never extrapolate a partly observed current day. The completed dates
        # only change at local midnight, even with 2-second power updates.
        if self._cached_date == today:
            return
        self._prune(today)
        days = [self.days[d] for d in reversed(self.days) if d < today]
        self.sample_days = len(days)
        self.learned = {}
        for index in range(INTERVAL_COUNT):
            values = []
            for day in days:
                value = day.normalized_interval(index)
                if value is not None:
                    values.append(value)
                    if len(values) == RECENT_DAYS:
                        break
            if len(values) >= MIN_DAYS:
                self.learned[index] = sum(values) / len(values)
        # Index by date: the overnight accumulator and the 96-bin store can
        # both describe the same night after midnight or a restart.
        self.nights = {}
        for day in days:
            seconds = sum(day.coverage_s[4:20])
            if MIN_NIGHT_SECONDS <= seconds <= 5 * 3600:
                self.nights[day.local_date.isoformat()] = sum(day.energy_kwh[4:20]) * 3600 / seconds
                if len(self.nights) == BASELINE_NIGHTS:
                    break
        self._cached_date = today

    def baseline(self, today, records, configured_w):
        self._calculate(today)
        current = {}
        for item in records:
            try:
                day = date.fromisoformat(item["date"])
                seconds = float(item["coverage_s"])
                energy = float(item["energy_kwh"])
            except (TypeError, ValueError, KeyError, OverflowError):
                continue
            if (today - MAX_AGE <= day <= today
                    and MIN_NIGHT_SECONDS <= seconds <= 5 * 3600
                    and isfinite(energy) and energy >= 0):
                current[day.isoformat()] = energy * 3600 / seconds
        nights = self.nights | current
        dates = tuple(sorted(nights)[-BASELINE_NIGHTS:])
        measured = median(nights[d] for d in dates) if dates else None
        return VacationBaseline(configured_w, dates, measured, len(current))

    def shape(self, today, baseline_kw):
        self._calculate(today)
        return [
            self.learned.get(i, baseline_kw / 4) for i in range(INTERVAL_COUNT)
        ]

    def forecast(self, today: date, start: datetime, end: datetime, baseline_kw, source):
        shape = self.shape(today, baseline_kw)
        energy = sum(
            shape[local.hour * 4 + local.minute // 15] * (b - a) / INTERVAL_SECONDS
            for a, b, local in _local_segments(start, end)
        )
        mature = len(self.learned) == INTERVAL_COUNT
        return ConsumptionForecast(
            energy, shape, "vacation_profile" if mature else "vacation_baseline",
            mature, coverage_ratio=len(self.learned) / INTERVAL_COUNT,
            total_days=self.sample_days, fallback_reason=None if mature else source,
        )
