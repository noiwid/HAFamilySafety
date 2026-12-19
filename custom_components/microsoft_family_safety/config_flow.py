"""Config flow for Microsoft Family Safety integration."""
from __future__ import annotations

import asyncio
import logging
from ipaddress import ip_address
from typing import Any
from urllib.parse import unquote

import voluptuous as vol
from yarl import URL

from homeassistant import config_entries
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_RECONFIGURE
import homeassistant.helpers.config_validation as cv
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from ._httpx_web_adapter import apply_httpx_web_transport_patch
from ._httpx_web_tuning import apply_httpx_web_tuning_patch
from .const import (
    AUTH_PROXY_LIFETIME_SECONDS,
    CONF_ALLOWED_USERS,
    CONF_XBOX_FEATURES,
    CONF_XBOX_LINK,
    DEFAULT_XBOX_FEATURES,
    AVAILABLE_PLATFORMS,
    CONF_ALLOW_INSECURE_HTTP_AUTH,
    CONF_API_KEY,
    CONF_AUTH_USER_ID,
    CONF_AUTH_URL,
    CONF_PLATFORMS,
    CONF_REDIRECT_URL,
    CONF_REFRESH_TOKEN,
    CONF_UPDATE_INTERVAL,
    CONF_WEB_COOKIES,
    CONF_WEB_FAMILY_REFERER,
    CONF_WEB_FAMILY_TOKEN,
    DEFAULT_PLATFORMS,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    ERROR_AUTH_FAILED,
    INTEGRATION_NAME,
    MS_AUTH_PARAMS,
    MS_LOGIN_URL,
)

_LOGGER = logging.getLogger(__name__)


def _build_auth_url() -> str:
    """Build the Microsoft Family Safety mobile OAuth URL."""
    return str(URL(MS_LOGIN_URL).with_query(MS_AUTH_PARAMS))


async def validate_redirect_url(hass: HomeAssistant, redirect_url: str) -> dict[str, Any]:
    """Exchange the intercepted Microsoft OAuth redirect for a refresh token."""
    try:
        from ._pyfamilysafety_compat import create_authenticator

        redirect_url = unquote(redirect_url)
        parsed_redirect = URL(redirect_url)
        _LOGGER.debug(
            "Validating captured Microsoft Family OAuth redirect: host=%s path=%s "
            "has_code=%s has_error=%s query_keys=%s",
            parsed_redirect.host,
            parsed_redirect.path,
            "code" in parsed_redirect.query,
            "error" in parsed_redirect.query,
            sorted(parsed_redirect.query.keys()),
        )
        authenticator = await create_authenticator(
            hass,
            redirect_url,
            use_refresh_token=False,
        )
        if not authenticator.refresh_token:
            _LOGGER.warning(
                "Microsoft Family OAuth redirect validated but no refresh token was returned"
            )
            raise InvalidAuth("Microsoft did not return a refresh token")
        _LOGGER.debug(
            "Microsoft Family OAuth redirect validation succeeded: user_id_present=%s "
            "refresh_token_present=%s",
            bool(authenticator.user_id),
            bool(authenticator.refresh_token),
        )
        return {
            "title": INTEGRATION_NAME,
            "refresh_token": authenticator.refresh_token,
            "user_id": str(authenticator.user_id or ""),
        }
    except InvalidAuth:
        raise
    except Exception as err:
        _LOGGER.error("Authentication validation failed: %s", err)
        raise InvalidAuth(f"Cannot connect: {err}") from err


async def _allowed_users_selector(
    hass: HomeAssistant, current: list[str] | None
) -> tuple[SelectSelector, list[str]]:
    """Selector of the people of this Home Assistant, and the saved choice still valid.

    System accounts (Supervisor, add-ons, cloud) and deactivated users are left
    out. The saved list is filtered on the users that still exist, otherwise
    the selector refuses an id that was deleted and the form cannot be saved.
    """
    users = [
        u for u in await hass.auth.async_get_users()
        if not u.system_generated and u.is_active
    ]
    options = [
        SelectOptionDict(
            value=u.id,
            label=f"{u.name} (administrator)" if u.is_admin else (u.name or u.id),
        )
        for u in sorted(users, key=lambda u: (u.name or "").lower())
    ]
    known = {u.id for u in users}
    selected = [user_id for user_id in (current or []) if user_id in known]
    return (
        SelectSelector(
            SelectSelectorConfig(
                options=options, multiple=True, mode=SelectSelectorMode.LIST
            )
        ),
        selected,
    )


def _wants_xbox(platforms: Any) -> bool:
    """Ticking Xbox among the monitored platforms turns the Xbox features on.

    Those (Xbox play time, Xbox lock) need the Family web session; without
    Xbox the entry runs on the mobile token only (see _mobile_only).
    """
    return any(str(p).lower() == "xbox" for p in (platforms or []))


def _is_local_http_url(url: URL) -> bool:
    """Return True only for HTTP URLs that are clearly local/private."""
    if url.scheme != "http" or not url.host:
        return False
    host = url.host.lower().rstrip(".")
    if host in {"localhost", "homeassistant", "homeassistant.local"} or host.endswith(".local"):
        return True
    try:
        address = ip_address(host)
    except ValueError:
        return False
    return address.is_private or address.is_loopback or address.is_link_local


def _browser_hass_url(hass: HomeAssistant, allow_insecure_http: bool) -> str:
    """Return a browser-reachable HA URL for a temporary sign-in proxy.

    Used by the main sign-in and by the Xbox link. HTTPS is always preferred.
    Plain HTTP is permitted only when the user explicitly opted in and the URL
    is clearly local/private. Raises ``NativeAuthLocalHttpRequired`` when the
    opt-in is on but no URL is local, ``NativeAuthHttpsRequired`` otherwise.
    """
    candidates: list[str] = []
    for kwargs in ({"prefer_external": True}, {"allow_external": False}):
        try:
            candidate = get_url(hass, **kwargs)
        except NoURLAvailableError:
            continue
        if candidate not in candidates:
            candidates.append(candidate)

    for candidate in candidates:
        if URL(candidate).scheme == "https":
            return candidate

    if allow_insecure_http:
        for candidate in reversed(candidates):
            url = URL(candidate)
            if _is_local_http_url(url):
                _LOGGER.warning(
                    "Microsoft Family Safety authentication is using an "
                    "UNENCRYPTED local Home Assistant HTTP proxy at %s. "
                    "Microsoft credentials and session data are not protected "
                    "against interception on the local network.",
                    url.host,
                )
                return candidate
        raise NativeAuthLocalHttpRequired

    raise NativeAuthHttpsRequired


class FamilySafetyConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Microsoft Family Safety."""

    VERSION = 1

    @staticmethod
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> FamilySafetyOptionsFlow:
        """Get the options flow for this handler."""
        return FamilySafetyOptionsFlow(config_entry)

    def __init__(self) -> None:
        self._detected_source: str | None = None
        self._detected_url: str | None = None
        self._pending_data: dict[str, Any] | None = None
        self._pending_options: dict[str, Any] | None = None
        self._pending_title: str = INTEGRATION_NAME
        self._native_proxy: Any | None = None
        self._mobile_proxy: Any | None = None
        self._mobile_sso_cookies: list[dict[str, Any]] = []
        #: Web session captured before the mobile OAuth phase (web-first flow),
        #: kept aside while a browser fallback obtains the mobile token.
        self._web_first_capture: tuple[
            list[dict[str, Any]], str | None, str | None
        ] | None = None
        self._pending_auth_url: str | None = None
        self._pending_api_key: str | None = None
        #: Existing entry of the same Microsoft account found by a user flow;
        #: the sign-in then updates it instead of aborting (#50).
        self._update_entry: config_entries.ConfigEntry | None = None
        self._native_mobile_abort_reason: str | None = None
        self._allow_insecure_http_auth: bool = False
        self._family_wait_task: Any | None = None
        #: Tracks the web-first completion (mobile-token exchange) so a repeat
        #: entry into async_step_finish_proxy attaches to the running completion
        #: instead of aborting the flow. See async_step_finish_proxy.
        self._finish_task: Any | None = None
        self._finish_result: FlowResult | None = None
        #: The entry signed in again has a usable Xbox Family Settings link,
        #: so nothing of it needs the Family web session (see _mobile_only).
        self._xbox_linked = False

    def _is_existing_entry_auth_flow(self) -> bool:
        """Return whether this flow updates an existing config entry."""
        return self.source in (SOURCE_REAUTH, SOURCE_RECONFIGURE)

    def _get_existing_entry(self):
        """Return the config entry targeted by reauth or reconfigure."""
        if self.source == SOURCE_REAUTH:
            return self._get_reauth_entry()
        if self.source == SOURCE_RECONFIGURE:
            return self._get_reconfigure_entry()
        raise HomeAssistantError(
            f"No existing config entry is associated with {self.source!r} flow"
        )

    def _browser_hass_url(self) -> str:
        """Return a browser-reachable HA URL for the temporary auth proxy."""
        return _browser_hass_url(self.hass, self._allow_insecure_http_auth)

    async def _detect_legacy_auth(self) -> None:
        """Detect an optional legacy Playwright auth source without blocking setup."""
        try:
            from .auth.addon_client import AddonCookieClient

            source_type, detected_url = await AddonCookieClient(self.hass).detect_auth_source()
        except Exception as err:
            _LOGGER.debug("Legacy Family Safety auth source detection failed: %s", err)
            source_type, detected_url = "none", None
        self._detected_source = source_type
        self._detected_url = detected_url

    def _user_schema(self, user_input: dict[str, Any] | None = None) -> vol.Schema:
        """Build the initial setup schema."""
        values = user_input or {}
        return vol.Schema(
            {
                vol.Optional(
                    CONF_UPDATE_INTERVAL,
                    default=values.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL),
                ): vol.All(vol.Coerce(int), vol.Range(min=30, max=3600)),
                vol.Optional(
                    CONF_PLATFORMS,
                    default=values.get(CONF_PLATFORMS, DEFAULT_PLATFORMS),
                ): cv.multi_select({p: p for p in AVAILABLE_PLATFORMS}),
                vol.Optional(
                    CONF_ALLOW_INSECURE_HTTP_AUTH,
                    default=values.get(CONF_ALLOW_INSECURE_HTTP_AUTH, False),
                ): cv.boolean,
            }
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Collect basic options, then start browser-assisted Microsoft OAuth."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._allow_insecure_http_auth = bool(
                user_input.get(CONF_ALLOW_INSECURE_HTTP_AUTH, False)
            )
            self._pending_options = {
                CONF_UPDATE_INTERVAL: user_input.get(
                    CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL
                ),
                CONF_PLATFORMS: user_input.get(CONF_PLATFORMS, DEFAULT_PLATFORMS),
                CONF_XBOX_FEATURES: _wants_xbox(
                    user_input.get(CONF_PLATFORMS, DEFAULT_PLATFORMS)
                ),
                CONF_ALLOW_INSECURE_HTTP_AUTH: self._allow_insecure_http_auth,
            }
            # New entries are never created in legacy add-on mode any more:
            # existing add-on entries keep working and move to the native
            # sign-in at their next reauthentication (#49).
            self._pending_auth_url = None
            self._pending_api_key = None
            await self._detect_legacy_auth()
            try:
                return await self.async_step_start_mobile_auth()
            except NativeAuthLocalHttpRequired:
                errors["base"] = "native_http_not_local"
                return self.async_show_form(
                    step_id="user",
                    data_schema=self._user_schema(user_input),
                    description_placeholders={
                        "auth_url": "automatically handled by Home Assistant",
                        "addon_status": "native Home Assistant browser authentication",
                    },
                    errors=errors,
                )
            except NativeAuthHttpsRequired:
                # An entry with Xbox needs the account.microsoft.com web
                # session, which the manual step cannot capture. Without Xbox
                # the mobile token is all it needs, so the manual redirect
                # step is enough on an HTTP-only instance.
                if self._mobile_only():
                    return await self.async_step_auth()
                errors["base"] = "native_https_required"
                return self.async_show_form(
                    step_id="user",
                    data_schema=self._user_schema(user_input),
                    description_placeholders={
                        "auth_url": "automatically handled by Home Assistant",
                        "addon_status": "native Home Assistant browser authentication",
                    },
                    errors=errors,
                )

        return self.async_show_form(
            step_id="user",
            data_schema=self._user_schema(user_input),
            # Compatibility placeholders for clients that still have the pre-v5
            # translation cached. The current v5+ text does not reference them.
            description_placeholders={
                "auth_url": "automatically handled by Home Assistant",
                "addon_status": "native Home Assistant browser authentication",
            },
            errors=errors,
        )

    async def async_step_start_mobile_auth(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Start the browser-assisted Microsoft sign-in.

        Native entries sign in on account.microsoft.com **first**. That web
        sign-in is the one that offers "Stay signed in?", which turns the
        Microsoft SSO cookies into persistent ones; the mobile OAuth page never
        offers it, and a session captured through it expired after a few hours
        (observed: about 7 h). The mobile refresh token is then obtained
        server-side from the same cookies (_try_server_side_mobile_oauth), so
        the user signs in exactly once. Legacy add-on entries keep the mobile
        OAuth-only journey: their web session lives in the add-on.
        """
        hass_url = URL(self._browser_hass_url())
        try:
            from .auth.native_proxy import (
                AUTH_CALLBACK_PATH,
                MicrosoftFamilyAuthProxy,
                register_native_proxy,
            )
        except Exception as err:
            _LOGGER.exception("Native Family Safety auth module could not be loaded")
            return self.async_abort(
                reason="native_auth_unavailable",
                description_placeholders={"error": str(err)},
            )

        callback_url = str(
            hass_url.with_path(AUTH_CALLBACK_PATH).with_query({"flow_id": self.flow_id})
        )
        if self._uses_legacy_addon() or self._mobile_only():
            self._mobile_proxy = MicrosoftFamilyAuthProxy(
                self.hass,
                callback_url=callback_url,
                start_url=_build_auth_url(),
                completion_mode="oauth",
            )
            register_native_proxy(self.hass, self._mobile_proxy)
            proxy_url = str(hass_url.with_path(self._mobile_proxy.access_path))
            _LOGGER.debug(
                "Starting native Microsoft Family mobile OAuth proxy "
                "(legacy add-on entry or Xbox features off)"
            )
            return self.async_external_step(step_id="check_mobile_proxy", url=proxy_url)

        resume_cookies = self._interrupt_resume_cookies()
        self._native_proxy = MicrosoftFamilyAuthProxy(
            self.hass,
            callback_url=callback_url,
            start_url="https://account.microsoft.com/",
            completion_mode="web",
            initial_cookies=resume_cookies,
        )
        register_native_proxy(self.hass, self._native_proxy)
        proxy_url = str(hass_url.with_path(self._native_proxy.access_path))
        _LOGGER.debug(
            "Starting native Microsoft Family web sign-in proxy (web-first, "
            "resuming stored session=%s)",
            bool(resume_cookies),
        )
        return self.async_external_step(step_id="check_mobile_proxy", url=proxy_url)

    def _interrupt_resume_cookies(self) -> list[dict[str, Any]] | None:
        """Return the stored session when Microsoft waits for a security check.

        When the integration's own session hits "Help us protect your account"
        (``account_interrupt == "proof_confirm"``), a fresh sign-in never shows
        that page: neither the user's browser nor an empty proxy jar carry the
        session Microsoft is challenging (#52). Starting the reauthentication
        from the stored cookies lets the user reach that page and confirm it
        themselves. Any other case keeps the clean, cookie-less sign-in.
        """
        if not self._is_existing_entry_auth_flow():
            return None
        entry = self._get_existing_entry()
        coordinator = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
        web_api = getattr(coordinator, "web_api", None)
        if getattr(web_api, "account_interrupt", None) != "proof_confirm":
            return None
        try:
            cookies = web_api.export_web_cookies()
        except Exception as err:  # noqa: BLE001 - fall back to a clean sign-in
            _LOGGER.debug("Could not export stored cookies for reauth: %r", err)
            return None
        if not cookies:
            return None
        _LOGGER.info(
            "Microsoft asks this account to confirm its security info; starting "
            "the sign-in from the stored session so the page can be confirmed"
        )
        return cookies

    def _mobile_only(self) -> bool:
        """Return whether this flow signs in for the mobile API only.

        True when "Xbox features" is off: everything except the Xbox usage
        report and the Xbox lock runs on the mobile refresh token, so the
        account.microsoft.com web sign-in, its Family bootstrap and its
        cookies are skipped entirely. Also true when an existing entry is
        signed in again and its Xbox Family Settings link is usable: Xbox
        then runs on that link (#69), so the web session is not needed
        either, and its stored cookies are dropped.
        """
        if self._is_existing_entry_auth_flow():
            options = self._get_existing_entry().options
            if self._xbox_linked:
                return True
        else:
            options = self._pending_options or {}
        return not options.get(CONF_XBOX_FEATURES, DEFAULT_XBOX_FEATURES)

    async def _async_check_xbox_link(self, entry: config_entries.ConfigEntry) -> None:
        """Note whether ``entry`` has a usable Xbox Family Settings link.

        A loaded entry knows whether Microsoft refused its token. An entry
        that is not loaded (its mobile token was refused at startup) has no
        coordinator, so its stored link is read: a stored token counts as
        usable until it has been tried. A refused link keeps the web sign-in,
        which can link Xbox again silently.
        """
        from .xbox_family_api import XboxFamilyAPI

        coordinator = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
        xbox_family = getattr(coordinator, "xbox_family", None)
        if xbox_family is None:
            xbox_family = XboxFamilyAPI(self.hass, entry.entry_id)
            await xbox_family.async_load()
        self._xbox_linked = bool(
            entry.options.get(CONF_XBOX_FEATURES, DEFAULT_XBOX_FEATURES)
            and xbox_family.usable
        )

    def _uses_legacy_addon(self) -> bool:
        """Return whether this flow serves a Playwright add-on entry.

        Only a new entry whose user explicitly typed an add-on URL stays on the
        legacy journey.  Reauth and reconfigure always run the native web-first
        sign-in: an add-on entry used to keep the mobile-only reauth, which never
        offers "Stay signed in?" and never renews the add-on's own web session,
        so the entry asked for reauthentication again within minutes (#49).
        Merely detecting an installed add-on no longer forces legacy mode either.
        """
        if self._is_existing_entry_auth_flow():
            return False
        return bool(self._pending_auth_url)

    async def async_step_check_mobile_proxy(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Complete mobile OAuth and continue directly into web SSO.

        For native authentication the mobile OAuth and account.microsoft.com
        web-session phases are one browser journey.  Returning the web external
        step directly lets the native callback redirect the already-open tab to
        the second phase.  This avoids requiring a second popup / second press of
        Home Assistant's generic ``Open website`` button.

        Legacy add-on entries keep the older EXTERNAL_STEP_DONE path because
        they do not require the native account.microsoft.com web session.
        """
        # v37 deliberately keeps *both* Microsoft phases on the same HA external
        # step id.  Home Assistant's frontend GET for an external-step progress
        # event calls async_configure(), not a passive getter.  If the mobile->web
        # transition used a second step id, that GET could prematurely execute the
        # web completion step before Microsoft had finished SSO and abort the flow.
        # The already-open browser tab is redirected directly by the callback, so
        # the frontend does not need a second external-step transition at all.
        web_proxy = self._native_proxy
        if web_proxy is not None:
            _LOGGER.debug(
                "Native auth flow %s handling web phase on shared external step: "
                "complete=%s family_wait_started=%s pending_data=%s cookies=%d",
                self.flow_id,
                web_proxy.complete,
                bool(getattr(web_proxy, "family_wait_started", False)),
                self._pending_data is not None,
                len(web_proxy.export_cookies()),
            )
            # Once the visible Microsoft account sign-in has completed, move the
            # Home Assistant dialog from the generic EXTERNAL step to HA's native
            # SHOW_PROGRESS step.  The browser tab stays open and continues the
            # Family silent-SSO bootstrap in parallel.
            if getattr(web_proxy, "family_wait_started", False):
                _LOGGER.debug(
                    "Native auth flow %s Family SSO wait started; returning "
                    "external_done -> wait_family_proxy",
                    self.flow_id,
                )
                return self.async_external_step_done(next_step_id="wait_family_proxy")
            return self.async_external_step(
                step_id="check_mobile_proxy",
                url=str(
                    URL(self._browser_hass_url()).with_path(web_proxy.access_path)
                ),
            )

        proxy = self._mobile_proxy
        _LOGGER.debug(
            "Native auth flow %s handling mobile phase: proxy_present=%s "
            "complete=%s redirect_present=%s",
            self.flow_id,
            proxy is not None,
            bool(proxy and proxy.complete),
            bool(proxy and proxy.oauth_redirect_url),
        )
        if proxy is None or not proxy.complete or not proxy.oauth_redirect_url:
            if proxy is not None:
                return self.async_external_step(
                    step_id="check_mobile_proxy",
                    url=str(
                        URL(self._browser_hass_url()).with_path(proxy.access_path)
                    ),
                )
            return self.async_external_step_done(next_step_id="finish_mobile_proxy")

        # Preserve the legacy add-on flow unchanged.  The native flow below is
        # deliberately restricted to entries that need a Family web session.
        if self._uses_legacy_addon() or self._mobile_only():
            return self.async_external_step_done(next_step_id="finish_mobile_proxy")

        redirect_url = proxy.oauth_redirect_url
        self._mobile_sso_cookies = proxy.export_cookies()
        _LOGGER.debug(
            "Native auth flow %s captured mobile OAuth completion: "
            "sso_cookie_count=%d",
            self.flow_id,
            len(self._mobile_sso_cookies),
        )
        try:
            from .auth.native_proxy import unregister_native_proxy

            await unregister_native_proxy(self.hass, proxy)
        except Exception as err:
            _LOGGER.debug("Could not close mobile OAuth proxy cleanly: %s", err)
        self._mobile_proxy = None

        try:
            info = await validate_redirect_url(self.hass, redirect_url)
        except InvalidAuth as err:
            _LOGGER.warning(
                "Native auth flow %s mobile OAuth validation failed (%s)",
                self.flow_id,
                type(err).__name__,
            )
            self._native_mobile_abort_reason = "native_oauth_failed"
            return self.async_external_step_done(next_step_id="finish_mobile_proxy")

        abort_reason = await self._apply_mobile_oauth_info(info)
        if abort_reason:
            self._native_mobile_abort_reason = abort_reason
            return self.async_external_step_done(next_step_id="finish_mobile_proxy")

        _LOGGER.debug(
            "Native Microsoft Family mobile OAuth complete; redirecting the "
            "same browser tab directly into the Family web-session phase"
        )
        return await self.async_step_start_web_auth()

    async def _apply_mobile_oauth_info(self, info: dict[str, Any]) -> str | None:
        """Turn a validated mobile OAuth result into pending entry data.

        Returns an abort reason when the result cannot be used (a different
        Microsoft account during reauth), ``None`` otherwise.
        """
        refresh_token = info["refresh_token"]
        new_user_id = str(info.get("user_id") or "")

        if self._is_existing_entry_auth_flow():
            entry = self._get_existing_entry()
            old_user_id = str(entry.data.get(CONF_AUTH_USER_ID, ""))
            if old_user_id and new_user_id and old_user_id != new_user_id:
                return "wrong_account"

            self._prepare_existing_entry_update(entry, refresh_token, new_user_id)
            return None

        unique_id = new_user_id or refresh_token[:20]
        # A flow left open for the same account (typically the reauth started
        # by an existing entry) must not turn a successful sign-in into
        # "already_in_progress" (#50): the existing entry is updated instead.
        await self.async_set_unique_id(unique_id, raise_on_progress=False)
        existing = self.hass.config_entries.async_entry_for_domain_unique_id(
            DOMAIN, unique_id
        )
        if existing is not None:
            _LOGGER.info(
                "Microsoft account already configured; the new sign-in will "
                "update the existing entry instead of creating a second one"
            )
            self._update_entry = existing
            self._prepare_existing_entry_update(existing, refresh_token, new_user_id)
            return None

        data: dict[str, Any] = {CONF_REFRESH_TOKEN: refresh_token}
        if new_user_id:
            data[CONF_AUTH_USER_ID] = new_user_id

        self._pending_data = data
        self._pending_title = info["title"]
        return None

    def _prepare_existing_entry_update(
        self, entry: config_entries.ConfigEntry, refresh_token: str, user_id: str
    ) -> None:
        """Build pending data that renews ``entry`` with a native web session.

        The add-on URL and key are cleared: once native cookies are stored the
        entry runs natively for good, and keeping them would only resurrect
        the legacy path if the cookies were ever lost (#49).
        """
        new_data: dict[str, Any] = {CONF_REFRESH_TOKEN: refresh_token}
        if user_id:
            new_data[CONF_AUTH_USER_ID] = user_id
        if entry.data.get(CONF_AUTH_URL) is not None:
            new_data[CONF_AUTH_URL] = None
        if entry.data.get(CONF_API_KEY) is not None:
            new_data[CONF_API_KEY] = None

        self._pending_data = new_data
        merged_options = dict(entry.options)
        if self._pending_options:
            merged_options.update(self._pending_options)
        merged_options.pop(CONF_AUTH_URL, None)
        merged_options.pop(CONF_API_KEY, None)
        self._pending_options = merged_options
        self._allow_insecure_http_auth = bool(
            merged_options.get(CONF_ALLOW_INSECURE_HTTP_AUTH, False)
        )
        self._pending_title = entry.title

    async def _try_server_side_mobile_oauth(
        self, cookies: list[dict[str, Any]]
    ) -> tuple[str, list[dict[str, Any]]] | None:
        """Obtain the mobile OAuth redirect from an existing web sign-in.

        With the Microsoft SSO cookies of a fresh account.microsoft.com sign-in,
        ``oauth20_authorize.srf`` answers with a single redirect straight to
        ``oauth20_desktop.srf?code=...``: no sign-in page, no consent. Returns
        ``(redirect_url, refreshed_cookies)`` or ``None`` when the browser has
        to do it after all.
        """
        try:
            from .auth.native_proxy import async_fetch_mobile_oauth_redirect
        except Exception as err:  # pragma: no cover - defensive import guard
            _LOGGER.debug("Server-side mobile OAuth unavailable: %s", err)
            return None
        try:
            return await async_fetch_mobile_oauth_redirect(
                self.hass, _build_auth_url(), cookies
            )
        except Exception as err:  # pragma: no cover - network defensive guard
            _LOGGER.debug("Server-side mobile OAuth raised: %r", err)
            return None

    async def _finish_web_first(
        self,
        cookies: list[dict[str, Any]],
        family_token: str | None,
        family_referer: str | None,
    ) -> FlowResult:
        """Complete a web-first sign-in: mobile token server-side, else browser."""
        server_side = await self._try_server_side_mobile_oauth(cookies)
        if server_side is None:
            # The browser holds the same session; let it complete the mobile
            # OAuth hop with the captured cookies preloaded.
            self._web_first_capture = (cookies, family_token, family_referer)
            hass_url = URL(self._browser_hass_url())
            from .auth.native_proxy import (
                AUTH_CALLBACK_PATH,
                MicrosoftFamilyAuthProxy,
                register_native_proxy,
            )

            callback_url = str(
                hass_url.with_path(AUTH_CALLBACK_PATH).with_query(
                    {"flow_id": self.flow_id}
                )
            )
            self._mobile_proxy = MicrosoftFamilyAuthProxy(
                self.hass,
                callback_url=callback_url,
                start_url=_build_auth_url(),
                completion_mode="oauth",
                initial_cookies=cookies,
            )
            register_native_proxy(self.hass, self._mobile_proxy)
            _LOGGER.info(
                "Mobile OAuth could not be completed server-side; "
                "asking the browser to finish it"
            )
            return self.async_external_step(
                step_id="check_mobile_proxy",
                url=str(hass_url.with_path(self._mobile_proxy.access_path)),
            )

        redirect_url, refreshed_cookies = server_side
        try:
            info = await validate_redirect_url(self.hass, redirect_url)
        except InvalidAuth:
            return self.async_abort(reason="native_oauth_failed")
        abort_reason = await self._apply_mobile_oauth_info(info)
        if abort_reason:
            return self.async_abort(reason=abort_reason)
        return self._show_native_success(
            refreshed_cookies or cookies, family_token, family_referer
        )

    def _show_native_success(
        self,
        cookies: list[dict[str, Any]],
        family_token: str | None,
        family_referer: str | None,
    ) -> FlowResult:
        """Merge the web session into pending data and show the final form."""
        assert self._pending_data is not None
        data = dict(self._pending_data)
        data[CONF_WEB_COOKIES] = cookies
        if family_token:
            data[CONF_WEB_FAMILY_TOKEN] = family_token
        else:
            data.pop(CONF_WEB_FAMILY_TOKEN, None)
        if family_referer:
            data[CONF_WEB_FAMILY_REFERER] = family_referer
        else:
            data.pop(CONF_WEB_FAMILY_REFERER, None)
        self._pending_data = data
        _LOGGER.info(
            "Native Microsoft Family sign-in complete: cookies=%d "
            "family_token_present=%s",
            len(cookies),
            bool(family_token),
        )
        if self._is_existing_entry_auth_flow():
            return self.async_show_form(
                step_id="reauth_success",
                data_schema=vol.Schema({}),
            )
        return self.async_show_form(
            step_id="auth_success",
            data_schema=vol.Schema({}),
            last_step=True,
        )

    async def async_step_finish_mobile_proxy(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Exchange captured OAuth code and continue with web-session capture."""
        if self._native_mobile_abort_reason:
            reason = self._native_mobile_abort_reason
            self._native_mobile_abort_reason = None
            return self.async_abort(reason=reason)

        proxy = self._mobile_proxy
        if proxy is None or not proxy.complete or not proxy.oauth_redirect_url:
            return self.async_abort(reason="native_oauth_failed")

        redirect_url = proxy.oauth_redirect_url
        self._mobile_sso_cookies = proxy.export_cookies()
        try:
            from .auth.native_proxy import unregister_native_proxy

            await unregister_native_proxy(self.hass, proxy)
        except Exception as err:
            _LOGGER.debug("Could not close mobile OAuth proxy cleanly: %s", err)
        self._mobile_proxy = None

        try:
            info = await validate_redirect_url(self.hass, redirect_url)
        except InvalidAuth:
            return self.async_abort(reason="native_oauth_failed")

        refresh_token = info["refresh_token"]

        if self._is_existing_entry_auth_flow():
            entry = self._get_existing_entry()
            old_user_id = str(entry.data.get(CONF_AUTH_USER_ID, ""))
            new_user_id = str(info.get("user_id") or "")
            if old_user_id and new_user_id and old_user_id != new_user_id:
                return self.async_abort(reason="wrong_account")
            self._prepare_existing_entry_update(entry, refresh_token, new_user_id)
            if self._mobile_only():
                # No web session: drop any stored browser credentials too.
                assert self._pending_data is not None
                self._pending_data[CONF_WEB_COOKIES] = None
                return await self.async_step_reauth_success(user_input={})
            # Existing entries always renew the web session natively (#49).
            return await self.async_step_start_web_auth()

        user_id = str(info.get("user_id") or "")
        await self.async_set_unique_id(user_id or refresh_token[:20])
        self._abort_if_unique_id_configured()

        data: dict[str, Any] = {CONF_REFRESH_TOKEN: refresh_token}
        if user_id:
            data[CONF_AUTH_USER_ID] = user_id
        if self._uses_legacy_addon():
            data[CONF_AUTH_URL] = self._pending_auth_url
            if self._pending_api_key:
                data[CONF_API_KEY] = self._pending_api_key

        self._pending_data = data
        self._pending_title = info["title"]

        # An add-on URL typed by the user keeps the legacy journey; an entry
        # with Xbox features off needs nothing beyond the mobile token.
        if self._uses_legacy_addon() or self._mobile_only():
            return self.async_create_entry(
                title=self._pending_title,
                data=data,
                options=self._pending_options or {},
            )

        return await self.async_step_start_web_auth()

    async def _try_server_side_family_bootstrap(
        self, cookies: list[dict[str, Any]]
    ) -> tuple[str | None, str | None, list[dict[str, Any]]] | None:
        """Establish the Family web context server-side, without the browser.

        The mobile OAuth phase already yields the Microsoft SSO cookies. The
        Family request-verification token can then be obtained by loading
        /family/home directly from Home Assistant (httpx), exactly like the
        regular polling path does (FamilySafetyWebAPI._warm_family_context).

        Doing this here avoids re-driving the browser through the HA HTTP proxy
        for the silent Family SSO — which Microsoft implements with OAuth URLs
        (``epctrc=/w/...``) that Home Assistant's http.security_filter middleware
        rejects with 400 before the integration ever sees them.

        Returns ``(family_token, family_referer, refreshed_cookies)`` on success,
        or ``None`` if the token could not be captured server-side (the caller
        then falls back to the browser proxy).
        """
        if not cookies:
            return None
        try:
            from .api_client import FamilySafetyWebAPI
        except Exception as err:  # pragma: no cover - defensive import guard
            _LOGGER.debug("Server-side Family bootstrap unavailable: %s", err)
            return None

        # On a first install no entry is loaded yet, so the transport patches
        # of async_setup_entry have not run: without them this bootstrap would
        # go through plain aiohttp with a 15 s timeout and no browser hints.
        apply_httpx_web_transport_patch(self.hass)
        apply_httpx_web_tuning_patch()
        web_api = FamilySafetyWebAPI(None)
        web_api.set_web_cookies(cookies)
        try:
            token = await web_api._warm_family_context()
            refreshed = web_api.export_web_cookies() or cookies
            referer = web_api._family_referer if token else None
        except Exception as err:  # pragma: no cover - network defensive guard
            _LOGGER.debug("Server-side Family bootstrap raised: %r", err)
            token = None
            refreshed = cookies
            referer = None
        finally:
            session = getattr(web_api, "_web_session", None)
            if session is not None and not session.closed:
                try:
                    await session.close()
                except Exception:  # pragma: no cover
                    pass
        if not token:
            _LOGGER.debug(
                "Server-side Family bootstrap did not yield a token "
                "(state=%s); will fall back to browser proxy",
                getattr(web_api, "family_context_state", None),
            )
            return None
        _LOGGER.info(
            "Native Microsoft Family web session captured server-side "
            "(no browser proxy needed): cookies=%d token_length=%d",
            len(refreshed),
            len(token),
        )
        return token, referer, refreshed

    async def async_step_start_web_auth(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Capture the account.microsoft.com Family web session."""
        if self._pending_data is None:
            return self.async_abort(reason="native_auth_state_lost")

        if self._web_first_capture is not None:
            # Web-first flow whose mobile token needed the browser: the web
            # session was captured before that hop, nothing left to fetch.
            cookies, family_token, family_referer = self._web_first_capture
            self._web_first_capture = None
            return self._show_native_success(cookies, family_token, family_referer)

        # Preferred path: complete the Family web session entirely server-side
        # using the SSO cookies from the mobile OAuth phase. This bypasses the
        # browser silent-SSO redirect that HA's security_filter blocks (400).
        server_side = await self._try_server_side_family_bootstrap(
            self._mobile_sso_cookies
        )
        if server_side is not None:
            family_token, family_referer, cookies = server_side
            data = dict(self._pending_data)
            data[CONF_WEB_COOKIES] = cookies
            if family_token:
                data[CONF_WEB_FAMILY_TOKEN] = family_token
            else:
                data.pop(CONF_WEB_FAMILY_TOKEN, None)
            if family_referer:
                data[CONF_WEB_FAMILY_REFERER] = family_referer
            else:
                data.pop(CONF_WEB_FAMILY_REFERER, None)
            self._pending_data = data
            if self._is_existing_entry_auth_flow():
                return self.async_show_form(
                    step_id="reauth_success",
                    data_schema=vol.Schema({}),
                )
            return self.async_show_form(
                step_id="auth_success",
                data_schema=vol.Schema({}),
                last_step=True,
            )

        # Fallback: drive the browser through the proxy (legacy behaviour).
        hass_url = URL(self._browser_hass_url())
        try:
            from .auth.native_proxy import (
                AUTH_CALLBACK_PATH,
                MicrosoftFamilyAuthProxy,
                register_native_proxy,
            )
        except Exception as err:
            _LOGGER.exception("Native Family Safety auth module could not be loaded")
            return self.async_abort(
                reason="native_auth_unavailable",
                description_placeholders={"error": str(err)},
            )

        callback_url = str(
            hass_url.with_path(AUTH_CALLBACK_PATH).with_query({"flow_id": self.flow_id})
        )
        self._native_proxy = MicrosoftFamilyAuthProxy(
            self.hass,
            callback_url=callback_url,
            start_url="https://account.microsoft.com/",
            completion_mode="web",
            initial_cookies=self._mobile_sso_cookies,
        )
        register_native_proxy(self.hass, self._native_proxy)
        proxy_url = str(hass_url.with_path(self._native_proxy.access_path))
        _LOGGER.debug(
            "Native auth flow %s starting Family web-session proxy on the same "
            "external step: initial_cookie_count=%d",
            self.flow_id,
            len(self._mobile_sso_cookies),
        )
        # Keep the same external step id as the mobile OAuth phase.  The native
        # callback redirects the already-open browser tab to proxy_url itself.
        # This intentionally avoids emitting a frontend progress event here: HA's
        # GET handler advances flows by calling async_configure(), so a frontend
        # refresh during an unfinished web phase must not be able to consume a
        # premature completion step.
        return self.async_external_step(step_id="check_mobile_proxy", url=proxy_url)

    async def async_step_wait_family_proxy(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Show Home Assistant's native progress UI while Family SSO finishes."""
        proxy = self._native_proxy
        if proxy is None:
            _LOGGER.warning(
                "Native auth flow %s lost web proxy while waiting for Family SSO",
                self.flow_id,
            )
            return self.async_abort(reason="native_auth_state_lost")

        if proxy.complete:
            _LOGGER.debug(
                "Native auth flow %s Family SSO completed while HA progress step "
                "was active; returning progress_done -> finish_proxy",
                self.flow_id,
            )
            return self.async_show_progress_done(next_step_id="finish_proxy")

        if self._family_wait_task is None or self._family_wait_task.done():
            self._family_wait_task = self.hass.async_create_task(
                proxy.async_wait_until_complete(),
                "Microsoft Family Safety Family SSO wait",
            )
            _LOGGER.debug(
                "Native auth flow %s started HA native Family SSO progress task",
                self.flow_id,
            )

        return self.async_show_progress(
            step_id="wait_family_proxy",
            progress_action="family_sso",
            progress_task=self._family_wait_task,
        )

    async def async_step_check_proxy(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Compatibility handler for a web external step from older in-flight flows."""
        proxy = self._native_proxy
        _LOGGER.debug(
            "Native auth flow %s entered compatibility check_proxy step: "
            "proxy_present=%s complete=%s pending_data=%s",
            self.flow_id,
            proxy is not None,
            bool(proxy and proxy.complete),
            self._pending_data is not None,
        )
        if proxy is None:
            return self.async_external_step_done(next_step_id="finish_proxy")
        if not proxy.complete:
            return self.async_external_step(
                step_id="check_proxy",
                url=str(URL(self._browser_hass_url()).with_path(proxy.access_path)),
            )
        return self.async_external_step_done(next_step_id="finish_proxy")

    def _attach_to_finish_task(self) -> FlowResult | None:
        """Attach a repeat finish_proxy entry to the tracked completion.

        Returns None when no completion has been started yet, i.e. this entry
        should start it.
        """
        if self._finish_task is None:
            return None
        if not self._finish_task.done():
            _LOGGER.debug(
                "Native auth flow %s: repeat finish_proxy entry while the "
                "web-first completion is still running; attaching to it",
                self.flow_id,
            )
            return self.async_show_progress(
                step_id="finish_proxy",
                progress_action="family_sso",
                progress_task=self._finish_task,
            )
        if self._finish_result is None:
            try:
                self._finish_result = self._finish_task.result()
            except Exception:  # noqa: BLE001 - surface as a flow abort
                _LOGGER.exception(
                    "Native auth flow %s failed while completing the "
                    "web-first sign-in",
                    self.flow_id,
                )
                self._finish_result = self.async_abort(reason="native_auth_failed")
            return self.async_show_progress_done(next_step_id="finish_web_first_done")
        # Defensive: the flow manager removes the flow once a terminal result
        # is returned, so this should be unreachable.
        return self._finish_result

    async def async_step_finish_proxy(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        self._family_wait_task = None

        # This step can be entered more than once for a single sign-in: it is
        # reached both from async_step_wait_family_proxy's progress_done and
        # from the browser callback, and HA's GET handler advances flows by
        # calling async_configure(). The first entry clears self._native_proxy
        # (below) before awaiting the mobile-token exchange, so an unguarded
        # second entry lands in the "proxy is None" branch and aborts a flow
        # that is actually succeeding. Attach repeat entries to the tracked
        # completion instead. (Same class of race the existing-entry path guards
        # against further down in this method.)
        if (attached := self._attach_to_finish_task()) is not None:
            return attached

        proxy = self._native_proxy
        _LOGGER.debug(
            "Native auth flow %s entering finish_proxy: proxy_present=%s "
            "proxy_complete=%s pending_data=%s",
            self.flow_id,
            proxy is not None,
            bool(proxy and proxy.complete),
            self._pending_data is not None,
        )
        if proxy is None or not proxy.complete:
            _LOGGER.warning(
                "Native auth flow %s cannot finish web authentication: "
                "proxy_present=%s proxy_complete=%s pending_data=%s",
                self.flow_id,
                proxy is not None,
                bool(proxy and proxy.complete),
                self._pending_data is not None,
            )
            return self.async_abort(reason="native_auth_failed")
        cookies = proxy.export_cookies()
        _LOGGER.debug(
            "Native auth flow %s exporting completed web session: cookie_count=%d",
            self.flow_id,
            len(cookies),
        )
        try:
            from .auth.native_proxy import unregister_native_proxy

            await unregister_native_proxy(self.hass, proxy)
        except Exception as err:
            _LOGGER.debug("Could not unregister native web auth proxy: %s", err)
        # A second entry can pass the guard above while the first is suspended
        # in that await (the proxy is still set and complete until the line
        # below). Whichever entry resumes first starts the completion; the
        # other attaches to it here instead of starting a second exchange.
        if (attached := self._attach_to_finish_task()) is not None:
            return attached
        self._native_proxy = None
        if not cookies:
            _LOGGER.warning(
                "Native auth flow %s web proxy completed without exportable Microsoft cookies",
                self.flow_id,
            )
            return self.async_abort(reason="native_auth_failed")

        family_token = proxy.family_request_verification_token
        family_referer = proxy.family_referer
        _LOGGER.debug(
            "Native auth flow %s captured Family browser context: "
            "token_present=%s token_length=%d referer_path=%s",
            self.flow_id, bool(family_token), len(family_token or ""),
            URL(family_referer).path if family_referer else None,
        )

        if self._pending_data is None:
            # Web-first flow: the mobile refresh token comes next, from the
            # cookies the browser just established. Run it as a tracked task
            # rather than awaiting inline: self._native_proxy has just been
            # cleared, so if the browser callback re-enters this step while the
            # exchange is in flight it would otherwise abort the flow. The
            # guard at the top of this method attaches repeat entries here.
            self._finish_task = self.hass.async_create_task(
                self._finish_web_first(cookies, family_token, family_referer),
                "Microsoft Family Safety web-first completion",
            )
            return self.async_show_progress(
                step_id="finish_proxy",
                progress_action="family_sso",
                progress_task=self._finish_task,
            )

        data = dict(self._pending_data)
        data[CONF_WEB_COOKIES] = cookies
        if family_token:
            data[CONF_WEB_FAMILY_TOKEN] = family_token
        else:
            data.pop(CONF_WEB_FAMILY_TOKEN, None)
        if family_referer:
            data[CONF_WEB_FAMILY_REFERER] = family_referer
        else:
            data.pop(CONF_WEB_FAMILY_REFERER, None)

        if self._is_existing_entry_auth_flow():
            # Do not terminate the reauth directly from the backend-driven
            # EXTERNAL_STEP_DONE fetch. Home Assistant's frontend can issue a
            # follow-up fetch for the same flow while the terminal abort is being
            # processed, which surfaces as "Invalid flow specified" even though
            # the credentials were already updated. Keep the flow alive on a
            # final confirmation form; the user's submit request then receives
            # the terminal abort directly and no stale fetch is possible.
            self._pending_data = data
            _LOGGER.debug(
                "Native Microsoft Family credentials captured for existing entry; "
                "showing final confirmation step"
            )
            return self.async_show_form(
                step_id="reauth_success",
                data_schema=vol.Schema({}),
            )

        # Keep a successful initial setup alive on a final confirmation form.
        # Besides giving the user an explicit Continue action, this also avoids
        # removing the flow while a delayed frontend refresh may still be in flight.
        self._pending_data = data
        _LOGGER.debug(
            "Native Microsoft Family credentials captured for new entry; "
            "showing final confirmation step"
        )
        return self.async_show_form(
            step_id="auth_success",
            data_schema=vol.Schema({}),
            last_step=True,
        )

    async def async_step_finish_web_first_done(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Return the result produced by the tracked web-first completion.

        async_show_progress_done() cannot itself carry a terminal result, so the
        result computed in async_step_finish_proxy is handed back here. It may be
        a created entry, an abort, or the external step that asks the browser to
        finish the mobile OAuth hop when it could not be done server-side.
        """
        result = self._finish_result
        if result is None:
            _LOGGER.warning(
                "Native auth flow %s reached finish_web_first_done with no result",
                self.flow_id,
            )
            return self.async_abort(reason="native_auth_failed")
        return result

    async def async_step_auth_success(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Finish a successful initial native authentication."""
        if user_input is None:
            return self.async_show_form(
                step_id="auth_success",
                data_schema=vol.Schema({}),
                last_step=True,
            )
        if self._pending_data is None:
            return self.async_abort(reason="native_auth_state_lost")
        if self._update_entry is not None:
            return self._async_finish_existing_account_update()
        return self.async_create_entry(
            title=self._pending_title,
            data=dict(self._pending_data),
            options=self._pending_options or {},
        )

    def _async_finish_existing_account_update(self) -> FlowResult:
        """Store a user-flow sign-in into the account's existing entry (#50).

        Other flows still open for the same account (usually the reauth the
        entry started) are aborted: their purpose is fulfilled and leaving
        them would keep a stale repair prompt around.
        """
        entry = self._update_entry
        assert entry is not None and self._pending_data is not None
        updates = dict(self._pending_data)
        updates.setdefault(CONF_WEB_FAMILY_TOKEN, None)
        updates.setdefault(CONF_WEB_FAMILY_REFERER, None)
        for flow in self._async_in_progress(include_uninitialized=True):
            if flow["flow_id"] != self.flow_id and flow["context"].get(
                "unique_id"
            ) == entry.unique_id:
                self.hass.config_entries.flow.async_abort(flow["flow_id"])
        _LOGGER.info(
            "Microsoft Family Safety sign-in completed for an already configured "
            "account; updating and reloading the existing entry"
        )
        # The update listener only reloads on an options change; new credentials
        # need one too, and core no longer lets the helper do it for us (2026.12).
        result = self.async_update_and_abort(
            entry,
            data_updates=updates,
            options=self._pending_options or entry.options,
            reason="reauth_successful",
        )
        self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return result

    async def async_step_reauth_success(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Finalize a successful reauthentication from a frontend POST."""
        if user_input is None:
            return self.async_show_form(
                step_id="reauth_success",
                data_schema=vol.Schema({}),
            )

        if self._pending_data is None:
            return self.async_abort(reason="native_auth_state_lost")

        entry = self._get_existing_entry()
        # Home Assistant's data_updates are merged into the existing entry data.
        # A reconfigure that fails to capture a new Family antiforgery token must
        # therefore explicitly overwrite the previous token/referer with None;
        # omitting the keys would silently resurrect stale browser context.
        updates = dict(self._pending_data)
        updates.setdefault(CONF_WEB_FAMILY_TOKEN, None)
        updates.setdefault(CONF_WEB_FAMILY_REFERER, None)
        _LOGGER.debug(
            "Finalizing existing-entry Microsoft Family credentials: "
            "family_token_present=%s family_referer_present=%s",
            bool(updates.get(CONF_WEB_FAMILY_TOKEN)),
            bool(updates.get(CONF_WEB_FAMILY_REFERER)),
        )
        if self.source == SOURCE_RECONFIGURE:
            _LOGGER.info(
                "Microsoft Family Safety reconfiguration completed; "
                "updating and reloading config entry"
            )
            result = self.async_update_and_abort(
                entry,
                data_updates=updates,
                options=self._pending_options or entry.options,
            )
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
            return result

        _LOGGER.info(
            "Microsoft Family Safety reauthentication completed; updating and reloading config entry"
        )
        # Same reload as above: a coordinator loaded without web credentials (Xbox
        # just ticked) would otherwise never see them and ask to sign in again.
        result = self.async_update_and_abort(
            entry,
            data_updates=updates,
            options=self._pending_options or entry.options,
        )
        self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return result

    async def async_step_auth(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manual OAuth fallback for HTTP-only Home Assistant installations."""
        errors: dict[str, str] = {}
        if user_input is not None:
            redirect_url = user_input.get(CONF_REDIRECT_URL, "").strip()
            if not redirect_url:
                errors["base"] = "no_redirect_url"
            else:
                try:
                    info = await validate_redirect_url(self.hass, redirect_url)
                except InvalidAuth:
                    errors["base"] = ERROR_AUTH_FAILED
                except Exception:
                    _LOGGER.exception("Unexpected exception during manual authentication")
                    errors["base"] = "unknown"
                else:
                    return await self._async_finish_manual_auth(info)

        return self.async_show_form(
            step_id="auth",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_REDIRECT_URL): str,
                }
            ),
            description_placeholders={"auth_url": _build_auth_url()},
            errors=errors,
        )

    async def _async_finish_manual_auth(self, info: dict[str, Any]) -> FlowResult:
        """The manual step's result, keyed on the Microsoft user id like the other paths.

        A reauth or reconfigure updates its entry (same account only); a new
        entry gets the user id as unique id, so the same account is not added twice.
        """
        refresh_token = info["refresh_token"]
        user_id = str(info.get("user_id") or "")
        if self._is_existing_entry_auth_flow():
            entry = self._get_existing_entry()
            old_user_id = str(entry.data.get(CONF_AUTH_USER_ID, ""))
            if old_user_id and user_id and old_user_id != user_id:
                return self.async_abort(reason="wrong_account")
            self._prepare_existing_entry_update(entry, refresh_token, user_id)
            assert self._pending_data is not None
            # The manual step only gives the mobile token: no web session.
            self._pending_data[CONF_WEB_COOKIES] = None
            return await self.async_step_reauth_success(user_input={})
        await self.async_set_unique_id(user_id or refresh_token[:20])
        self._abort_if_unique_id_configured()
        data: dict[str, Any] = {CONF_REFRESH_TOKEN: refresh_token}
        if user_id:
            data[CONF_AUTH_USER_ID] = user_id
        return self.async_create_entry(
            title=info["title"], data=data, options=self._pending_options or {}
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manually renew Microsoft credentials from HA's Reconfigure action."""
        entry = self._get_reconfigure_entry()
        self._pending_options = dict(entry.options)
        self._allow_insecure_http_auth = bool(
            entry.options.get(CONF_ALLOW_INSECURE_HTTP_AUTH, False)
        )
        self._pending_title = entry.title
        await self._async_check_xbox_link(entry)
        return await self.async_step_reauth_full_confirm(user_input)

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> FlowResult:
        """Begin a linked Home Assistant reauthentication flow."""
        entry = self._get_existing_entry()
        self._pending_options = dict(entry.options)
        self._allow_insecure_http_auth = bool(
            entry.options.get(CONF_ALLOW_INSECURE_HTTP_AUTH, False)
        )
        self._pending_title = entry.title
        await self._async_check_xbox_link(entry)
        # Use a new step id so stale frontend translations from the prototype
        # cannot inject the old manual-{auth_url} text into reauth.
        return await self.async_step_reauth_full_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Compatibility alias for reauth flows started by older test builds."""
        return await self.async_step_reauth_full_confirm(user_input)

    async def async_step_reauth_full_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm and start full mobile + web reauthentication."""
        entry = self._get_existing_entry()
        current_allow_http = bool(
            entry.options.get(CONF_ALLOW_INSECURE_HTTP_AUTH, False)
        )
        self._pending_title = entry.title

        if user_input is None:
            return self.async_show_form(
                step_id="reauth_full_confirm",
                data_schema=vol.Schema(
                    {
                        vol.Optional(
                            CONF_ALLOW_INSECURE_HTTP_AUTH,
                            default=current_allow_http,
                        ): cv.boolean,
                    }
                ),
                # Compatibility placeholders are deliberately supplied even though
                # the current translation does not reference them. This prevents
                # FORMATJS MISSING_VALUE failures if a browser still has one of the
                # pre-v10 translations cached.
                description_placeholders={
                    "auth_url": _build_auth_url(),
                    "addon_status": "native Home Assistant browser authentication",
                },
            )

        self._allow_insecure_http_auth = bool(
            user_input.get(CONF_ALLOW_INSECURE_HTTP_AUTH, current_allow_http)
        )
        self._pending_options = dict(entry.options)
        self._pending_options[CONF_ALLOW_INSECURE_HTTP_AUTH] = (
            self._allow_insecure_http_auth
        )

        try:
            return await self.async_step_start_mobile_auth()
        except NativeAuthLocalHttpRequired:
            return self.async_abort(reason="native_http_not_local")
        except NativeAuthHttpsRequired:
            # Without Xbox the mobile token is all an entry needs: the manual
            # redirect step renews it on an HTTP-only instance, as at creation.
            if self._mobile_only():
                return await self.async_step_auth()
            return self.async_abort(reason="native_https_required")


#: How long the Xbox link waits for the browser sign-in before offering the
#: manual paste step instead: as long as the proxy stays open, so a parent
#: still busy with a second factor is not switched to the paste step while
#: the sign-in is open.
XBOX_LINK_PROXY_TIMEOUT = AUTH_PROXY_LIFETIME_SECONDS


def _options_browser_hass_url(hass: HomeAssistant, allow_insecure_http: bool) -> str | None:
    """The Home Assistant URL for the Xbox link proxy, or None.

    Same rule as the main sign-in (``_browser_hass_url``). None sends the
    caller to the manual paste step.
    """
    try:
        return _browser_hass_url(hass, allow_insecure_http)
    except (NativeAuthHttpsRequired, NativeAuthLocalHttpRequired):
        return None


class FamilySafetyOptionsFlow(config_entries.OptionsFlow):
    """Handle options for Microsoft Family Safety."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        """Initialize options flow."""
        self._config_entry = config_entry
        self._pending_options: dict[str, Any] = {}
        self._xbox_link_url: str | None = None
        self._xbox_verifier: str | None = None
        self._xbox_proxy: Any = None
        self._xbox_link_task: asyncio.Task[None] | None = None
        self._xbox_progress_url: str | None = None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        if user_input is not None:
            data = dict(user_input)
            link_xbox = bool(data.pop(CONF_XBOX_LINK, False))
            data[CONF_XBOX_FEATURES] = _wants_xbox(data.get(CONF_PLATFORMS))
            # The add-on fields are gone from the form; keep a legacy entry's
            # values so saving the options does not cut it off its add-on.
            for key in (CONF_AUTH_URL, CONF_API_KEY):
                if self._config_entry.options.get(key):
                    data[key] = self._config_entry.options[key]
            if link_xbox and data[CONF_XBOX_FEATURES]:
                self._pending_options = data
                return await self.async_step_xbox_link()
            return self.async_create_entry(title="", data=data)
        current_interval = self._config_entry.options.get(
            CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL
        )
        current_platforms = self._config_entry.options.get(
            CONF_PLATFORMS, DEFAULT_PLATFORMS
        )
        current_allow_insecure_http_auth = self._config_entry.options.get(
            CONF_ALLOW_INSECURE_HTTP_AUTH, False
        )
        # Entries created before the option keep the Xbox features (and the
        # web session) until the user unticks Xbox here.
        if self._config_entry.options.get(
            CONF_XBOX_FEATURES, DEFAULT_XBOX_FEATURES
        ) and not _wants_xbox(current_platforms):
            current_platforms = [*current_platforms, "Xbox"]
        users_selector, current_allowed = await _allowed_users_selector(
            self.hass, self._config_entry.options.get(CONF_ALLOWED_USERS)
        )
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_UPDATE_INTERVAL,
                        default=current_interval,
                    ): vol.All(vol.Coerce(int), vol.Range(min=30, max=3600)),
                    vol.Optional(
                        CONF_PLATFORMS,
                        default=current_platforms,
                    ): cv.multi_select(
                        {p: p for p in AVAILABLE_PLATFORMS}
                    ),
                    vol.Optional(
                        CONF_ALLOWED_USERS,
                        default=current_allowed,
                    ): users_selector,
                    vol.Optional(
                        CONF_ALLOW_INSECURE_HTTP_AUTH,
                        default=current_allow_insecure_http_auth,
                    ): cv.boolean,
                    vol.Optional(CONF_XBOX_LINK, default=False): cv.boolean,
                }
            ),
        )

    async def async_step_xbox_link(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Link the Xbox Family Settings sign-in through the native OAuth proxy.

        The user signs in once in the browser, through the same temporary proxy
        as the main sign-in, which captures the oauth20_desktop.srf code itself:
        there is no address to copy. The browser callback only shows a close
        page for an options flow; this step's own progress task notices the
        captured code. Without a usable Home Assistant URL, or when the sign-in
        does not complete, the manual paste step takes over.
        """
        if self._xbox_link_task is None:
            from .auth.native_proxy import (
                AUTH_CALLBACK_PATH,
                MicrosoftFamilyAuthProxy,
                register_native_proxy,
            )
            from .xbox_family_api import build_authorize_url

            hass_url = _options_browser_hass_url(
                self.hass,
                bool(self._pending_options.get(CONF_ALLOW_INSECURE_HTTP_AUTH)),
            )
            if hass_url is None:
                _LOGGER.info(
                    "No HTTPS Home Assistant URL for the Xbox link proxy; "
                    "using the manual paste step"
                )
                return await self.async_step_xbox_link_manual()
            auth_url, self._xbox_verifier = build_authorize_url()
            callback_url = str(
                URL(hass_url)
                .with_path(AUTH_CALLBACK_PATH)
                .with_query({"flow_id": self.flow_id})
            )
            self._xbox_proxy = MicrosoftFamilyAuthProxy(
                self.hass,
                callback_url=callback_url,
                start_url=auth_url,
                completion_mode="oauth",
            )
            register_native_proxy(self.hass, self._xbox_proxy)
            self._xbox_progress_url = str(
                URL(hass_url).with_path(self._xbox_proxy.access_path)
            )
            self._xbox_link_task = self.hass.async_create_task(
                self._async_wait_xbox_redirect()
            )
        if not self._xbox_link_task.done():
            # Also when the frontend asks again while the sign-in is still
            # open (the app coming back from the browser): keep waiting.
            return self.async_show_progress(
                step_id="xbox_link",
                progress_action="xbox_link",
                description_placeholders={"url": self._xbox_progress_url or ""},
                progress_task=self._xbox_link_task,
            )
        return self.async_show_progress_done(next_step_id="finish_xbox_proxy")

    async def _async_wait_xbox_redirect(self) -> None:
        """Wait until the proxy saw Microsoft's redirect (a code or an error)."""
        proxy = self._xbox_proxy
        deadline = self.hass.loop.time() + XBOX_LINK_PROXY_TIMEOUT
        while proxy is not None and proxy.oauth_redirect_url is None:
            if self.hass.loop.time() > deadline:
                _LOGGER.info("Xbox link proxy timed out waiting for the sign-in")
                return
            await asyncio.sleep(1)

    async def async_step_finish_xbox_proxy(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Link from the code the proxy captured, or fall back to the paste step."""
        from .xbox_family_api import XboxFamilyAPI, XboxFamilyError

        proxy = self._xbox_proxy
        redirect_url = proxy.oauth_redirect_url if proxy and proxy.complete else None
        await self._async_close_xbox_proxy()
        self._xbox_link_task = None
        if not (redirect_url and self._xbox_verifier):
            _LOGGER.info(
                "The Xbox link proxy saw no sign-in code (%s); using the manual paste step",
                "error redirect" if redirect_url or (proxy and proxy.oauth_redirect_url)
                else "no redirect",
            )
            return await self.async_step_xbox_link_manual()
        # As in the manual step: through the running coordinator's instance, so
        # the new token is used at once.
        coordinator = self.hass.data.get(DOMAIN, {}).get(self._config_entry.entry_id)
        api = getattr(coordinator, "xbox_family", None) or XboxFamilyAPI(
            self.hass, self._config_entry.entry_id
        )
        try:
            await api.async_link_from_redirect(redirect_url, self._xbox_verifier, "proxy")
        except XboxFamilyError as err:
            _LOGGER.warning("Xbox Family Settings link via the proxy failed: %s", err)
            return await self.async_step_xbox_link_manual()
        if coordinator is not None:
            coordinator.async_xbox_linked()
        return self.async_create_entry(title="", data=self._pending_options)

    async def _async_close_xbox_proxy(self) -> None:
        """Close the Xbox link proxy, if one is open."""
        from .auth.native_proxy import unregister_native_proxy

        proxy, self._xbox_proxy = self._xbox_proxy, None
        if proxy is None:
            return
        try:
            await unregister_native_proxy(self.hass, proxy)
        except Exception as err:  # noqa: BLE001 - cleanup only
            _LOGGER.debug("Could not close the Xbox link proxy cleanly: %s", err)

    @callback
    def async_remove(self) -> None:
        """Close the proxy when the dialog is closed during the sign-in."""
        if self._xbox_proxy is not None:
            self.hass.async_create_task(self._async_close_xbox_proxy())

    async def async_step_xbox_link_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Link the Xbox Family Settings sign-in by pasting the redirect.

        Same manual step as the integration's old "paste the redirect URL":
        sign in on the link, then paste the oauth20_desktop.srf address the
        browser lands on. The code in it is single-use and needs the PKCE
        verifier kept here, so the address is useless to anyone else.
        """
        from .xbox_family_api import XboxFamilyAPI, XboxFamilyError, build_authorize_url

        errors: dict[str, str] = {}
        if user_input is not None and self._xbox_verifier:
            # Link through the running coordinator's instance when there is
            # one: a token saved by a separate client would only be read at
            # the next reload, and the options are usually unchanged.
            coordinator = self.hass.data.get(DOMAIN, {}).get(self._config_entry.entry_id)
            api = getattr(coordinator, "xbox_family", None) or XboxFamilyAPI(
                self.hass, self._config_entry.entry_id
            )
            try:
                await api.async_link_from_redirect(
                    user_input["redirect_url"], self._xbox_verifier, "manual"
                )
            except XboxFamilyError as err:
                _LOGGER.warning("Xbox Family Settings link failed: %s", err)
                errors["base"] = "xbox_link_failed"
                self._xbox_link_url = None
            else:
                if coordinator is not None:
                    coordinator.async_xbox_linked()
                return self.async_create_entry(title="", data=self._pending_options)
        if self._xbox_link_url is None:
            self._xbox_link_url, self._xbox_verifier = build_authorize_url()
        return self.async_show_form(
            step_id="xbox_link_manual",
            data_schema=vol.Schema({vol.Required("redirect_url"): str}),
            description_placeholders={
                "url": self._xbox_link_url,
                "redirect_prefix": "https://login.live.com/oauth20_desktop.srf?code=",
            },
            errors=errors,
        )


class InvalidAuth(HomeAssistantError):
    """Error to indicate authentication failure."""


class NativeAuthHttpsRequired(HomeAssistantError):
    """Native password proxying requires HTTPS unless local HTTP was opted into."""


class NativeAuthLocalHttpRequired(HomeAssistantError):
    """The opted-in HTTP proxy URL was not clearly local/private."""
