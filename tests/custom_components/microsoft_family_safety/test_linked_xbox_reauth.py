"""A reauth of an entry with a usable Xbox link renews the mobile token only.

Since #69 a linked entry runs Xbox on the Xbox Family Settings sign-in, and
since #68 nothing else asks for the Family web session. The sign-in itself
still went through account.microsoft.com whenever Xbox was ticked, which
stored a new web session and, on accounts that Microsoft asks to confirm
their security info, started that interactive check again. With the link
usable, the reauth and the reconfigure now take the mobile OAuth path, the
stored web cookies are dropped, and the coordinator does not look for the
web session or the add-on afterwards. A refused link keeps the web sign-in,
which can link Xbox again silently.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_RECONFIGURE
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.microsoft_family_safety.config_flow import FamilySafetyConfigFlow
from custom_components.microsoft_family_safety.const import (
    CONF_AUTH_URL,
    CONF_WEB_COOKIES,
    CONF_XBOX_FEATURES,
    DOMAIN,
)
from custom_components.microsoft_family_safety.coordinator import (
    FamilySafetyDataUpdateCoordinator,
)

INFO = {"refresh_token": "M.R3_token", "user_id": "1111", "title": "Parent"}


def _flow(hass, source: str) -> FamilySafetyConfigFlow:
    flow = FamilySafetyConfigFlow()
    flow.hass = hass
    flow.context = {"source": source}
    return flow


def _entry(hass, *, xbox: bool = True) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"refresh_token": "x", "auth_user_id": "1111", CONF_WEB_COOKIES: [{"name": "MSPAuth"}]},
        options={CONF_XBOX_FEATURES: xbox},
    )
    entry.add_to_hass(hass)
    return entry


def _loaded_with_link(hass, entry, *, usable: bool) -> None:
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = SimpleNamespace(
        xbox_family=SimpleNamespace(usable=usable)
    )


@pytest.mark.parametrize("source", [SOURCE_REAUTH, SOURCE_RECONFIGURE])
@pytest.mark.parametrize(
    ("xbox", "usable", "mobile_only"),
    [
        (True, True, True),  # Xbox on its own sign-in: no web session needed
        (True, False, False),  # link refused: the web sign-in can link it again
        (False, False, True),  # Xbox off: mobile only, as before
    ],
)
async def test_sign_in_route_follows_the_xbox_link(hass, source, xbox, usable, mobile_only):
    entry = _entry(hass, xbox=xbox)
    _loaded_with_link(hass, entry, usable=usable)
    flow = _flow(hass, source)
    with patch.object(flow, "_get_existing_entry", return_value=entry):
        await flow._async_check_xbox_link(entry)
        assert flow._mobile_only() is mobile_only


async def test_an_entry_that_is_not_loaded_reads_its_stored_link(hass):
    entry = _entry(hass)
    flow = _flow(hass, SOURCE_REAUTH)
    stored = MagicMock(usable=True, async_load=AsyncMock())
    with (
        patch.object(flow, "_get_existing_entry", return_value=entry),
        patch(
            "custom_components.microsoft_family_safety.xbox_family_api.XboxFamilyAPI",
            return_value=stored,
        ),
    ):
        await flow._async_check_xbox_link(entry)
        assert flow._mobile_only() is True
    stored.async_load.assert_awaited_once()


async def test_a_new_entry_with_xbox_keeps_the_web_sign_in(hass):
    """No link exists before the entry does: setup is unchanged."""
    flow = _flow(hass, "user")
    flow._pending_options = {CONF_XBOX_FEATURES: True}
    assert flow._mobile_only() is False


async def test_linked_reauth_drops_the_web_cookies(hass):
    entry = _entry(hass)
    _loaded_with_link(hass, entry, usable=True)
    flow = _flow(hass, SOURCE_REAUTH)
    with (
        patch.object(flow, "_get_existing_entry", return_value=entry),
        patch.object(flow, "async_update_and_abort", return_value={"type": "abort"}) as update,
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        await flow._async_check_xbox_link(entry)
        await flow._async_finish_manual_auth(dict(INFO))
    assert update.call_args.kwargs["data_updates"][CONF_WEB_COOKIES] is None


def _coordinator(hass, *, cookies: bool, usable: bool, auth_url: str | None = None):
    data = {"refresh_token": "x"}
    if cookies:
        data[CONF_WEB_COOKIES] = [{"name": "MSPAuth"}]
    if auth_url:
        data[CONF_AUTH_URL] = auth_url
    entry = MockConfigEntry(domain=DOMAIN, data=data, options={CONF_XBOX_FEATURES: True})
    entry.add_to_hass(hass)
    coord = FamilySafetyDataUpdateCoordinator(hass, entry)
    coord.xbox_family = MagicMock(linked=usable, usable=usable)
    coord._request_reauth = MagicMock()
    coord._addon_client = MagicMock(load_cookies=AsyncMock(return_value=None))
    coord.web_api = SimpleNamespace(mobile_schedule_ok=False)
    return coord


async def test_no_web_session_nor_add_on_looked_for_once_retired(hass):
    """Even on the first poll, before the mobile schedule has answered."""
    coord = _coordinator(hass, cookies=False, usable=True)
    await coord._async_load_web_cookies()
    coord._addon_client.load_cookies.assert_not_awaited()
    coord._request_reauth.assert_not_called()


@pytest.mark.parametrize(
    ("usable", "auth_url"),
    [
        (False, None),  # link refused: the web session is needed again
        (True, "http://addon.local:8098"),  # an add-on entry keeps its add-on
    ],
)
async def test_web_session_still_looked_for_otherwise(hass, usable, auth_url):
    coord = _coordinator(hass, cookies=False, usable=usable, auth_url=auth_url)
    await coord._async_load_web_cookies()
    coord._addon_client.load_cookies.assert_awaited_once()


async def test_stored_cookies_are_still_used(hass):
    """An entry that still has its web session keeps it until a reauth."""
    coord = _coordinator(hass, cookies=True, usable=True)
    assert coord._web_session_retired is False


async def test_schedules_never_go_through_the_add_on_once_retired(hass):
    """Reads and the write fallback stay on the integration's own client."""
    coord = _coordinator(hass, cookies=False, usable=True)
    addon = coord._addon_client = MagicMock(
        fetch_screentime=AsyncMock(),
        set_screentime_allowance=AsyncMock(),
        set_screentime_intervals=AsyncMock(),
    )
    coord.web_api = SimpleNamespace(
        get_screentime_policy=AsyncMock(return_value={"dailyRestrictions": {}}),
        set_mobile_screentime_allowance=AsyncMock(side_effect=RuntimeError("refused")),
        set_mobile_screentime_intervals=AsyncMock(side_effect=RuntimeError("refused")),
        set_screentime_allowance=AsyncMock(return_value=True),
        set_screentime_intervals=AsyncMock(return_value=True),
    )
    assert await coord._fetch_screentime_policy("1") == {"dailyRestrictions": {}}
    assert await coord._set_screentime_allowance("1", 0, 2, 0) is True
    assert await coord._set_screentime_intervals("1", 0, [True] * 48) is True
    addon.fetch_screentime.assert_not_awaited()
    addon.set_screentime_allowance.assert_not_awaited()
    addon.set_screentime_intervals.assert_not_awaited()


async def test_a_left_over_add_on_does_not_report_an_expired_session(hass):
    coord = _coordinator(hass, cookies=False, usable=True)
    coord._addon_client = SimpleNamespace(last_error_code="LOGIN_REDIRECT")
    coord._fetch_screentime_policy = AsyncMock(return_value=None)
    coord.web_api = SimpleNamespace(
        get_web_browsing_settings=AsyncMock(return_value=None),
        get_content_settings=AsyncMock(return_value=None),
        get_app_limits_enabled=AsyncMock(return_value=None),
        get_web_activity=AsyncMock(return_value=None),
        web_session_state="missing",
    )
    result = await coord._async_fetch_web_reads("1")
    assert result["web_session_expired"] is False
