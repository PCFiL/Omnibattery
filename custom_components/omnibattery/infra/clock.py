"""Local wall-clock time in Home Assistant's time zone."""
from __future__ import annotations

from datetime import datetime, time

from homeassistant.util import dt as dt_util


def local_now() -> datetime:
    """Return naive local time in Home Assistant's configured time zone.

    ``datetime.now()`` reads the process (OS) zone, which Home Assistant never
    sets: on a host running UTC it disagrees with the price slots, which are
    normalised to naive Home Assistant local time.
    """
    return dt_util.now().replace(tzinfo=None)


def operation_slot_matches(slot: dict, now: datetime) -> bool:
    """Match the local starting weekday, including the tail after midnight.

    Operation slots retain their inclusive end. The separate EDF Tempo
    off-peak permission is end-exclusive and evaluated in Europe/Paris.
    """
    try:
        start = time.fromisoformat(slot["start_time"])
        end = time.fromisoformat(slot["end_time"])
    except (KeyError, TypeError, ValueError):
        return False

    days = slot.get("days")
    if start.tzinfo is not None or end.tzinfo is not None:
        return False
    if not isinstance(days, (list, tuple, set, frozenset)):
        return False
    current = now.time()
    weekday = now.weekday()
    if start <= end:
        if not start <= current <= end:
            return False
    elif current <= end:
        weekday = (weekday - 1) % 7
    elif current < start:
        return False
    return ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[weekday] in days
