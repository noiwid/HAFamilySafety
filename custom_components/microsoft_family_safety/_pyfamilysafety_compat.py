"""Runtime compatibility patches for pyfamilysafety 1.1.2.

The pinned PyPI release of ``pyfamilysafety`` (1.1.2) has several problems
that surface on Home Assistant, especially on Python 3.14:

1. ``Authenticator._request_handler`` creates a brand new
   ``aiohttp.ClientSession()`` on *every* auth/refresh request and never
   reuses Home Assistant's shared session. Beyond leaking sessions, this is
   the line that throws ``TypeError: 'ClientSession' object is not callable``
   when another component in the same process has replaced the
   ``aiohttp.ClientSession`` symbol with an instance (observed in the wild
   together with the Family Link integration — see issue #22). It is also the
   root cause of the cascading 400/401 failures in issues #20 and #23.

2. ``_request_handler`` calls ``await resp.json()`` unconditionally. When
   Microsoft answers an expired/invalid session with an HTML error page
   (the recurring 400 in issue #23), that call raises and crashes the whole
   update cycle instead of surfacing a clean status code.

3. ``Authenticator.perform_refresh`` silently returns when Microsoft rejects
   a refresh-token grant. The stale access token is then reused until the
   mobile API answers ``HTTP Unauthorized``.

4. In 1.1.2 ``Authenticator.access_token`` is the raw token value. Newer
   releases expose the complete ``MSAuth1.0`` Authorization value instead.
   Code written against the newer API can therefore send a raw token to the
   mobile aggregator and receive ``Authentication.BadCompactTicket``.

5. The combined client preferred slow private web endpoints for data that is
   also available from the authenticated mobile aggregator. A web timeout could
   therefore hide otherwise readable policy data and make every coordinator
   cycle take more than a minute.

6. The supplied browser HAR proves that the active Windows/per-device screen-
   time schedule is read directly from ``/family/api/st?childId=...``. Earlier
   compatibility code guessed that the mobile PATCH schedule resource might
   also support GET, which Microsoft rejects with HTTP 400.

7. Runtime logs show intermittent ``Timeout while contacting DNS servers``
   errors from aiohttp's resolver path, including for both account.microsoft.com
   and the mobile aggregator. The Family web client therefore uses an explicit
   threaded system resolver with IPv4, matching the successful browser HAR's
   IPv4 transport while leaving the rest of Home Assistant untouched.

8. ``Account.update`` lets a single Microsoft 404
   ``Family.UnableToFindTargetResource`` / ``RosterError`` abort the whole
   roster load, so one child whose node Microsoft cannot resolve (a reset
   device, or a school/work Entra ID account on the same machine, issue #42)
   blocks every entity of every child. The tolerant replacement keeps that
   child with empty data for the failing endpoint and records the failure in
   ``Account.roster_errors`` for the coordinator to surface.

9. ``Account._get_overrides`` reads the device-limits overrides from the old
   ``/v1`` route, counts extra time as a lock and knows Windows only by the
   name "Windows" (Microsoft now also lists it as "Desktop"). The replacement
   reads the ``/v4`` route with ``Plat-Info: ALL`` that the Family Safety app
   and current pyfamilysafety use, and decides what is locked with
   ``mobile_overrides``. An answer without the platforms list keeps the last
   known locks instead of reading as "nothing locked". With no locks known
   yet (the first poll, or only such answers so far) that child gets no locks
   and the read is listed in its ``Account.roster_errors``, so one child
   whose answer lacks the list never fails the update for every child.

This module patches those paths while keeping token values out of the log.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import inspect
import logging
import time
from typing import Any

import aiohttp
from datetime import date, time as dt_time
from urllib.parse import quote_plus

from pyfamilysafety import FamilySafety
from pyfamilysafety import application as _pfs_application
from pyfamilysafety import const as _pfs_const
from pyfamilysafety.account import Account
from pyfamilysafety.helpers import API_TIMEZONE, localise_datetime
from pyfamilysafety.api import FamilySafetyAPI
from pyfamilysafety.authenticator import Authenticator
from pyfamilysafety.authenticator.const import (
    CLIENT_ID,
    SCOPE,
    TOKEN_ENDPOINT,
    USER_AGENT,
)
from pyfamilysafety.exceptions import HttpException, Unauthorized

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .mobile_overrides import (
    MOBILE_OVERRIDES_PATH,
    MOBILE_OVERRIDES_PLAT_INFO,
    is_overrides_document,
    mobile_blocked_platforms,
    mobile_extra_time,
    mobile_lock_of,
)

_LOGGER = logging.getLogger(__name__)


class TokenRefreshUnavailable(HttpException):
    """Microsoft's token endpoint gave no usable answer, and did not refuse the grant.

    A 5xx, a throttle, a timeout, a dropped connection or a garbled answer:
    the sign-in is not known to be bad, so this is no reason to
    reauthenticate (which stops polling until a parent signs in again). The
    poll fails and is tried again. Only a 400/401 carrying an OAuth error
    that is not temporary means the sign-in is gone.

    The message names neither the endpoint nor "auth"/"token": the callers
    tell errors apart by their text.
    """


#: Token endpoint answers that mean the refresh grant itself is dead, unless
#: the OAuth error says the trouble is temporary.
_REAUTH_STATUSES = frozenset({400, 401})
_TEMPORARY_OAUTH_ERRORS = frozenset({"temporarily_unavailable", "server_error"})


def grant_refused(status: object, error: str | None) -> bool:
    """Whether a token endpoint answer means the sign-in must be done again."""
    return (
        status in _REAUTH_STATUSES
        and error is not None
        and error not in _TEMPORARY_OAUTH_ERRORS
    )


# Markers so we never double-patch.
_REQUEST_PATCH_MARKER = "_hafs_shared_session_patch"
_REFRESH_PATCH_MARKER = "_hafs_refresh_validation_patch"
_API_PATCH_MARKER = "_hafs_unauthorized_retry_patch"
_WEB_API_HEADER_PATCH_MARKER = "_hafs_mobile_authorization_header_patch"
_DATA_SOURCE_PATCH_MARKER = "_hafs_mobile_first_data_sources_patch"
_WEB_PROBE_PATCH_MARKER = "_hafs_web_probe_backoff_patch"
_CONNECTION_STATE_PATCH_MARKER = "_hafs_connection_state_diagnostics_patch"
_ROSTER_TOLERANCE_PATCH_MARKER = "_hafs_roster_tolerance_patch"
_APP_PLATFORM_PATCH_MARKER = "_hafs_app_platform_patch"
_APP_NAME_PATCH_MARKER = "_hafs_app_display_name_patch"
_V4_OVERRIDES_PATCH_MARKER = "_hafs_v4_overrides_read_patch"
_PARALLEL_ROSTER_PATCH_MARKER = "_hafs_parallel_roster_patch"
_PARALLEL_PENDING_PATCH_MARKER = "_hafs_parallel_pending_patch"
_PARALLEL_USAGE_PATCH_MARKER = "_hafs_parallel_usage_patch"
_PENDING_LOG_PATCH_MARKER = "_hafs_pending_log_patch"
#: Fixed text of every debug line about the pending requests, to search the log for.
PENDING_LOG_TAG = "[pending-requests]"
_PENDING_PROBE_PLATFORMS = ("ALL", "Xbox")

# pyfamilysafety endpoint key for the /v4 overrides read.
_V4_OVERRIDES_ENDPOINT = "hafs_get_override_device_restrictions_v4"
#: Account attribute set while its blocked_platforms are a stand-in (no
#: overrides document read yet), cleared by the first document.
_OVERRIDES_UNREAD_ATTR = "_hafs_overrides_unread"
#: Recorded in roster_errors when the overrides answer has no platform list.
_NO_PLATFORM_LIST = "The device-limits overrides answer has no platform list"

# Back off private account.microsoft.com probes after transport failures. Mobile
# data continues to refresh normally during the backoff window.
_WEB_BACKOFF_SECONDS = 30 * 60

#: Fragments of Microsoft's "node not found" answer on the mobile aggregator.
#: The token is valid; Microsoft simply cannot resolve one family member's
#: resource (typically a reset or decommissioned device still listed in the
#: roster, or a device enrolled in a school/work Entra ID tenant).
_STALE_ROSTER_MARKERS = (
    "unabletofindtargetresource",
    "rostererror",
    "unable to find the node",
)

#: (user_id, endpoint) pairs already reported at WARNING level, so a roster
#: error that persists across polls is logged once and then only at DEBUG.
_ROSTER_WARNED: set[tuple[str, str]] = set()


def is_stale_roster_error(text: str) -> bool:
    """Return True for Microsoft's "device/node not found in roster" 404."""
    lowered = (text or "").lower()
    return any(marker in lowered for marker in _STALE_ROSTER_MARKERS)


