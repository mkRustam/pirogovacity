"""Opening hours and checkout slots for the place.

``POST /api/1/delivery_restrictions`` gives the interval. ``from`` / ``to`` and
``defaultFrom`` / ``defaultTo`` are minutes from the beginning of the day.
There is no separate pickup schedule: this one interval covers pickup and
delivery. ``weekMap`` is an int32, "Days of the week", with Monday = 1 through
Sunday = 64. "Now" is Europe/Moscow. Slots are every 30 minutes from the
start of the interval up to, but not including, its end.
"""

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo("Europe/Moscow")
_DAY_MINUTES = 24 * 60
_SLOT_MINUTES = 30


def moscow_now() -> datetime:
    """Current time in Europe/Moscow."""
    return datetime.now(MOSCOW)


def as_moscow(moment: datetime) -> datetime:
    """Return ``moment`` on the Europe/Moscow clock."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=MOSCOW)
    return moment.astimezone(MOSCOW)


def choose_interval(
    block: dict[str, Any],
    moment: datetime,
    terminal_group_id: str | None = None,
) -> tuple[int, int] | None:
    """Pick the one work interval that applies at ``moment``.

    A shared interval (``useSameWorkTimeInterval``) wins when both ends are
    present. Otherwise the restrictions for this weekday are used. Several
    different intervals collapse to the one that contains ``moment``, or to
    the earliest when none does. Rows that apply on other days do not fall
    back to the defaults: that day has no interval. Defaults are used only
    when this terminal has no restriction rows. ``terminal_group_id`` drops
    rows of another terminal group. A row with no terminal group stays.
    """
    moment = as_moscow(moment)
    if _flag(block, "useSameWorkTimeInterval"):
        shared = _pair(block.get("defaultFrom"), block.get("defaultTo"))
        if shared is not None:
            return shared

    items = block.get("restrictions")
    if items is None:
        items = []
    if not isinstance(items, list):
        raise ValueError("restrictions")

    bit = 1 << moment.weekday()
    same_week = _flag(block, "useSameRestrictionsOnAllWeek")
    pairs: list[tuple[int, int]] = []
    saw_row = False
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("restriction")
        if not _for_terminal(item, terminal_group_id):
            continue
        saw_row = True
        if not same_week and not _week_includes(item, bit):
            continue
        pair = _pair(item.get("from"), item.get("to"))
        if pair is not None:
            pairs.append(pair)
    if pairs:
        return _one_pair(pairs, moment.hour * 60 + moment.minute)
    if saw_row:
        return None
    return _pair(block.get("defaultFrom"), block.get("defaultTo"))


def is_open(interval: tuple[int, int] | None, moment: datetime) -> bool:
    """Whether ``moment`` falls inside ``interval``."""
    if interval is None:
        return False
    moment = as_moscow(moment)
    return _contains(interval, moment.hour * 60 + moment.minute)


def slots(interval: tuple[int, int] | None, moment: datetime) -> list[str]:
    """30-minute slots inside ``interval`` on the Moscow date of ``moment``.

    Each value is ``yyyy-MM-dd HH:mm:ss.fff``, the delivery-date form. The
    end minute is not a slot.
    """
    if interval is None:
        return []
    moment = as_moscow(moment)
    start, end = interval
    labels: list[str] = []
    for minute in _slot_minutes(start, end):
        hour, mins = divmod(minute, 60)
        labels.append(f"{moment:%Y-%m-%d} {hour:02d}:{mins:02d}:00.000")
    return labels


def _slot_minutes(start: int, end: int) -> list[int]:
    if start == end:
        return []
    if start < end:
        return list(range(start, end, _SLOT_MINUTES))
    evening = list(range(start, _DAY_MINUTES, _SLOT_MINUTES))
    morning = list(range(start % _SLOT_MINUTES, end, _SLOT_MINUTES))
    return evening + morning


def _contains(interval: tuple[int, int], minutes: int) -> bool:
    start, end = interval
    if start < end:
        return start <= minutes < end
    if start > end:
        return minutes >= start or minutes < end
    return False


def _one_pair(pairs: list[tuple[int, int]], minutes: int) -> tuple[int, int]:
    unique = list(dict.fromkeys(pairs))
    if len(unique) == 1:
        return unique[0]
    for pair in unique:
        if _contains(pair, minutes):
            return pair
    return min(unique, key=lambda pair: (pair[0], pair[1]))


def _for_terminal(item: dict[str, Any], terminal_group_id: str | None) -> bool:
    if terminal_group_id is None:
        return True
    group = item.get("terminalGroupId")
    if group is None:
        return True
    if not isinstance(group, str):
        raise ValueError("terminalGroupId")
    return group == terminal_group_id


def _week_includes(item: dict[str, Any], bit: int) -> bool:
    value = item.get("weekMap")
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("weekMap")
    return (value & bit) != 0


def _flag(body: dict[str, Any], key: str) -> bool:
    value = body.get(key)
    if value is None:
        return False
    if not isinstance(value, bool):
        raise ValueError(key)
    return value


def _pair(start: object, end: object) -> tuple[int, int] | None:
    if start is None or end is None:
        return None
    return _minutes(start), _minutes(end)


def _minutes(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("minutes")
    if value < 0 or value > _DAY_MINUTES:
        raise ValueError("minutes")
    return value
