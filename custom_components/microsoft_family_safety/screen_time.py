"""Pure screen-time rules: is a platform allowed now, for how long, and downtime.

No Home Assistant state and no I/O here, so every rule can be unit tested.
The inputs are what the coordinator already polls: a platform's schedule
(``screentime_policy`` for Windows, ``xbox_screentime_policy`` for the Xbox),
today's usage, and the override in force (a lock or extra time).

An override is passed as ``{"type": ..., "valid_until": ...}``:

* ``blockUntil`` -- the platform is locked until ``valid_until`` (UTC ISO, or
  None when the end is not known);
* ``allowUntil`` -- extra time granted until ``valid_until``.
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
import re
from typing import Any

from homeassistant.util import dt as dt_util

BLOCK_UNTIL = "blockUntil"
ALLOW_UNTIL = "allowUntil"

_DAY_KEYS = ("sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday")

REASON_LOCKED = "locked"
REASON_EXTRA_TIME = "extra_time"
REASON_NO_LIMITS = "no_limits"
REASON_OUTSIDE_HOURS = "outside_allowed_hours"
REASON_ALLOWANCE_USED = "allowance_used"
REASON_WITHIN_LIMITS = "within_limits"
REASON_UNKNOWN = "unknown"


def parse_utc(value: Any) -> datetime | None:
    """An ISO date-time as aware UTC; None when missing or unreadable."""
    if isinstance(value, datetime):
        parsed: datetime | None = value
    elif isinstance(value, str) and value:
        parsed = dt_util.parse_datetime(value.replace("Z", "+00:00"))
    else:
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.UTC)
    return dt_util.as_utc(parsed)


def override(kind: str, valid_until: datetime | None = None) -> dict[str, Any]:
    """An override record."""
    return {
        "type": kind,
        "valid_until": (
            dt_util.as_utc(valid_until).isoformat() if valid_until is not None else None
        ),
    }


def xbox_policy_override(policy: Any) -> dict[str, Any] | None:
    """The blockUntil / allowUntil in an Xbox policy, if any.

    Reads ``screenTimeOverride`` as the coordinator keeps it on
    ``xbox_policy`` (also wrapped in ``data``). None when there is no
    override, or one of another kind.
    """
    if not isinstance(policy, dict):
        return None
    data = policy.get("data") if isinstance(policy.get("data"), dict) else policy
    entry = data.get("screenTimeOverride")
    if not isinstance(entry, dict):
        return None
    kind = {"blockuntil": BLOCK_UNTIL, "allowuntil": ALLOW_UNTIL}.get(
        str(entry.get("screenTimeOverrideType") or "").lower()
    )
    if kind is None:
        return None
    return override(kind, parse_utc(entry.get("validUntil")))


def active_until(record: dict[str, Any] | None, now: datetime | None = None) -> datetime | None:
    """The expiry of a blockUntil/allowUntil record still in the future, else None."""
    if not isinstance(record, dict) or record.get("type") not in (BLOCK_UNTIL, ALLOW_UNTIL):
        return None
    until = parse_utc(record.get("valid_until"))
    if until is None or until <= (now or dt_util.utcnow()):
        return None
    return until


def parse_allowance_minutes(allowance: str | int | float | None) -> int:
    """Microsoft allowance values ("HH:MM:SS", "1.00:00:00", "PT2H30M") in minutes."""
    if allowance is None:
        return 0
    if isinstance(allowance, (int, float)):
        return int(allowance)
    try:
        text = str(allowance).strip()
        if text.upper().startswith("PT"):
            match = re.fullmatch(
                r"PT(?:(\d+)H)?(?:(\d+)M)?(?:\d+(?:\.\d+)?S)?",
                text.upper(),
            )
            if not match:
                return 0
            return int(match.group(1) or 0) * 60 + int(match.group(2) or 0)
        days = 0
        head, _, rest = text.partition(":")
        if "." in head:
            # .NET TimeSpan "d.hh:mm:ss": "1.00:00:00" is a whole day.
            day_part, head = head.split(".", 1)
            days = int(day_part)
        parts = [head, *rest.split(":")] if rest else [head]
        hours = int(parts[0])
        minutes = int(parts[1]) if len(parts) > 1 else 0
        return days * 1440 + hours * 60 + minutes
    except (TypeError, ValueError, IndexError):
        return 0


def _clock_minutes(value: Any) -> int | None:
    """"HH:MM[:SS]" or .NET "1.00:00:00" (midnight at the end) to minutes."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    days = 0
    head = text.split(":")[0]
    if "." in head:
        day_part, text = text.split(".", 1)
        try:
            days = int(day_part or 0)
        except ValueError:
            return None
    try:
        parts = [int(float(p)) for p in text.split(":")[:2]] + [0]
    except ValueError:
        return None
    total = days * 1440 + parts[0] * 60 + parts[1]
    return total if 0 <= total <= 1440 else None