def locks_unknown(account: Any) -> bool:
    """True while an account's Windows/Mobile locks have never been read.

    Its ``blocked_platforms`` is then an empty stand-in that keeps the update
    going (see _patch_v4_overrides_read and _patch_account_roster_tolerance),
    not an answer: nothing may read it as "unlocked".
    """
    return getattr(account, _OVERRIDES_UNREAD_ATTR, False) is True


def set_locks_read(account: Any) -> None:
    """Mark an account's locks as read from an overrides document."""
    setattr(account, _OVERRIDES_UNREAD_ATTR, False)


def _empty_screentime_report() -> dict[str, Any]:
    """Shape ``Device.from_dict`` and the usage aggregates can consume safely."""
    return {
        "deviceUsageAggregates": {
            "deviceAggregates": [],
            "totalScreenTime": 0,
            "dailyAverage": 0,
        }
    }

# The HA-managed session, injected at setup time.
_shared_session: aiohttp.ClientSession | None = None


def set_shared_session(session: aiohttp.ClientSession) -> None:
    """Register the Home Assistant shared aiohttp session for the patch."""
    global _shared_session
    _shared_session = session


async def _patched_request_handler(
    self: Authenticator,
    method: str,
    url: str,
    body: Any = None,
    headers: dict | None = None,
    data: Any = None,
) -> dict:
    """Drop-in replacement for ``Authenticator._request_handler``.

    Reuses the shared HA session instead of creating a new ClientSession,
    and decodes the response body defensively.
    """
    response: dict = {"status": 0, "text": "", "json": "", "headers": ""}

    session = _shared_session
    if session is None or session.closed:
        _LOGGER.debug("Shared session unavailable, using a temporary session")
        session_cm = aiohttp.ClientSession()
    else:
        session_cm = None

    active_session = session_cm if session_cm is not None else session

    req_headers = {
        "user-agent": USER_AGENT,
        "X-Requested-With": "com.microsoft.familysafety",
    }
    if headers:
        req_headers.update(headers)

    try:
        async with active_session.request(
            method=method,
            url=url,
            json=body,
            headers=req_headers,
            data=data,
        ) as resp:
            response["status"] = resp.status
            response["text"] = await resp.text()
            response["headers"] = resp.headers
            try:
                response["json"] = await resp.json(content_type=None)
            except (aiohttp.ContentTypeError, ValueError):
                _LOGGER.debug(
                    "Auth response from %s was not JSON (status %s)",
                    url, resp.status,
                )
                response["json"] = {}
    finally:
        if session_cm is not None:
            await session_cm.close()

    return response


def _set_access_token(authenticator: Authenticator, token: str) -> None:
    """Set the raw access token across pyfamilysafety API versions."""
    if hasattr(authenticator, "_access_token"):
        authenticator._access_token = token
    else:
        authenticator.access_token = token


