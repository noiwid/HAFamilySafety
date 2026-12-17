"""Multiple allowed screen-time windows per day."""

from __future__ import annotations

from datetime import time as dt_time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.microsoft_family_safety import _register_services
from custom_components.microsoft_family_safety.const import DAY_KEYS, DOMAIN
from custom_components.microsoft_family_safety.coordinator import (
    FamilySafetyDataUpdateCoordinator,
)
from custom_components.microsoft_family_safety.screen_time import (
    format_window,
    parse_windows,
    slots_to_ranges,
)
from custom_components.microsoft_family_safety.time import FamilySafetyIntervalTime
from custom_components.microsoft_family_safety.xbox_family_api import schedule_to_policy

CHILD = "1234567890123456"
XUID = "2535449438570422"

XBOX_SCHEDULE = {
    "isEnabled": True,
    "dailyRestrictions": [
        {
            "dayOfWeek": i,
            "allowance": {"hour": 2, "minute": 0},
            "allowedIntervals": [
                {"begin": {"days": 0, "hour": 7, "minute": 0}, "end": {"days": 0, "hour": 21, "minute": 0}}
            ],
        }
        for i in range(7)
    ],
}


def _slots(*ranges: tuple[int, int]) -> list[bool]:
    slots = [False] * 48
    for start, end in ranges:
        for idx in range(start // 30, end // 30):
            slots[idx] = True
    return slots


def _coordinator(hass) -> FamilySafetyDataUpdateCoordinator:
    entry = MockConfigEntry(domain=DOMAIN, data={"refresh_token": "x"})
    entry.add_to_hass(hass)
    coord = FamilySafetyDataUpdateCoordinator(hass, entry)
    coord._set_screentime_intervals = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    coord.async_update_listeners = MagicMock()
    coord.xbox_family = MagicMock()
    coord.xbox_family.linked = True
    coord.xbox_family.usable = True
    coord.xbox_family.async_child_xuid = AsyncMock(return_value=XUID)
    coord.xbox_family.async_set_day = AsyncMock()
    coord._accounts = {int(CHILD): SimpleNamespace(user_id=int(CHILD), first_name="Sam", surname="Doe")}
    coord.data = {
        "accounts": {
            CHILD: {
                "first_name": "Sam",
                "surname": "Doe",
                "screentime_policy": {
                    "isEnabled": True,
                    "dailyRestrictions": {
                        day: {
                            "allowance": "24:00:00",
                            "timeline": [False] * 18 + [True] * 28 + [False] * 2,
                            "allowedIntervals": [False] * 18 + [True] * 28 + [False] * 2,
                            "allottedIntervals": [{"begin": "09:00:00", "end": "23:00:00"}],
                        }
                        for day in DAY_KEYS
                    },
                },
                "xbox_screentime_policy": schedule_to_policy(XBOX_SCHEDULE),
            }
        }
    }
    return coord


# --- parsing and formatting -----------------------------------------------------


def test_parse_windows_accepts_multiple_and_midnight() -> None:
    parsed = parse_windows(["00:00-02:00", "09:00-24:00"])
    assert parsed == [(0, 120), (540, 1440)]
    assert [format_window(s, e) for s, e in parsed] == ["00:00-02:00", "09:00-24:00"]
    assert parse_windows(["8:00:00 - 10:30:00", "15:30-21:00"]) == [(480, 630), (930, 1260)]


@pytest.mark.parametrize(
    "bad",
    [
        [],
        ["not-a-window"],
        ["09:15-17:00"],
        ["09:00-17:45"],
        ["09:00:30-17:00:00"],
        ["24:00-24:30"],
        ["09:00-24:30"],
        ["25:00-26:00"],
        ["23:00-02:00"],
        ["09:00-09:00"],
        ["00:00-02:00", "02:00-09:00"],  # touching
        ["00:00-03:00", "02:00-09:00"],  # overlapping
        ["09:00-23:00", "00:00-02:00"],  # out of order
    ],
)
def test_parse_windows_rejects_invalid(bad: list[str]) -> None:
    with pytest.raises(ValueError):
        parse_windows(bad)


def test_slots_to_ranges_round_trip() -> None:
    ranges = [(0, 120), (540, 1380)]
    assert slots_to_ranges(_slots(*ranges)) == ranges
    assert slots_to_ranges([False] * 48) == []


# --- coordinator ----------------------------------------------------------------


async def test_windows_multiple_intervals_write_slots_and_cache(hass) -> None:
    coord = _coordinator(hass)
    await coord.async_set_screentime_intervals(
        CHILD, 6, 0, 0, 2, 0, "Windows", windows=[(0, 120), (540, 1440)]
    )
    expected = _slots((0, 120), (540, 1440))
    coord._set_screentime_intervals.assert_awaited_once_with(CHILD, 6, expected)
    coord.xbox_family.async_set_day.assert_not_called()

    saturday = coord.data["accounts"][CHILD]["screentime_policy"]["dailyRestrictions"]["saturday"]
    assert saturday["timeline"] == expected
    assert saturday["allowedIntervals"] == expected
    assert saturday["allottedIntervals"] == [
        {"begin": "00:00:00", "end": "02:00:00"},
        {"begin": "09:00:00", "end": "1.00:00:00"},
    ]
    coord.async_request_refresh.assert_awaited_once()


async def test_xbox_multiple_intervals_write_all_windows(hass) -> None:
    coord = _coordinator(hass)
    with patch.object(
        FamilySafetyDataUpdateCoordinator, "xbox_features", new=property(lambda self: True)
    ):
        await coord.async_set_screentime_intervals(
            CHILD, 0, 0, 0, 2, 0, "Xbox", windows=[(0, 120), (540, 1380)]
        )
    coord.xbox_family.async_set_day.assert_awaited_once_with(
        XUID, 0, intervals=[(0, 120), (540, 1380)]
    )
    coord._set_screentime_intervals.assert_not_called()
    sunday = coord.data["accounts"][CHILD]["xbox_screentime_policy"]["dailyRestrictions"]["sunday"]
    assert sunday["allowedIntervals"] == [
        {"begin": "00:00", "end": "02:00"},
        {"begin": "09:00", "end": "23:00"},
    ]


@pytest.mark.parametrize("platform", ["Windows", "Xbox"])
@pytest.mark.parametrize(
    "bad_windows",
    [
        [],
        [(0, 120), (120, 240)],
        [(540, 1380), (0, 120)],
        [(495, 600)],
        [(-30, 60)],
        [(0, 1470)],
    ],
)
async def test_coordinator_rejects_invalid_windows(hass, platform: str, bad_windows) -> None:
    coord = _coordinator(hass)
    with pytest.raises(ValueError):
        await coord.async_set_screentime_intervals(
            CHILD, 1, 0, 0, 0, 0, platform, windows=bad_windows
        )
    coord._set_screentime_intervals.assert_not_called()
    coord.xbox_family.async_set_day.assert_not_called()


# --- service validation ---------------------------------------------------------


@pytest.fixture
def service_coord(hass):
    coord = SimpleNamespace(async_set_screentime_intervals=AsyncMock())
    with patch(
        "custom_components.microsoft_family_safety._get_coordinator", return_value=coord
    ):
        _register_services(hass)
        yield coord


async def test_service_accepts_windows_list(hass, service_coord) -> None:
    await hass.services.async_call(
        DOMAIN,
        "set_screentime_intervals",
        {
            "account_id": CHILD,
            "day_of_week": 6,
            "windows": ["00:00-02:00", "09:00-24:00"],
        },
        blocking=True,
    )
    service_coord.async_set_screentime_intervals.assert_awaited_once_with(
        CHILD, 6, 0, 0, 2, 0, "Windows", [(0, 120), (540, 1440)]
    )


async def test_service_accepts_single_window_string_for_xbox(hass, service_coord) -> None:
    await hass.services.async_call(
        DOMAIN,
        "set_screentime_intervals",
        {
            "account_id": CHILD,
            "platform": "Xbox",
            "day_of_week": 5,
            "windows": "09:00-24:00",
        },
        blocking=True,
    )
    service_coord.async_set_screentime_intervals.assert_awaited_once_with(
        CHILD, 5, 9, 0, 24, 0, "Xbox", [(540, 1440)]
    )


@pytest.mark.parametrize(
    ("payload", "exc"),
    [
        ({"account_id": CHILD, "day_of_week": 1}, ServiceValidationError),
        ({"account_id": CHILD, "day_of_week": 1, "start_hour": 8}, ServiceValidationError),
        ({"account_id": CHILD, "day_of_week": 1, "end_hour": 20}, ServiceValidationError),
        (
            {
                "account_id": CHILD,
                "day_of_week": 1,
                "start_hour": 8,
                "end_hour": 20,
                "windows": ["08:00-20:00"],
            },
            ServiceValidationError,
        ),
        (
            {
                "account_id": CHILD,
                "day_of_week": 1,
                "start_minute": 0,
                "windows": ["08:00-20:00"],
            },
            ServiceValidationError,
        ),
        (
            {"account_id": CHILD, "day_of_week": 1, "windows": []},
            vol.Invalid,
        ),
        (
            {"account_id": CHILD, "day_of_week": 1, "windows": ["09:15-12:00"]},
            ServiceValidationError,
        ),
    ],
)
async def test_service_rejects_invalid_combinations(hass, service_coord, payload, exc) -> None:
    with pytest.raises(exc):
        await hass.services.async_call(
            DOMAIN, "set_screentime_intervals", payload, blocking=True
        )
    service_coord.async_set_screentime_intervals.assert_not_called()


# --- time entity ----------------------------------------------------------------


def _make_time_entity(hass, coord, day_index: int, day_key: str, *, is_start: bool):
    entity = FamilySafetyIntervalTime(
        coord, coord.entry, CHILD, day_index, day_key, day_key.capitalize(), is_start=is_start
    )
    entity.hass = hass
    entity.async_write_ha_state = MagicMock()
    return entity


async def test_time_entity_exposes_windows_and_preserves_gap(hass) -> None:
    coord = _coordinator(hass)
    sat_slots = _slots((0, 120), (540, 1440))
    sat = coord.data["accounts"][CHILD]["screentime_policy"]["dailyRestrictions"]["saturday"]
    sat["timeline"] = list(sat_slots)
    sat["allowedIntervals"] = list(sat_slots)

    start_ent = _make_time_entity(hass, coord, 6, "saturday", is_start=True)
    end_ent = _make_time_entity(hass, coord, 6, "saturday", is_start=False)

    assert start_ent.native_value == dt_time(0, 0)
    assert end_ent.native_value == dt_time(23, 59)
    assert start_ent.extra_state_attributes == {"windows": ["00:00-02:00", "09:00-24:00"]}

    coord.async_set_screentime_intervals = AsyncMock()
    await end_ent.async_set_value(dt_time(22, 30))
    coord.async_set_screentime_intervals.assert_awaited_once_with(
        CHILD, 6, 0, 0, 2, 0, windows=[(0, 120), (540, 1350)]
    )

    coord.async_set_screentime_intervals.reset_mock()
    await start_ent.async_set_value(dt_time(1, 0))
    coord.async_set_screentime_intervals.assert_awaited_once_with(
        CHILD, 6, 1, 0, 2, 0, windows=[(60, 120), (540, 1440)]
    )

    # 23:59 rounds up to midnight (1440) without collapsing the gap.
    coord.async_set_screentime_intervals.reset_mock()
    await end_ent.async_set_value(dt_time(23, 59))
    coord.async_set_screentime_intervals.assert_awaited_once_with(
        CHILD, 6, 0, 0, 2, 0, windows=[(0, 120), (540, 1440)]
    )


async def test_time_entity_rejects_crossing_gap_on_multi_window_day(hass) -> None:
    coord = _coordinator(hass)
    sat_slots = _slots((0, 120), (540, 1440))
    sat = coord.data["accounts"][CHILD]["screentime_policy"]["dailyRestrictions"]["saturday"]
    sat["timeline"] = list(sat_slots)
    sat["allowedIntervals"] = list(sat_slots)
    coord.async_set_screentime_intervals = AsyncMock()

    start_ent = _make_time_entity(hass, coord, 6, "saturday", is_start=True)
    end_ent = _make_time_entity(hass, coord, 6, "saturday", is_start=False)

    with pytest.raises(HomeAssistantError, match="multiple allowed windows"):
        await start_ent.async_set_value(dt_time(2, 0))
    with pytest.raises(HomeAssistantError, match="multiple allowed windows"):
        await end_ent.async_set_value(dt_time(9, 0))

    assert start_ent._optimistic_value is None
    assert end_ent._optimistic_value is None
    coord.async_set_screentime_intervals.assert_not_called()
