"""Time platform for Microsoft Family Safety — screen time interval start/end."""
from __future__ import annotations

from datetime import time as dt_time
import logging
from typing import Any

from homeassistant.components.time import TimeEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import ATTR_FIRST_NAME, ATTR_SURNAME, DAYS, DOMAIN
from .coordinator import FamilySafetyDataUpdateCoordinator
from .permissions import async_check_entity_action
from .screen_time import day_slots, format_window, slots_to_ranges

_LOGGER = logging.getLogger(__name__)


def _parse_time(time_str: str | None) -> dt_time | None:
    """Parse a Microsoft time string to datetime.time."""
    if not time_str:
        return None
    try:
        parts = time_str.split(":")
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) > 1 else 0
        # Microsoft may represent the end of a day as 24:00:00.
        if hour >= 24:
            return dt_time(23, 59)
        return dt_time(hour, minute)
    except (TypeError, ValueError, IndexError):
        return None

def _intervals_to_start_end(intervals: list[bool]) -> tuple[dt_time | None, dt_time | None]:
    """Convert 48-boolean interval list to start/end times.

    Each slot = 30 minutes. Slot 0 = 00:00, slot 1 = 00:30, etc.
    Returns the first True slot as start and last True slot + 30min as end.
    """
    if not intervals or len(intervals) != 48:
        return None, None
    first_true = None
    last_true = None
    for i, val in enumerate(intervals):
        if val:
            if first_true is None:
                first_true = i
            last_true = i
    if first_true is None:
        return None, None
    start_h, start_m = divmod(first_true * 30, 60)
    end_minutes = (last_true + 1) * 30
    end_h, end_m = divmod(min(end_minutes, 1440), 60)
    if end_h >= 24:
        end_h, end_m = 23, 59
    return dt_time(start_h, start_m), dt_time(end_h, end_m)


def _get_day_data(policy: dict[str, Any] | None, day_key: str) -> dict[str, Any] | None:
    if not policy or not isinstance(policy, dict):
        return None
    daily = policy.get("dailyRestrictions", policy.get("DailyRestrictions"))
    if not daily or not isinstance(daily, dict):
        return None
    day_data = daily.get(day_key, daily.get(day_key.capitalize()))
    return day_data if isinstance(day_data, dict) else None


def _extract_day_windows(
    policy: dict[str, Any] | None, day_key: str
) -> list[tuple[int, int]] | None:
    """Extract all allowed (start_min, end_min) windows for a day."""
    day_data = _get_day_data(policy, day_key)
    if day_data is None:
        return None
    slots = day_slots(day_data)
    if slots is None:
        return None
    return slots_to_ranges(slots)