def authenticator_authorization_header(authenticator: Authenticator) -> str:
    """Return the mobile API Authorization value across library versions."""
    value = str(getattr(authenticator, "access_token", "") or "")
    if not value:
        return value
    if value.lstrip().lower().startswith("msauth1.0 "):
        return value
    return f'MSAuth1.0 usertoken="{value}", type="MSACT"'


def _oauth_error(payload: object) -> str | None:
    """Extract a non-secret OAuth error code."""
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if isinstance(error, str):
        return error
    if isinstance(error, dict) and error.get("code"):
        return str(error["code"])
    return None


async def _patched_perform_refresh(self: Authenticator) -> None:
    """Refresh the mobile token and fail when Microsoft rejects the grant."""
    lock = self._login_lock
    if lock.locked():
        _LOGGER.debug("Mobile token refresh already in progress; waiting")
        async with lock:
            pass
        if authenticator_access_token_expired(self):
            # The refresh it waited for failed and raised its own error (a
            # refused grant there starts the reauthentication).
            raise TokenRefreshUnavailable(
                "Microsoft sign-in refresh in progress elsewhere did not finish"
            )
        return

    async with lock:
        old_refresh_token = self.refresh_token
        _LOGGER.info(
            "Refreshing Microsoft Family Safety mobile access token "
            "(previous_expiry=%s)",
            self.expires.isoformat() if isinstance(self.expires, datetime) else None,
        )

        form = aiohttp.FormData()
        form.add_field("client_id", CLIENT_ID)
        form.add_field("refresh_token", old_refresh_token or "")
        form.add_field("grant_type", "refresh_token")
        form.add_field("scope", SCOPE)

        try:
            tokens = await self._request_handler(
                method="POST", url=TOKEN_ENDPOINT, data=form
            )
        except Exception as err:
            _LOGGER.warning(
                "Microsoft Family Safety mobile token refresh request failed: %s",
                type(err).__name__,
            )
            raise TokenRefreshUnavailable(
                f"Microsoft sign-in service unreachable ({type(err).__name__})"
            ) from err

        status = tokens.get("status")
        payload = tokens.get("json")
        error = _oauth_error(payload)
        if grant_refused(status, error):
            _LOGGER.error(
                "Microsoft Family Safety mobile token refresh rejected: "
                "status=%s error=%s",
                status, error,
            )
            raise HttpException(
                "authentication failed during mobile token refresh",
                status,
                error,
            )
        if status != 200 or not isinstance(payload, dict):
            # A 5xx, a throttle, or anything else that is not a refused
            # grant: try again later, keep the sign-in.
            _LOGGER.warning(
                "Microsoft Family Safety mobile token refresh failed, will retry: "
                "status=%s error=%s",
                status, error,
            )
            raise TokenRefreshUnavailable(
                f"Microsoft sign-in service answered status={status}"
            )

        access_token = payload.get("access_token")
        refresh_token = payload.get("refresh_token")
        expires_in = payload.get("expires_in")
        if not access_token or not refresh_token or expires_in is None:
            _LOGGER.error(
                "Microsoft Family Safety mobile token refresh returned an "
                "incomplete response (status=%s)",
                status,
            )
            raise TokenRefreshUnavailable(
                "Microsoft sign-in service gave an incomplete answer"
            )

        try:
            expires_seconds = int(expires_in)
        except (TypeError, ValueError) as err:
            raise TokenRefreshUnavailable(
                "Microsoft sign-in service gave an invalid expiry"
            ) from err

        _set_access_token(self, str(access_token))
        self.expires = datetime.now() + timedelta(seconds=expires_seconds)
        self.refresh_token = str(refresh_token)
        if payload.get("user_id") is not None:
            self.user_id = payload["user_id"]

        _LOGGER.info(
            "Microsoft Family Safety mobile token refresh succeeded "
            "(expires_in=%ss refresh_token_rotated=%s)",
            expires_seconds,
            bool(old_refresh_token and self.refresh_token != old_refresh_token),
        )


_original_send_request = FamilySafetyAPI.send_request


async def _patched_send_request(
    self: FamilySafetyAPI,
    endpoint: str,
    body: object = None,
    headers: dict | None = None,
    platform: str | None = None,
    **kwargs: Any,
):
    """Retry one mobile API 401 after forcing a fresh access token."""
    try:
        return await _original_send_request(
            self,
            endpoint,
            body=body,
            headers=headers,
            platform=platform,
            **kwargs,
        )
    except Unauthorized as err:
        authenticator = getattr(self, "authenticator", None)
        if authenticator is None:
            raise HttpException(
                "authentication failed: mobile API returned HTTP Unauthorized"
            ) from err

        _LOGGER.warning(
            "Microsoft Family Safety mobile API returned HTTP Unauthorized "
            "for endpoint=%s; forcing one token refresh and retry",
            endpoint,
        )
        await authenticator.perform_refresh()

        session = getattr(self, "_session", None)
        if session is not None:
            try:
                session.headers.pop("Authorization")
            except KeyError:
                pass

        try:
            result = await _original_send_request(
                self,
                endpoint,
                body=body,
                headers=headers,
                platform=platform,
                **kwargs,
            )
        except Unauthorized as retry_err:
            _LOGGER.error(
                "Microsoft Family Safety mobile API still returned HTTP "
                "Unauthorized after token refresh for endpoint=%s",
                endpoint,
            )
            raise HttpException(
                "authentication failed: HTTP Unauthorized after mobile token refresh"
            ) from retry_err

        _LOGGER.info(
            "Microsoft Family Safety mobile API recovered after forced token "
            "refresh for endpoint=%s",
            endpoint,
        )
        return result


