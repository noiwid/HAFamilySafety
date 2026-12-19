"""A Microsoft outage at the token endpoint is not a refused sign-in.

Only a 400/401 with a lasting OAuth error means the mobile sign-in is gone. A 5xx, a
throttle, a timeout or a garbled answer used to raise "authentication
failed", which started a reauthentication: polling stopped, and every lock
or limit change failed, until a parent signed in again, although the sign-in
itself was still good. Now the poll fails and is tried again.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.microsoft_family_safety import _pyfamilysafety_compat as compat
from custom_components.microsoft_family_safety import coordinator as coordinator_module
from custom_components.microsoft_family_safety.const import CONF_XBOX_FEATURES, DOMAIN
from custom_components.microsoft_family_safety.coordinator import (
    FamilySafetyDataUpdateCoordinator,
)


def _authenticator(answer: dict | Exception) -> SimpleNamespace:
    if isinstance(answer, Exception):
        handler = AsyncMock(side_effect=answer)
    else:
        handler = AsyncMock(return_value=answer)
    return SimpleNamespace(
        _login_lock=asyncio.Lock(),
        refresh_token="rt",
        _access_token="old",
        expires=datetime.now() - timedelta(minutes=1),
        user_id=None,
        _request_handler=handler,
    )


@pytest.mark.parametrize(
    "answer",
    [
        {"status": 503, "json": {}},
        {"status": 500, "json": {"error": "server_error"}},
        {"status": 429, "json": {"error": "temporarily_unavailable"}},
        {"status": 502, "json": None, "text": "<html>Bad Gateway</html>"},
        {"status": 400, "json": {"error": "temporarily_unavailable"}},
        {"status": 400, "json": None, "text": "<html>Bad Request</html>"},
        {"status": 200, "json": {"access_token": "a"}},
        {"status": 200, "json": {"access_token": "a", "refresh_token": "r", "expires_in": "x"}},
        asyncio.TimeoutError(),
    ],
    ids=["503", "500", "429", "502-html", "400-temporary", "400-html", "incomplete", "bad-expiry", "timeout"],
)
async def test_token_endpoint_trouble_is_transient(answer):
    authenticator = _authenticator(answer)
    with pytest.raises(compat.TokenRefreshUnavailable) as raised:
        await compat._patched_perform_refresh(authenticator)
    # The callers tell errors apart by their text: no auth words in it.
    text = str(raised.value).lower()
    assert "auth" not in text and "token" not in text and "401" not in text
    assert authenticator.refresh_token == "rt"


@pytest.mark.parametrize("status", [400, 401])
@pytest.mark.parametrize("error", ["invalid_grant", "interaction_required", "invalid_request"])
async def test_a_lasting_oauth_error_is_a_refused_sign_in(status, error):
    """Retrying these would fail forever without ever asking to sign in."""
    authenticator = _authenticator({"status": status, "json": {"error": error}})
    with pytest.raises(compat.HttpException) as raised:
        await compat._patched_perform_refresh(authenticator)
    assert not isinstance(raised.value, compat.TokenRefreshUnavailable)
    assert "authentication failed" in str(raised.value)


async def test_a_good_refresh_still_works():
    authenticator = _authenticator({
        "status": 200,
        "json": {"access_token": "new", "refresh_token": "rt2", "expires_in": 3600},
    })
    await compat._patched_perform_refresh(authenticator)
    assert authenticator._access_token == "new"
    assert authenticator.refresh_token == "rt2"


def _coordinator(hass) -> FamilySafetyDataUpdateCoordinator:
    # Xbox off: a mobile-only entry, so the poll touches nothing else first.
    entry = MockConfigEntry(
        domain=DOMAIN, data={"refresh_token": "rt"}, options={CONF_XBOX_FEATURES: False}
    )
    entry.add_to_hass(hass)
    return FamilySafetyDataUpdateCoordinator(hass, entry)


async def test_outage_at_startup_fails_the_poll_without_reauth(hass):
    coord = _coordinator(hass)
    outage = compat.TokenRefreshUnavailable("Microsoft sign-in service answered status=503")
    with (
        patch.object(coordinator_module.FamilySafety, "create", AsyncMock(side_effect=outage)),
        pytest.raises(UpdateFailed) as raised,
    ):
        await coord._async_update_data()
    assert raised.value.__cause__ is outage


async def test_outage_mid_run_fails_the_poll_without_reauth(hass):
    coord = _coordinator(hass)
    coord.api = SimpleNamespace(
        update=AsyncMock(
            side_effect=compat.TokenRefreshUnavailable(
                "Microsoft sign-in service answered status=503"
            )
        )
    )
    coord.web_api = SimpleNamespace(mobile_schedule_ok=True)
    # Again and again: never a reauthentication.
    for _ in range(3):
        with pytest.raises(UpdateFailed) as raised:
            await coord._async_update_data()
        assert isinstance(raised.value.__cause__, compat.TokenRefreshUnavailable)
    coord.api.update.assert_awaited()


async def test_invalid_grant_at_startup_still_starts_the_reauth(hass):
    coord = _coordinator(hass)
    refused = compat.HttpException(
        "authentication failed during mobile token refresh", 400, "invalid_grant"
    )
    with (
        patch.object(coordinator_module.FamilySafety, "create", AsyncMock(side_effect=refused)),
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await coord._async_update_data()