def _extract_day_times(
    policy: dict[str, Any] | None, day_key: str
) -> tuple[dt_time | None, dt_time | None]:
    """Extract start/end time for a day from screentime policy data."""
    day_data = _get_day_data(policy, day_key)
    if day_data is None:
        return None, None

    # Try allowedIntervals — can be either:
    # - list of 48 booleans (timeline format)
    # - list of {begin, beginTimeSpan, end, endTimeSpan} objects
    intervals = day_data.get("timeline") or day_data.get("allowedIntervals", day_data.get("AllowedIntervals"))
    if isinstance(intervals, list):
        if len(intervals) == 48 and isinstance(intervals[0], bool):
            return _intervals_to_start_end(intervals)
        if intervals and isinstance(intervals[0], dict):
            first = intervals[0]
            last = intervals[-1]
            start_str = (first.get("beginTimeSpan") or first.get("start")
                         or first.get("Start") or first.get("begin") or first.get("Begin"))
            end_str = (last.get("endTimeSpan") or last.get("end")
                       or last.get("End"))
            return _parse_time(start_str), _parse_time(end_str)

    # Try alternate keys: intervals, allottedIntervals
    interval_list = day_data.get("intervals", day_data.get("Intervals",
                     day_data.get("allottedIntervals", day_data.get("AllottedIntervals"))))
    if isinstance(interval_list, list) and interval_list:
        first = interval_list[0]
        if isinstance(first, dict):
            start_str = (first.get("beginTimeSpan") or first.get("start")
                         or first.get("Start"))
            end_str = (first.get("endTimeSpan") or first.get("end")
                       or first.get("End"))
            return _parse_time(start_str), _parse_time(end_str)

    return None, None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Microsoft Family Safety time entities."""
    coordinator: FamilySafetyDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]

    known_accounts: set[str] = set()

    def _add_new_entities() -> None:
        """Add time entities for accounts that appeared since last update."""
        entities: list[TimeEntity] = []
        data = coordinator.data or {}

        for account_id in data.get("accounts", {}):
            if account_id in known_accounts:
                continue
            known_accounts.add(account_id)
            for day_index, day_key, day_label in DAYS:
                for is_start in (True, False):
                    entities.append(
                        FamilySafetyIntervalTime(
                            coordinator, entry, account_id,
                            day_index, day_key, day_label, is_start=is_start,
                        )
                    )

        if entities:
            async_add_entities(entities)

    _add_new_entities()
    entry.async_on_unload(coordinator.async_add_listener(_add_new_entities))


class FamilySafetyIntervalTime(CoordinatorEntity, TimeEntity):
    """Time entity for screen time interval start or end."""

    def __init__(
        self,
        coordinator: FamilySafetyDataUpdateCoordinator,
        entry: ConfigEntry,
        account_id: str,
        day_index: int,
        day_key: str,
        day_label: str,
        is_start: bool,
    ) -> None:
        """Initialize the time entity."""
        super().__init__(coordinator)
        self._account_id = account_id
        self._day_index = day_index
        self._day_key = day_key
        self._is_start = is_start
        self._entry = entry

        account_data = self._get_account_data()
        account_name = account_data.get(ATTR_FIRST_NAME, "Unknown") if account_data else "Unknown"
        self._account_name = account_name

        kind = "Start" if is_start else "End"
        self._attr_unique_id = f"{entry.entry_id}_{account_id}_interval_{day_key}_{kind.lower()}"
        self._attr_name = f"{account_name} {day_label} {kind}"
        self._attr_icon = "mdi:clock-start" if is_start else "mdi:clock-end"
        self._optimistic_value: dt_time | None = None

    def _get_account_data(self) -> dict[str, Any] | None:
        """Get account data from coordinator."""
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("accounts", {}).get(self._account_id)

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info to link this entity to a child account device."""
        account_data = self._get_account_data()
        first_name = account_data.get(ATTR_FIRST_NAME, "Unknown") if account_data else "Unknown"
        surname = account_data.get(ATTR_SURNAME, "") if account_data else ""
        full_name = f"{first_name} {surname}".strip()
        return DeviceInfo(
            identifiers={(DOMAIN, self._account_id)},
            name=f"{full_name} (Family Safety)",
            manufacturer="Microsoft",
            model="Family Safety Account",
        )

    @property
    def native_value(self) -> dt_time | None:
        """Return current start or end time."""
        if self._optimistic_value is not None:
            return self._optimistic_value
        account_data = self._get_account_data()
        if not account_data:
            return None
        policy = account_data.get("screentime_policy")
        start, end = _extract_day_times(policy, self._day_key)
        return start if self._is_start else end

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose every allowed window of the day as 'HH:MM-HH:MM'."""
        account_data = self._get_account_data()
        policy = account_data.get("screentime_policy") if account_data else None
        ranges = _extract_day_windows(policy, self._day_key)
        if ranges is None:
            return {}
        return {"windows": [format_window(start, end) for start, end in ranges]}

    async def async_set_value(self, value: dt_time) -> None:
        """Set the interval start or end time (optimistic update).

        When either start or end is changed, we re-send both to the API.
        On a day with multiple windows, only the first window's start or the
        last window's end moves so the gap in between is preserved.
        """
        await async_check_entity_action(self)
        account_data = self._get_account_data()
        policy = account_data.get("screentime_policy") if account_data else None
        ranges = _extract_day_windows(policy, self._day_key)

        updated_windows: list[tuple[int, int]] | None = None
        if ranges and len(ranges) > 1:
            if self._is_start:
                new_start = (value.hour * 60 + value.minute) // 30 * 30
                if new_start >= ranges[0][1]:
                    raise HomeAssistantError(
                        f"{self._day_key.capitalize()} has multiple allowed windows; "
                        f"start must be before {format_window(*ranges[0]).split('-')[1]} "
                        "(use set_screentime_intervals to replace all windows)"
                    )
                updated_windows = [(new_start, ranges[0][1]), *ranges[1:]]
            else:
                new_end = min(1440, -((value.hour * 60 + value.minute) // -30) * 30)
                if new_end <= ranges[-1][0]:
                    raise HomeAssistantError(
                        f"{self._day_key.capitalize()} has multiple allowed windows; "
                        f"end must be after {format_window(*ranges[-1]).split('-')[0]} "
                        "(use set_screentime_intervals to replace all windows)"
                    )
                updated_windows = [*ranges[:-1], (ranges[-1][0], new_end)]
            first_start, first_end = updated_windows[0]
            start = dt_time(first_start // 60, first_start % 60)
            end_h, end_m = divmod(first_end, 60)
            _LOGGER.info(
                "Setting %s windows for %s to %s",
                self._day_key,
                self._account_name,
                ", ".join(format_window(s, e) for s, e in updated_windows),
            )
        else:
            current_start, current_end = _extract_day_times(policy, self._day_key)
            if self._is_start:
                start = value
                end = current_end or dt_time(22, 0)
            else:
                start = current_start or dt_time(7, 0)
                end = value
            end_h, end_m = end.hour, end.minute
            _LOGGER.info(
                "Setting %s interval for %s to %s-%s",
                self._day_key, self._account_name, start, end,
            )

        # Optimistic: update UI immediately
        self._optimistic_value = value
        self.async_write_ha_state()

        try:
            await self.coordinator.async_set_screentime_intervals(
                self._account_id,
                self._day_index,
                start.hour,
                start.minute,
                end_h,
                end_m,
                windows=updated_windows,
            )
            self._optimistic_value = None
        except Exception as err:
            # Revert on failure
            self._optimistic_value = None
            self.async_write_ha_state()
            _LOGGER.error(
                "Failed to set %s interval for %s: %s",
                self._day_key, self._account_name, err,
            )
            raise HomeAssistantError(
                f"Failed to set screen time interval: {err}"
            ) from err