def _patch_combined_client_mobile_header() -> bool:
    """Normalize the combined client's mobile Authorization header."""
    try:
        from .api_client import FamilySafetyWebAPI
    except (ImportError, AttributeError):
        return False

    original = FamilySafetyWebAPI._build_headers
    if getattr(original, _WEB_API_HEADER_PATCH_MARKER, False):
        return False

    def _patched_build_headers(self) -> dict[str, str]:
        headers = original(self)
        current = headers.get("Authorization", "")
        normalized = authenticator_authorization_header(self._authenticator)
        headers["Authorization"] = normalized
        if current != normalized and not getattr(
            self, "_legacy_mobile_auth_header_logged", False
        ):
            _LOGGER.debug(
                "Normalized legacy pyfamilysafety raw mobile access token to "
                "MSAuth1.0 Authorization format"
            )
            self._legacy_mobile_auth_header_logged = True
        return headers

    setattr(_patched_build_headers, _WEB_API_HEADER_PATCH_MARKER, True)
    FamilySafetyWebAPI._build_headers = _patched_build_headers
    return True


def _patch_web_probe_backoff() -> bool:
    """Back off browser-session probes after transport failures."""
    try:
        from .api_client import FamilySafetyWebAPI
    except (ImportError, AttributeError):
        return False

    original = FamilySafetyWebAPI.async_check_web_session
    if getattr(original, _WEB_PROBE_PATCH_MARKER, False):
        return False

    async def _patched_check_web_session(self) -> bool:
        now = time.monotonic()
        backoff_until = float(getattr(self, "_web_probe_backoff_until", 0.0) or 0.0)
        if backoff_until > now:
            error = str(getattr(self, "_web_probe_backoff_error", "TIMEOUT"))
            self.web_session_state = "error"
            self.last_web_error_code = error
            _LOGGER.debug(
                "Skipping Microsoft account web-session probe during transport backoff "
                "(error=%s remaining=%ds)",
                error,
                int(backoff_until - now),
            )
            return False

        result = await original(self)
        if self.web_session_state == "error" and self.last_web_error_code in {
            "TIMEOUT",
            "NETWORK_ERROR",
        }:
            self._web_probe_backoff_until = time.monotonic() + _WEB_BACKOFF_SECONDS
            self._web_probe_backoff_error = self.last_web_error_code
            _LOGGER.debug(
                "Backing off Microsoft account web-session probes for %d seconds "
                "after %s",
                _WEB_BACKOFF_SECONDS,
                self.last_web_error_code,
            )
        elif self.web_session_state == "authenticated":
            self._web_probe_backoff_until = 0.0
            self._web_probe_backoff_error = None
        return result

    setattr(_patched_check_web_session, _WEB_PROBE_PATCH_MARKER, True)
    FamilySafetyWebAPI.async_check_web_session = _patched_check_web_session
    return True


def _patch_combined_client_data_sources() -> bool:
    """Prefer authenticated mobile reads and HAR-confirmed policy reads."""
    try:
        from .api_client import FamilySafetyWebAPI
    except (ImportError, AttributeError):
        return False

    original_web_browsing = FamilySafetyWebAPI.get_web_browsing_settings
    original_content_settings = FamilySafetyWebAPI.get_content_settings
    original_screentime_policy = FamilySafetyWebAPI.get_screentime_policy
    if getattr(original_web_browsing, _DATA_SOURCE_PATCH_MARKER, False):
        return False

    async def _patched_get_web_browsing_settings(self, child_id: str):
        self.web_browsing_source = None
        self.web_browsing_status = "checking"
        try:
            # Without exceptions=true the blocked/allowed sites come back as an
            # empty list (the Family Safety app always asks for them, #64).
            result = await self._request(
                "GET", f"/v1/WebRestrictions/{child_id}", params={"exceptions": "true"}
            )
        except Exception as err:
            self.web_browsing_status = "mobile_error"
            _LOGGER.debug(
                "Mobile WebRestrictions read failed for child=%s; trying web fallback: %r",
                child_id,
                err,
            )
        else:
            if isinstance(result, dict):
                exceptions = result.get("exceptions")
                if isinstance(exceptions, list):
                    sites = [e for e in exceptions if isinstance(e, dict) and e.get("website")]
                    result.setdefault(
                        "blockedSites", [e["website"] for e in sites if not e.get("allowed")]
                    )
                    result.setdefault(
                        "allowedSites", [e["website"] for e in sites if e.get("allowed")]
                    )
                self.web_browsing_source = "mobile"
                self.web_browsing_status = "ok"
                _LOGGER.debug(
                    "Loaded web browsing restrictions from mobile API for child=%s",
                    child_id,
                )
                return result
            self.web_browsing_status = "mobile_no_data"

        if not self.has_web_cookies:
            return None

        try:
            result = await original_web_browsing(self, child_id)
        except Exception as err:
            self.web_browsing_source = "web"
            self.web_browsing_status = "web_error"
            _LOGGER.debug("Family web WebRestrictions fallback failed: %r", err)
            return None
        self.web_browsing_source = "web"
        if isinstance(result, dict):
            self.web_browsing_status = "ok"
            return result
        self.web_browsing_status = str(
            self.last_web_error_code or "web_no_data"
        ).lower()
        return None

    async def _patched_get_content_settings(self, child_id: str):
        self.content_settings_source = "mobile"
        self.content_settings_status = "checking"
        try:
            result = await original_content_settings(self, child_id)
        except Exception:
            self.content_settings_status = "error"
            raise
        self.content_settings_status = "ok" if isinstance(result, dict) else "no_data"
        return result

    async def _patched_get_screentime_policy(
        self, child_id: str, platform: str = "Windows",
        *, require_child_match: bool = False,
    ):
        """Read the Windows policy: mobile API first, Family web /st as fallback."""
        self.screentime_policy_status = "checking"
        self.screentime_policy_source = None

        try:
            policy = await self.get_mobile_screentime_policy(child_id, platform)
        except Exception as err:  # noqa: BLE001 - fall back to the web path
            _LOGGER.debug("Mobile screen-time schedule read failed: %r", err)
            policy = None
        if policy is not None:
            self.screentime_policy_status = "ok"
            self.screentime_policy_source = "mobile_v4"
            return policy

        now = time.monotonic()
        backoff_until = float(getattr(self, "_family_web_backoff_until", 0.0) or 0.0)
        if backoff_until > now:
            self.screentime_policy_status = "web_api_backoff"
            self.web_api_state = "backoff"
            _LOGGER.debug(
                "Skipping Family web screen-time policy request during backoff "
                "(remaining=%ds)",
                int(backoff_until - now),
            )
            return None

        st_url = f"{self.WEB_API_BASE}/family/api/st"
        result = await self._web_request(
            "GET", st_url, params={"childId": str(child_id)}
        )
        policy = self._normalize_screentime_policy(
            result, child_id, require_child_match=require_child_match
        )
        if policy is not None:
            self.screentime_policy_status = "ok"
            self.screentime_policy_source = "st_har"
            self._family_web_backoff_until = 0.0
            _LOGGER.info(
                "Loaded screen-time weekday policy from HAR-confirmed Family /st endpoint "
                "for child=%s",
                child_id,
            )
            return policy

        st_error = self.last_web_error_code
        if st_error == "LOGIN_REDIRECT":
            self.screentime_policy_status = "session_expired"
            return None
        if st_error in {"TIMEOUT", "NETWORK_ERROR"}:
            self.screentime_policy_status = (
                "web_api_timeout" if st_error == "TIMEOUT" else "web_api_network_error"
            )
            self._family_web_backoff_until = time.monotonic() + _WEB_BACKOFF_SECONDS
            _LOGGER.debug(
                "Backing off Family web policy requests for %d seconds after %s on /st",
                _WEB_BACKOFF_SECONDS,
                st_error,
            )
            return None

        policy = await original_screentime_policy(
            self, child_id, platform, require_child_match=require_child_match
        )
        if policy is not None:
            self._family_web_backoff_until = 0.0
            return policy

        if self.last_web_error_code in {"TIMEOUT", "NETWORK_ERROR"}:
            self._family_web_backoff_until = time.monotonic() + _WEB_BACKOFF_SECONDS
            _LOGGER.debug(
                "Backing off Family web policy requests for %d seconds after %s",
                _WEB_BACKOFF_SECONDS,
                self.last_web_error_code,
            )
        return None

    setattr(_patched_get_web_browsing_settings, _DATA_SOURCE_PATCH_MARKER, True)
    FamilySafetyWebAPI.get_web_browsing_settings = _patched_get_web_browsing_settings
    FamilySafetyWebAPI.get_content_settings = _patched_get_content_settings
    FamilySafetyWebAPI.get_screentime_policy = _patched_get_screentime_policy
    return True


