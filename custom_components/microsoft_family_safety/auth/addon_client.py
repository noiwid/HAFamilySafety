"""Client to read cookies from Family Safety Auth add-on or standalone container."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import aiohttp
from cryptography.fernet import Fernet

from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# Addon slug suffix (the hash prefix is derived from the repository URL)
_ADDON_SLUG_SUFFIX = "familysafety-playwright"
_ADDON_PORT = 8098

# Fallback URL — only used if Supervisor API is not available
_FALLBACK_AUTH_URL = "http://localhost:8098"


class AddonCookieClient:
    """Client to read cookies from add-on via API or shared storage."""

    SHARE_DIR = Path("/share/familysafety")
    COOKIE_FILE = "cookies.enc"
    KEY_FILE = ".key"
    API_KEY_FILE = ".api_key"

    def __init__(
        self,
        hass: HomeAssistant,
        auth_url: str | None = None,
        api_key: str | None = None,
    ):
        """Initialize addon cookie client."""
        self.hass = hass
        self.auth_url = auth_url
        self.storage_path = self.SHARE_DIR / self.COOKIE_FILE
        self.key_file = self.SHARE_DIR / self.KEY_FILE
        self.api_key_file = self.SHARE_DIR / self.API_KEY_FILE
        self._detected_url: str | None = None
        self._supervisor_url_resolved = False
        # API key protecting the cookie/screen-time endpoints. Either provided
        # explicitly (standalone, HA on another host) or read from the shared
        # .api_key file written by the add-on.
        self._api_key = api_key
        self._api_key_resolved = bool(api_key)
        # Error code from the last fetch_screentime call (e.g. "LOGIN_REDIRECT"),
        # used by the coordinator to surface a re-authentication notification
        self.last_error_code: str | None = None

    async def _get_api_key(self) -> str | None:
        """Return the API key, reading it from the shared file if needed."""
        if self._api_key_resolved:
            return self._api_key
        try:
            if await self.hass.async_add_executor_job(self.api_key_file.exists):
                raw = await self.hass.async_add_executor_job(
                    self.api_key_file.read_text
                )
                self._api_key = raw.strip() or None
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Could not read API key file: %s", err)
        self._api_key_resolved = True
        return self._api_key

    async def _auth_headers(self) -> dict[str, str]:
        """Build the auth header for the protected add-on endpoints."""
        key = await self._get_api_key()
        return {"X-API-Key": key} if key else {}

    async def _resolve_addon_url(self) -> str | None:
        """Resolve addon URL via Supervisor API (HAOS / Supervised only)."""
        if "hassio" not in self.hass.config.components:
            return None
        try:
            addons = await self._list_addons()
        except Exception as err:
            _LOGGER.debug("Could not resolve addon URL via Supervisor: %s", err)
            return None
        # Find our addon by slug suffix
        for slug, state in addons:
            if slug.endswith(_ADDON_SLUG_SUFFIX) and state == "started":
                # Docker hostname uses hyphens, slug uses underscores
                hostname = slug.replace("_", "-")
                url = f"http://{hostname}:{_ADDON_PORT}"
                _LOGGER.debug("Resolved addon URL via Supervisor: %s", url)
                return url
        return None

    async def _list_addons(self) -> list[tuple[str, str]]:
        """Return (slug, state) of the installed add-ons.

        Uses Home Assistant's own Supervisor client: calling the Supervisor
        API directly with SUPERVISOR_TOKEN is deprecated and stops working
        in Home Assistant 2027.6.
        """
        try:
            from homeassistant.components.hassio import get_supervisor_client
        except ImportError:
            # Older Home Assistant without a shared Supervisor client
            import os

            token = os.environ.get("SUPERVISOR_TOKEN", "")
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    "http://supervisor/addons",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    resp.raise_for_status()
                    data = await resp.json()
            return [
                (addon.get("slug", ""), addon.get("state"))
                for addon in data.get("data", {}).get("addons", [])
            ]
        addons = await get_supervisor_client(self.hass).addons.list()
        return [(addon.slug, addon.state) for addon in addons]

    async def _fetch_cookies_from_url(self, url: str) -> list[dict[str, Any]] | None:
        """Fetch cookies from auth server API."""
        api_url = f"{url.rstrip('/')}/api/cookies"
        headers = await self._auth_headers()
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    api_url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)
                ) as response:
                    if response.status == 200:
                        data = await response.json()
                        cookies = data.get("cookies", [])
                        _LOGGER.info("Loaded %d cookies from API (%s)", len(cookies), url)
                        return cookies
                    if response.status == 404:
                        _LOGGER.debug("No cookies found at %s", api_url)
                        return None
                    await response.text()  # drain body to close connection properly
                    _LOGGER.debug("API returned status %s from %s", response.status, api_url)
                    return None
        except aiohttp.ClientError as err:
            _LOGGER.debug("Failed to connect to %s: %s", api_url, err)
            return None
        except Exception as err:
            _LOGGER.debug("Error fetching cookies from %s: %s", api_url, err)
            return None

    async def _check_url_available(self, url: str) -> bool:
        """Check if auth server API is available at URL."""
        health_url = f"{url.rstrip('/')}/api/health"
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    health_url, timeout=aiohttp.ClientTimeout(total=5)
                ) as response:
                    return response.status == 200
        except Exception:
            return False

    async def _get_encryption_key(self) -> bytes:
        """Get encryption key (must match add-on key)."""
        if not await self.hass.async_add_executor_job(self.key_file.exists):
            raise FileNotFoundError(
                "Encryption key not found. Make sure the Family Safety Auth "
                "add-on is installed and has been used at least once."
            )
        return await self.hass.async_add_executor_job(self.key_file.read_bytes)

    async def _load_cookies_from_file(self) -> list[dict[str, Any]] | None:
        """Load cookies from encrypted file (fallback mode)."""
        if not await self.hass.async_add_executor_job(self.storage_path.exists):
            _LOGGER.debug("No cookies found in shared storage")
            return None

        try:
            encrypted = await self.hass.async_add_executor_job(
                self.storage_path.read_bytes
            )
            key = await self._get_encryption_key()
            fernet = Fernet(key)
            decrypted = fernet.decrypt(encrypted)

            data = json.loads(decrypted.decode())
            cookies = data.get("cookies", [])

            _LOGGER.info("Loaded %d cookies from file", len(cookies))
            return cookies

        except Exception as err:
            _LOGGER.error("Failed to load cookies from file: %s", err)
            return None

    async def _file_available(self) -> bool:
        """Check if cookie file is available."""
        storage_exists = await self.hass.async_add_executor_job(
            self.storage_path.exists
        )
        key_exists = await self.hass.async_add_executor_job(self.key_file.exists)
        return storage_exists and key_exists

    async def detect_auth_source(self) -> tuple[str, str | None]:
        """Detect available authentication source.

        Returns:
            Tuple of (source_type, url_or_none):
            - ("api", "http://...") if API is available
            - ("file", None) if file is available
            - ("none", None) if nothing is available
        """
        # 1. If custom URL is configured, check it first
        if self.auth_url:
            if await self._check_url_available(self.auth_url):
                self._detected_url = self.auth_url
                return ("api", self.auth_url)

        # 2. Resolve addon URL via Supervisor API (Docker hostname)
        supervisor_url = await self._resolve_addon_url()
        if supervisor_url and await self._check_url_available(supervisor_url):
            self._detected_url = supervisor_url
            _LOGGER.info("Addon detected via Supervisor at %s", supervisor_url)
            return ("api", supervisor_url)

        # 3. Try fallback localhost URL (standalone / Docker Compose)
        if await self._check_url_available(_FALLBACK_AUTH_URL):
            self._detected_url = _FALLBACK_AUTH_URL
            return ("api", _FALLBACK_AUTH_URL)

        # 4. Fallback to file
        if await self._file_available():
            return ("file", None)

        # 5. Nothing available
        return ("none", None)

    async def load_cookies(self) -> list[dict[str, Any]] | None:
        """Load cookies using best available method."""
        tried: set[str] = set()

        # 1. If custom URL is configured, use it
        if self.auth_url:
            tried.add(self.auth_url)
            cookies = await self._fetch_cookies_from_url(self.auth_url)
            if cookies is not None:
                return cookies
            _LOGGER.warning(
                "Failed to load cookies from configured URL: %s", self.auth_url
            )

        # 2. Try the Supervisor-resolved addon URL (HAOS installations)
        resolved_url = await self._get_addon_url()
        if resolved_url and resolved_url not in tried:
            tried.add(resolved_url)
            cookies = await self._fetch_cookies_from_url(resolved_url)
            if cookies is not None:
                return cookies

        # 3. Try default local API (standalone / Docker Compose)
        if _FALLBACK_AUTH_URL not in tried:
            cookies = await self._fetch_cookies_from_url(_FALLBACK_AUTH_URL)
            if cookies is not None:
                return cookies

        # 4. Fallback to file
        _LOGGER.debug("API not available, trying file fallback")
        return await self._load_cookies_from_file()

    async def cookies_available(self) -> bool:
        """Check if cookies are available from any source."""
        source_type, _ = await self.detect_auth_source()
        if source_type == "none":
            return False

        cookies = await self.load_cookies()
        return cookies is not None and len(cookies) > 0

    async def _get_addon_url(self) -> str:
        """Get the addon base URL, resolving via Supervisor if needed."""
        if not self._supervisor_url_resolved:
            self._supervisor_url_resolved = True
            resolved = await self._resolve_addon_url()
            if resolved:
                self._detected_url = resolved
                _LOGGER.info("Addon URL resolved via Supervisor: %s", resolved)
        return self._detected_url or self.auth_url or _FALLBACK_AUTH_URL

    async def fetch_screentime(self, child_id: str) -> dict | None:
        """Fetch screen time policy via the addon's browser-based endpoint.

        The addon launches a headless browser with saved cookies and calls
        Microsoft's API via fetch() from within the authenticated page context.
        This avoids the 401 errors that occur when replaying cookies with aiohttp.
        """
        url = await self._get_addon_url()
        api_url = f"{url.rstrip('/')}/api/screentime"
        headers = await self._auth_headers()
        self.last_error_code = None
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    api_url,
                    params={"childId": child_id},
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=120),
                ) as response:
                    if response.status == 200:
                        data = await response.json()
                        result = data.get("data")
                        _LOGGER.info(
                            "Screen time fetched via addon browser for child %s",
                            child_id,
                        )
                        return result
                    text = await response.text()
                    # Try to parse detailed error info from addon
                    detail = text
                    error_code = None
                    try:
                        err_data = json.loads(text)
                        if isinstance(err_data, dict):
                            err_detail = err_data.get("detail", {})
                            if isinstance(err_detail, dict):
                                ms_status = err_detail.get("microsoft_status", "?")
                                error_code = err_detail.get("error", "?")
                                message = err_detail.get("message", "")[:300]
                                detail = (
                                    f"code={error_code} microsoft_status={ms_status} "
                                    f"message={message}"
                                )
                    except Exception:
                        pass
                    self.last_error_code = error_code
                    if response.status == 503 and error_code == "BROWSER_BUSY":
                        _LOGGER.info(
                            "Addon browser busy (auth in progress), "
                            "screen time will be fetched on next cycle"
                        )
                    else:
                        _LOGGER.warning(
                            "Addon screentime API returned %s: %s",
                            response.status,
                            detail[:500],
                        )
                    return None
        except aiohttp.ClientError as err:
            _LOGGER.warning("Failed to fetch screentime from addon: %s", err)
            return None
        except Exception as err:
            _LOGGER.error("Unexpected error fetching screentime: %s", err)
            return None

    async def set_screentime_allowance(
        self, child_id: str, day_of_week: int, hours: int, minutes: int
    ) -> bool:
        """Set daily screen time allowance via addon browser POST."""
        url = await self._get_addon_url()
        api_url = f"{url.rstrip('/')}/api/screentime/set-allowance"
        headers = await self._auth_headers()
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    api_url,
                    json={
                        "childId": child_id,
                        "dayOfWeek": day_of_week,
                        "hours": hours,
                        "minutes": minutes,
                    },
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=120),
                ) as response:
                    if response.status == 200:
                        _LOGGER.info(
                            "Screen time allowance set via addon for child %s day %d",
                            child_id, day_of_week,
                        )
                        return True
                    text = await response.text()
                    raise RuntimeError(
                        f"Addon set-allowance returned {response.status}: {text[:300]}"
                    )
        except aiohttp.ClientError as err:
            raise RuntimeError(f"Failed to call addon set-allowance: {err}") from err

    async def set_screentime_intervals(
        self, child_id: str, day_of_week: int, allowed_intervals: list[bool]
    ) -> bool:
        """Set allowed time intervals via addon browser POST."""
        url = await self._get_addon_url()
        api_url = f"{url.rstrip('/')}/api/screentime/set-intervals"
        headers = await self._auth_headers()
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    api_url,
                    json={
                        "childId": child_id,
                        "dayOfWeek": day_of_week,
                        "allowedIntervals": allowed_intervals,
                    },
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=120),
                ) as response:
                    if response.status == 200:
                        _LOGGER.info(
                            "Screen time intervals set via addon for child %s day %d",
                            child_id, day_of_week,
                        )
                        return True
                    text = await response.text()
                    raise RuntimeError(
                        f"Addon set-intervals returned {response.status}: {text[:300]}"
                    )
        except aiohttp.ClientError as err:
            raise RuntimeError(f"Failed to call addon set-intervals: {err}") from err