def day_slots(day: dict[str, Any]) -> list[bool] | None:
    """The day's 48 half-hour slots; None when the day carries no windows."""
    for key in ("timeline", "allowedIntervals", "AllowedIntervals"):
        value = day.get(key)
        if isinstance(value, list) and len(value) == 48 and all(
            isinstance(item, bool) for item in value
        ):
            return list(value)
    for key in ("allowedIntervals", "AllowedIntervals", "allottedIntervals"):
        value = day.get(key)
        if not isinstance(value, list):
            continue
        slots = [False] * 48
        for item in value:
            if not isinstance(item, dict):
                continue
            begin = _clock_minutes(
                item.get("begin") or item.get("Begin") or item.get("start") or item.get("Start")
            )
            end = _clock_minutes(item.get("end") or item.get("End"))
            if begin is None or end is None or end <= begin:
                continue
            for slot in range(begin // 30, min(48, -(-end // 30))):
                slots[slot] = True
        return slots
    return None


_WINDOW_RE = re.compile(
    r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*-\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$"
)


def format_window(start_min: int, end_min: int) -> str:
    """Format a (start_min, end_min) pair as 'HH:MM-HH:MM' (24:00 = midnight)."""
    return (
        f"{start_min // 60:02d}:{start_min % 60:02d}"
        f"-{end_min // 60:02d}:{end_min % 60:02d}"
    )


def slots_to_ranges(slots: Sequence[bool]) -> list[tuple[int, int]]:
    """Convert 48 half-hour slots into ordered (start_min, end_min) pairs."""
    ranges: list[tuple[int, int]] = []
    start: int | None = None
    for index, allowed in enumerate([*slots, False]):
        if allowed and start is None:
            start = index * 30
        elif not allowed and start is not None:
            ranges.append((start, index * 30))
            start = None
    return ranges


def validate_window_ranges(
    ranges: Sequence[tuple[int, int]],
) -> list[tuple[int, int]]:
    """Validate ordered, non-overlapping 30-minute (start_min, end_min) pairs."""
    if not ranges:
        raise ValueError("At least one time window is required")
    validated: list[tuple[int, int]] = []
    for start_total, end_total in ranges:
        if isinstance(start_total, bool) or isinstance(end_total, bool):
            raise ValueError("Window bounds must be integer minutes")
        if not 0 <= start_total < end_total <= 1440:
            raise ValueError(
                f"Window ({start_total}, {end_total}) must end later the "
                "same day than it starts (24:00 at the latest)"
            )
        if start_total % 30 != 0 or end_total % 30 != 0:
            raise ValueError(
                f"Window {format_window(start_total, end_total)} must start and end "
                "on the hour or half hour"
            )
        if validated and start_total <= validated[-1][1]:
            raise ValueError(
                f"Window {format_window(start_total, end_total)} must start after "
                f"{format_window(*validated[-1])} ends (windows go in order and must "
                "not overlap or touch)"
            )
        validated.append((int(start_total), int(end_total)))
    return validated


def parse_windows(windows: Sequence[str]) -> list[tuple[int, int]]:
    """Parse 'HH:MM-HH:MM' windows (optional ':00' seconds) into minute pairs."""
    if not windows:
        raise ValueError("At least one time window is required")
    ranges: list[tuple[int, int]] = []
    for raw in windows:
        match = _WINDOW_RE.fullmatch(str(raw))
        if not match:
            raise ValueError(
                f"Invalid window {raw!r}: expected 'HH:MM-HH:MM' "
                "(for example '09:00-23:00' or '09:00-24:00')"
            )
        sh, sm, ss, eh, em, es = (
            int(group) if group is not None else 0 for group in match.groups()
        )
        if ss != 0 or es != 0 or sm not in (0, 30) or em not in (0, 30):
            raise ValueError(
                f"Invalid window {raw!r}: start and end must be on the hour or half hour"
            )
        if sh > 23 or eh > 24:
            raise ValueError(
                f"Invalid window {raw!r}: hours must be 00-23 for start and 00-24 for end"
            )
        ranges.append((sh * 60 + sm, eh * 60 + em))
    return validate_window_ranges(ranges)


def _day_of(policy: dict[str, Any], day: datetime) -> dict[str, Any] | None:
    """The schedule of ``day``'s weekday; None when the policy has none."""
    daily = policy.get("dailyRestrictions") or policy.get("DailyRestrictions")
    if not isinstance(daily, dict):
        return None
    key = _DAY_KEYS[(day.weekday() + 1) % 7]
    value = daily.get(key) or daily.get(key.capitalize())
    return value if isinstance(value, dict) else None


def _limits_off(policy: dict[str, Any]) -> bool:
    return policy.get("isEnabled", policy.get("IsEnabled")) is False


def platform_allowance(
    policy: dict[str, Any] | None,
    used_minutes: int | None,
    now: datetime,
    current_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Whether a platform may be used at ``now`` (local time), and for how long.

    Takes, in this order: an active override (a blockUntil locks, an
    allowUntil grants time until it ends), limits turned off, today's allowed
    hours, then today's allowance against today's usage. The minutes left are
    the smaller of the allowance left and the time to the end of the current
    allowed window (midnight at the latest); 0 whenever not allowed.

    Returns ``allowed`` (None when unknown), ``remaining_minutes`` (None when
    unknown), ``reason`` and the inputs used, for the entities' attributes.
    """
    minute_of_day = now.hour * 60 + now.minute + now.second / 60
    to_midnight = int(1440 - minute_of_day)
    result: dict[str, Any] = {
        "allowed": None,
        "remaining_minutes": None,
        "reason": REASON_UNKNOWN,
        "allowance_minutes": None,
        "used_minutes": used_minutes,
        "in_allowed_hours": None,
        "override": current_override,
    }

    kind = (current_override or {}).get("type")
    if kind == BLOCK_UNTIL and (
        current_override.get("valid_until") is None
        or active_until(current_override, dt_util.as_utc(now)) is not None
    ):
        return {**result, "allowed": False, "remaining_minutes": 0, "reason": REASON_LOCKED}
    if kind == ALLOW_UNTIL:
        until = active_until(current_override, dt_util.as_utc(now))
        if until is not None:
            left = int((until - dt_util.as_utc(now)).total_seconds() // 60)
            return {
                **result, "allowed": True, "remaining_minutes": min(left, to_midnight),
                "reason": REASON_EXTRA_TIME,
            }

    if not isinstance(policy, dict):
        return result
    if _limits_off(policy):
        return {
            **result, "allowed": True, "remaining_minutes": to_midnight,
            "reason": REASON_NO_LIMITS,
        }
    day = _day_of(policy, now)
    if day is None:
        return result

    allowance = parse_allowance_minutes(day.get("allowance", day.get("Allowance")))
    result["allowance_minutes"] = allowance
    slots = day_slots(day) or [True] * 48
    slot = min(int(minute_of_day // 30), 47)
    in_hours = slots[slot]
    result["in_allowed_hours"] = in_hours
    if not in_hours:
        return {**result, "allowed": False, "remaining_minutes": 0, "reason": REASON_OUTSIDE_HOURS}
    end_slot = slot
    while end_slot < 48 and slots[end_slot]:
        end_slot += 1
    to_window_end = int(end_slot * 30 - minute_of_day)

    if allowance >= 1440:
        left = to_window_end
    elif used_minutes is None:
        return result
    else:
        left = max(allowance - int(used_minutes), 0)
    if left <= 0:
        return {**result, "allowed": False, "remaining_minutes": 0, "reason": REASON_ALLOWANCE_USED}
    return {
        **result, "allowed": True, "remaining_minutes": min(left, to_window_end),
        "reason": REASON_WITHIN_LIMITS,
    }


def downtime_window(policy: dict[str, Any] | None, now: datetime) -> dict[str, Any]:
    """Downtime (outside the allowed hours) now, or the next one.

    Returns ``active`` (None when the schedule is unknown) and ``start`` /
    ``end`` (local, aware) of the current downtime, or of the next one within
    the next day; both None when there is none. With limits off there is no
    downtime. A day without allowed-hour information counts as allowed.
    """
    result: dict[str, Any] = {"active": None, "start": None, "end": None}
    if not isinstance(policy, dict):
        return result
    if _limits_off(policy):
        return {**result, "active": False}
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    days = [midnight + timedelta(days=offset) for offset in (-1, 0, 1)]
    if _day_of(policy, days[1]) is None:
        return result
    timeline: list[bool] = []
    for day in days:
        data = _day_of(policy, day)
        timeline.extend((day_slots(data) if data else None) or [True] * 48)
    index = 48 + min(int((now.hour * 60 + now.minute) // 30), 47)

    def at(slot: int) -> datetime:
        return days[0] + timedelta(minutes=30 * slot)

    if not timeline[index]:
        start = index
        while start > 0 and not timeline[start - 1]:
            start -= 1
        end = index
        while end < len(timeline) and not timeline[end]:
            end += 1
        return {"active": True, "start": at(start), "end": at(end)}
    start = index
    while start < len(timeline) and timeline[start]:
        start += 1
    if start >= len(timeline):
        return {**result, "active": False}
    end = start
    while end < len(timeline) and not timeline[end]:
        end += 1
    return {"active": False, "start": at(start), "end": at(end)}