def _patch_connection_state_diagnostics() -> bool:
    """Expose per-dataset sources and do not recommend reauth for timeouts."""
    try:
        from .coordinator import FamilySafetyDataUpdateCoordinator
    except (ImportError, AttributeError):
        return False

    original = FamilySafetyDataUpdateCoordinator.connection_state
    if getattr(original, _CONNECTION_STATE_PATCH_MARKER, False):
        return False

    def _patched_connection_state(self) -> dict[str, Any]:
        state = original(self)
        web_error = state.get("web_last_error_code")
        if web_error in {"TIMEOUT", "NETWORK_ERROR"} and not state.get(
            "reauth_required"
        ):
            state["reauth_recommended"] = False

        api = getattr(self, "web_api", None)
        state.update(
            {
                "web_browsing_source": getattr(api, "web_browsing_source", None),
                "web_browsing_status": getattr(api, "web_browsing_status", "unknown"),
                "content_settings_source": getattr(api, "content_settings_source", None),
                "content_settings_status": getattr(api, "content_settings_status", "unknown"),
                "screentime_policy_source": getattr(
                    api, "screentime_policy_source", None
                ),
                "screentime_policy_endpoint": "/family/api/st",
                "web_transport": getattr(api, "_hafs_web_transport", "default"),
                "web_probe_backoff_active": bool(
                    api
                    and float(getattr(api, "_web_probe_backoff_until", 0.0) or 0.0)
                    > time.monotonic()
                ),
                "family_web_backoff_active": bool(
                    api
                    and float(getattr(api, "_family_web_backoff_until", 0.0) or 0.0)
                    > time.monotonic()
                ),
            }
        )
        return state

    setattr(_patched_connection_state, _CONNECTION_STATE_PATCH_MARKER, True)
    FamilySafetyDataUpdateCoordinator.connection_state = _patched_connection_state
    return True


def _patch_app_platform() -> bool:
    """Send the right Plat-Info header for every Windows app.

    pyfamilysafety 1.1.2's ``application.get_platform`` only knows the ``x:``,
    ``appx:`` and ``a:`` prefixes, so blocking or unblocking a ``win32:`` app
    (Steam, CurseForge, javaw...) sent no Plat-Info and Microsoft answered
    400 "The platform field is required" (#54). It also took the PC apps whose
    id is ``x:windowsplt:...`` for Xbox ones. ``Application.block_app`` and
    ``unblock_app`` look the helper up as a module global at call time, so
    replacing it there is enough.
    """
    current = _pfs_application.get_platform
    if getattr(current, _APP_PLATFORM_PATCH_MARKER, False):
        return False
    original = current

    def _patched_get_platform(app_id: str):
        if isinstance(app_id, str) and app_id.lower().startswith(("win32:", "x:windowsplt")):
            return "WINDOWS"
        return original(app_id)

    setattr(_patched_get_platform, _APP_PLATFORM_PATCH_MARKER, True)
    _pfs_application.get_platform = _patched_get_platform
    return True


def _app_block_body(app: Any, block_state: str) -> dict[str, Any]:
    """pyfamilysafety's block/unblock body, with the app's name kept."""
    return {
        "appId": app.app_id,
        "appTimeEnforcementPolicy": "WeekendAndWeekday",
        "blockState": block_state,
        "blocked": False,
        "displayName": app.name or app.app_id,
        "enabled": True,
    }


def _patch_app_display_name() -> bool:
    """Keep an app's name when blocking or unblocking it.

    pyfamilysafety 1.1.2's ``Application.block_app`` and ``unblock_app`` send
    the app id as ``displayName``. Microsoft stores it, so every block or
    unblock renamed the app to its id (``x:xboxplt:...``) in the activity
    report and in this integration's Applications sensor. The body is
    otherwise unchanged.
    """
    application = _pfs_application.Application
    if getattr(application.block_app, _APP_NAME_PATCH_MARKER, False):
        return False

    async def _send(app: Any, block_state: str) -> None:
        await app._api.send_request(
            endpoint="set_app_policy",
            body=_app_block_body(app, block_state),
            USER_ID=app._user_id,
            APP_ID=app.app_id,
            platform=_pfs_application.get_platform(app.app_id),
        )

    async def _patched_block_app(self) -> None:
        await _send(self, "BlockedAlways")
        self.blocked = True

    async def _patched_unblock_app(self) -> None:
        await _send(self, "NotBlocked")
        self.blocked = False

    for func in (_patched_block_app, _patched_unblock_app):
        setattr(func, _APP_NAME_PATCH_MARKER, True)
    application.block_app = _patched_block_app
    application.unblock_app = _patched_unblock_app
    return True


def _patch_v4_overrides_read() -> bool:
    """Read the device-limits overrides from the /v4 route (see 9. above)."""
    current = Account._get_overrides
    if getattr(current, _V4_OVERRIDES_PATCH_MARKER, False):
        return False
    _pfs_const.ENDPOINTS[_V4_OVERRIDES_ENDPOINT] = {
        "url": "{BASE_URL}" + MOBILE_OVERRIDES_PATH.replace("{child_id}", "{USER_ID}"),
        "method": "GET",
    }

    async def _patched_get_overrides(self: Account) -> None:
        response = await self._api.send_request(
            endpoint=_V4_OVERRIDES_ENDPOINT,
            platform=MOBILE_OVERRIDES_PLAT_INFO,
            USER_ID=self.user_id,
        )
        state = response.get("json") if isinstance(response, dict) else None
        if not is_overrides_document(state):
            # An HTML page, an empty body (HTTP 204) or any other answer
            # without the platforms list says nothing about the locks: reading
            # it as "no locks" would show a locked child as unlocked. Keep the
            # last known state.
            if (
                self.blocked_platforms is None
                or getattr(self, _OVERRIDES_UNREAD_ATTR, False) is True
            ):
                # None known yet: only this child's locks are unknown (an
                # empty stand-in, marked so nothing reads it as "unlocked"),
                # listed as a roster error, instead of failing every child's
                # update (Account.update gathers all requests).
                if self.blocked_platforms is None:
                    self.blocked_platforms = []
                setattr(self, _OVERRIDES_UNREAD_ATTR, True)
                errors = getattr(self, "roster_errors", None)
                if isinstance(errors, dict):
                    errors["overrides"] = _NO_PLATFORM_LIST
                key = (str(self.user_id), "overrides")
                _LOGGER.log(
                    logging.DEBUG if key in _ROSTER_WARNED else logging.WARNING,
                    "The device-limits overrides answer for %s has no platform "
                    "list and no locks are known yet; showing them as unknown",
                    self.user_id,
                )
                _ROSTER_WARNED.add(key)
                return
            _LOGGER.warning(
                "The device-limits overrides answer for %s has no platform list; "
                "keeping the last known locks",
                self.user_id,
            )
            return
        set_locks_read(self)
        self.blocked_platforms = mobile_blocked_platforms(state)
        self.extra_time = mobile_extra_time(state)
        for entry in state.get("lockablePlatforms") or []:
            if not isinstance(entry, dict):
                continue
            locked = mobile_lock_of(entry) is not None
            for raw in entry.get("devices") or []:
                device_id = str((raw or {}).get("deviceId") or "").replace("g:", "")
                for device in self.devices or []:
                    if getattr(device, "device_id", None) == device_id:
                        device.update_blocked_status(locked)

    setattr(_patched_get_overrides, _V4_OVERRIDES_PATCH_MARKER, True)
    Account._get_overrides = _patched_get_overrides
    return True


def _patch_account_roster_tolerance() -> bool:
    """Keep loading a family member when Microsoft cannot resolve part of it.

    ``Account.update`` (called by ``FamilySafety.create`` for every member and
    again on every ``FamilySafety.update``) issues five per-member requests.
    In 1.1.2 the first ``HttpException`` aborts the whole roster, so one
    ``Family.UnableToFindTargetResource`` 404 blocks every child (issue #42).
    The replacement runs each request on its own, swallows only that specific
    404, leaves the member with empty data for the failing endpoint and lists
    the failures in ``account.roster_errors`` ({endpoint: message}).  Any other
    error still propagates unchanged.
    """
    current = Account.update
    if getattr(current, _ROSTER_TOLERANCE_PATCH_MARKER, False):
        return False

    async def _guarded(account: Account, endpoint: str, coro) -> None:
        try:
            await coro
        except HttpException as err:
            text = str(err)
            if not is_stale_roster_error(text):
                raise
            account.roster_errors[endpoint] = text[:200]
            key = (str(account.user_id), endpoint)
            _LOGGER.log(
                logging.DEBUG if key in _ROSTER_WARNED else logging.WARNING,
                "Microsoft cannot resolve the %s resource of family member %s "
                "(%s); keeping the member with empty data for that endpoint. "
                "This usually means a reset or decommissioned device still "
                "listed in the family roster, or a device enrolled in a "
                "school/work Entra ID tenant. Check "
                "https://account.microsoft.com/family",
                endpoint,
                account.user_id,
                text[:120],
            )
            _ROSTER_WARNED.add(key)

    async def _patched_update(self: Account) -> None:
        self.roster_errors = {}
        await _guarded(self, "screentime_usage", self.get_screentime_usage())
        # get_screentime_usage() assigns both reports only after its second
        # request succeeded; without them Device.from_dict() and
        # _get_applications() fail on None, so give them harmless shapes.
        if self.screentime_usage is None:
            self.screentime_usage = _empty_screentime_report()
        if self.application_usage is None:
            self.application_usage = {"appActivity": []}
        await asyncio.gather(
            _guarded(self, "devices", self._get_devices()),
            _guarded(self, "overrides", self._get_overrides()),
            _guarded(self, "applications", self._get_applications()),
            _guarded(self, "spending", self._get_account_balance()),
        )
        if self.devices is None:
            self.devices = []
        if self.blocked_platforms is None:
            # The overrides read failed (a stale roster answer) before any
            # document was read: a stand-in, the locks stay unknown.
            self.blocked_platforms = []
            setattr(self, _OVERRIDES_UNREAD_ATTR, True)

    setattr(_patched_update, _ROSTER_TOLERANCE_PATCH_MARKER, True)
    Account.update = _patched_update
    return True


def _patch_roster_parallel_members() -> bool:
    """Load the family members together in ``FamilySafety.create``.

    1.1.2's ``Account.from_dict`` awaits each member's ``update()`` in turn,
    so a start costs one full per-member load per child (#100), while
    ``FamilySafety.update`` already gathers them. Same accounts, same order,
    the first error still propagates.
    """
    if getattr(Account.from_dict, _PARALLEL_ROSTER_PATCH_MARKER, False):
        return False

    async def _patched_from_dict(
        cls, api: Any, raw_response: dict, experimental: bool
    ) -> list[Account]:
        accounts: list[Account] = []
        for member in raw_response.get("members") or []:
            if not member.get("isDigitalSafetyEnabled"):
                continue
            account = cls(api)
            account.user_id = member.get("id")
            account.role = member.get("role")
            account.profile_picture = member.get("profilePicUrl")
            account.first_name = member.get("user").get("firstName")
            account.surname = member.get("user").get("lastName")
            account.experimental = experimental
            accounts.append(account)
        await asyncio.gather(*(account.update() for account in accounts))
        return accounts

    setattr(_patched_from_dict, _PARALLEL_ROSTER_PATCH_MARKER, True)
    Account.from_dict = classmethod(_patched_from_dict)
    return True


def _patch_create_parallel_pending() -> bool:
    """Read the pending requests while the members load in ``create``.

    1.1.2 reads them only after every member (about 2 s at each start);
    ``FamilySafety.update`` already gathers them with the members.
    """
    if getattr(FamilySafety.create, _PARALLEL_PENDING_PATCH_MARKER, False):
        return False

    async def _patched_create(
        cls, token, use_refresh_token: bool = False, experimental: bool = False
    ) -> FamilySafety:
        self = cls(await FamilySafetyAPI.create(token, use_refresh_token))
        self.experimental = experimental

        async def _members() -> None:
            accounts = await self.api.send_request("get_accounts")
            self.accounts = await Account.from_dict(
                self.api, accounts.get("json"), experimental
            )

        jobs = [_members()]
        if experimental:
            jobs.append(self._get_pending_requests())
        await asyncio.gather(*jobs)
        return self

    setattr(_patched_create, _PARALLEL_PENDING_PATCH_MARKER, True)
    FamilySafety.create = classmethod(_patched_create)
    return True


def _pending_shape(payload: Any) -> str:
    """Describe a pending-requests answer without any value that names someone.

    Key names and sizes, then each request's type, platform and key names.
    """
    if not isinstance(payload, dict):
        return f"not an object ({type(payload).__name__})"
    top = {
        key: len(value) if isinstance(value, (list, dict)) else type(value).__name__
        for key, value in payload.items()
    }
    requests = [
        {"type": item.get("type"), "platform": item.get("platform"), "keys": sorted(item)}
        for item in payload.get("pendingRequests") or []
        if isinstance(item, dict)
    ]
    return f"keys {top}, requests {requests}"


async def _probe_pending_requests(api: FamilySafetyAPI) -> None:
    """Ask again with a Plat-Info header, to see whether the list depends on it.

    Diagnostic only: the answers are logged, never used, and a refusal is not an error.
    """
    for platform in _PENDING_PROBE_PLATFORMS:
        try:
            answer = await api.send_request("get_pending_requests", platform=platform)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "%s with Plat-Info %s: refused (%s %s)",
                PENDING_LOG_TAG, platform, type(err).__name__, err.args[1:2],
            )
            continue
        _LOGGER.debug(
            "%s with Plat-Info %s: %s",
            PENDING_LOG_TAG, platform, _pending_shape(answer.get("json")),
        )


def _patch_pending_requests_log() -> bool:
    """Log what Microsoft answers for the pending requests, at debug level.

    1.1.2 keeps only ``DeviceScreenTime`` and drops every other type without a
    trace, so a request that never reaches the sensor could not be told from
    one Microsoft does not return.
    """
    if getattr(FamilySafety._get_pending_requests, _PENDING_LOG_PATCH_MARKER, False):
        return False

    async def _patched_get_pending_requests(self: FamilySafety) -> list:
        response = await self.api.send_request("get_pending_requests")
        payload = response.get("json")
        raw = (payload.get("pendingRequests") or []) if isinstance(payload, dict) else []
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug(
                "%s Microsoft answered: %s", PENDING_LOG_TAG, _pending_shape(payload)
            )
            if not raw:
                await _probe_pending_requests(self.api)
        self.pending_requests = [
            item
            for item in raw
            if isinstance(item, dict) and item.get("type") == "DeviceScreenTime"
        ]
        return self.pending_requests

    setattr(_patched_get_pending_requests, _PENDING_LOG_PATCH_MARKER, True)
    FamilySafety._get_pending_requests = _patched_get_pending_requests
    return True


def _patch_parallel_usage_reports() -> bool:
    """Read the device and app usage reports of a member together.

    1.1.2 sends them one after the other (about 0.7 s per child and poll).
    Same requests; nothing is stored unless both succeed, as before.
    """
    if getattr(Account.get_screentime_usage, _PARALLEL_USAGE_PATCH_MARKER, False):
        return False

    async def _patched_get_screentime_usage(
        self: Account,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        device_count: int = 4,
        platform: str = "ALL",
    ) -> dict:
        default = start_time is None or end_time is None
        if start_time is None:
            start_time = localise_datetime(
                datetime.combine(date.today(), dt_time(0, 0, 0), tzinfo=API_TIMEZONE)
            )
        if end_time is None:
            end_time = localise_datetime(
                datetime.combine(date.today(), dt_time(23, 59, 59), tzinfo=API_TIMEZONE)
            )
        begin = quote_plus(start_time.strftime("%Y-%m-%dT%H:%M:%S%z"))
        end = quote_plus(end_time.strftime("%Y-%m-%dT%H:%M:%S%z"))
        headers = {"Plat-Info": platform}
        device_usage, application_usage = await asyncio.gather(
            self._api.send_request(
                endpoint="get_user_device_screentime_usage",
                headers=headers,
                USER_ID=self.user_id,
                BEGIN_TIME=begin,
                END_TIME=end,
                DEVICE_COUNT=device_count,
            ),
            self._api.send_request(
                endpoint="get_user_app_screentime_usage",
                headers=headers,
                USER_ID=self.user_id,
                BEGIN_TIME=begin,
                END_TIME=end,
            ),
        )
        if not default:
            return {
                "devices": device_usage.get("json"),
                "applications": application_usage.get("json"),
            }
        self.screentime_usage = device_usage.get("json")
        aggregates = self.screentime_usage["deviceUsageAggregates"]
        self.today_screentime_usage = aggregates["totalScreenTime"]
        self.average_screentime_usage = aggregates["dailyAverage"]
        self.application_usage = application_usage.get("json")
        return self.screentime_usage

    setattr(_patched_get_screentime_usage, _PARALLEL_USAGE_PATCH_MARKER, True)
    Account.get_screentime_usage = _patched_get_screentime_usage
    return True


def apply_patches(hass: HomeAssistant) -> None:
    """Apply the pyfamilysafety compatibility patches (idempotent)."""
    set_shared_session(async_get_clientsession(hass))
    applied: list[str] = []

    if not getattr(Authenticator._request_handler, _REQUEST_PATCH_MARKER, False):
        setattr(_patched_request_handler, _REQUEST_PATCH_MARKER, True)
        Authenticator._request_handler = _patched_request_handler
        applied.append("shared session + tolerant JSON decode")

    if not getattr(Authenticator.perform_refresh, _REFRESH_PATCH_MARKER, False):
        setattr(_patched_perform_refresh, _REFRESH_PATCH_MARKER, True)
        Authenticator.perform_refresh = _patched_perform_refresh
        applied.append("validated mobile token refresh")

    if not getattr(FamilySafetyAPI.send_request, _API_PATCH_MARKER, False):
        setattr(_patched_send_request, _API_PATCH_MARKER, True)
        FamilySafetyAPI.send_request = _patched_send_request
        applied.append("single Unauthorized refresh retry")

    if _patch_combined_client_mobile_header():
        applied.append("legacy mobile Authorization header normalization")


    if _patch_web_probe_backoff():
        applied.append("web transport backoff")

    if _patch_combined_client_data_sources():
        applied.append("mobile-first + HAR screen-time data sources")

    if _patch_connection_state_diagnostics():
        applied.append("connection source diagnostics")

    if _patch_app_platform():
        applied.append("Plat-Info for win32 desktop apps")

    if _patch_app_display_name():
        applied.append("app name kept on block/unblock")

    if _patch_account_roster_tolerance():
        applied.append("per-member roster error tolerance")

    if _patch_v4_overrides_read():
        applied.append("v4 device-limits overrides read")

    if _patch_roster_parallel_members():
        applied.append("family members loaded together at start")

    if _patch_create_parallel_pending():
        applied.append("pending requests read during the start")

    if _patch_pending_requests_log():
        applied.append("pending requests logged before the type filter")

    if _patch_parallel_usage_reports():
        applied.append("device and app usage reports read together")

    if applied:
        _LOGGER.debug(
            "Applied pyfamilysafety compatibility patches (%s)",
            "; ".join(applied),
        )


def authenticator_access_token_expired(authenticator: Authenticator) -> bool:
    """Return token-expiry state across pyfamilysafety API versions."""
    try:
        value = getattr(authenticator, "access_token_expired")
    except AttributeError:
        value = None
    if value is not None:
        return bool(value() if callable(value) else value)

    if not getattr(authenticator, "access_token", None):
        return True
    expires = getattr(authenticator, "expires", None)
    if expires is None:
        return True
    now = (
        datetime.now(tz=expires.tzinfo)
        if getattr(expires, "tzinfo", None)
        else datetime.now()
    )
    return expires <= now + timedelta(seconds=60)


async def create_authenticator(
    hass: HomeAssistant,
    token: str,
    *,
    use_refresh_token: bool,
) -> Authenticator:
    """Create an Authenticator across pyfamilysafety API versions."""
    apply_patches(hass)
    create = Authenticator.create
    parameters = inspect.signature(create).parameters
    kwargs: dict[str, Any] = {
        "token": token,
        "use_refresh_token": use_refresh_token,
    }
    if "client_session" in parameters:
        kwargs["client_session"] = async_get_clientsession(hass)
        _LOGGER.debug(
            "Creating pyfamilysafety Authenticator with Home Assistant client session"
        )
    else:
        _LOGGER.debug(
            "Creating pyfamilysafety Authenticator using legacy create() signature"
        )
    return await create(**kwargs)
