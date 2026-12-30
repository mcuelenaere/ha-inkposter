"""Cloud API client for the Inkposter integration.

Handles authentication (login + token refresh with HMAC-SHA256 signing),
frame listing, status polling, converter profile fetching, client-side NTX
image conversion + upload (/item/upload-converted), display assignment
(/item/show-on-frame), and frame actions.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time
import uuid
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store

from .const import (
    API_BASE,
    CLIENT_ID,
    CLIENT_SECRET,
    DEFAULT_HEADERS,
    DOMAIN,
    REFRESH_BUFFER_SECS,
)
from .ntx import (
    DEFAULT_PROFILES,
    ConverterProfile,
    convert_image_to_ntx,
    resolve_panel_spec,
)

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
STORAGE_KEY_PREFIX = f"{DOMAIN}.api_tokens"

UPLOAD_EXTRA_HEADERS = {
    "Upload-Draft-Interop-Version": "6",
    "Upload-Complete": "?1",
}


class InkposterApiError(RuntimeError):
    """Error returned by the Inkposter cloud API."""

    def __init__(self, status: int, message: str, body: str = "") -> None:
        self.status = status
        self.body = body
        detail = f"{status} {message}"
        if body:
            detail = f"{detail} - {body}"
        super().__init__(detail)


async def _raise_for_status(resp: Any) -> None:
    """Raise InkposterApiError including the response body on HTTP errors."""
    if resp.status < 400:
        return
    try:
        body = await resp.text()
    except Exception:
        body = ""
    raise InkposterApiError(resp.status, resp.reason or "Error", body.strip())


def _compute_signature(timestamp: int) -> str:
    """Compute HMAC-SHA256 signature for auth endpoints."""
    message = f"{CLIENT_ID}{timestamp}"
    return hmac.new(
        CLIENT_SECRET.encode(), message.encode(), hashlib.sha256
    ).hexdigest()


def _signed_params() -> dict[str, str]:
    """Return timestamp + signature query params for auth endpoints."""
    ts = int(time.time() * 1000)
    sig = _compute_signature(ts)
    return {"timestamp": str(ts), "signature": sig}


class InkposterApiClient:
    """Async client for the Inkposter cloud API."""

    def __init__(
        self,
        hass: HomeAssistant,
        email: str,
        password: str,
        entry_id: str,
    ) -> None:
        self._hass = hass
        self._email = email
        self._password = password
        self._entry_id = entry_id

        self._device_id: str = ""
        self._access_token: str = ""
        self._refresh_token: str = ""
        self._expires_at: float = 0.0

        self._refresh_lock = asyncio.Lock()
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY_PREFIX}.{entry_id}"
        )
        self._converter_profiles: dict[str, ConverterProfile] = {}

    # ------------------------------------------------------------------
    # Token persistence
    # ------------------------------------------------------------------

    async def _load_persisted_tokens(self) -> bool:
        """Load tokens from disk. Returns True if valid tokens were loaded."""
        data = await self._store.async_load()
        if not data:
            return False
        self._device_id = data.get("device_id", "")
        self._access_token = data.get("access_token", "")
        self._refresh_token = data.get("refresh_token", "")
        self._expires_at = data.get("expires_at", 0.0)
        return bool(self._access_token and self._expires_at > time.time())

    async def _save_tokens(self) -> None:
        """Persist current tokens to disk."""
        await self._store.async_save(
            {
                "device_id": self._device_id,
                "access_token": self._access_token,
                "refresh_token": self._refresh_token,
                "expires_at": self._expires_at,
            }
        )

    # ------------------------------------------------------------------
    # Auth: login + refresh
    # ------------------------------------------------------------------

    def _auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        """Build headers with current Bearer token."""
        headers = {
            **DEFAULT_HEADERS,
            "Authorization": f"Bearer {self._access_token}",
            "x-header-deviceid": self._device_id,
        }
        if extra:
            headers.update(extra)
        return headers

    async def async_login(self) -> dict[str, Any]:
        """Perform a fresh login. Returns the full response JSON."""
        if not self._device_id:
            self._device_id = str(uuid.uuid4())

        session = async_get_clientsession(self._hass)
        url = f"{API_BASE}/auth/login"
        params = _signed_params()
        body = {
            "email": self._email,
            "password": self._password,
            "deviceId": self._device_id,
        }
        headers = {
            **DEFAULT_HEADERS,
            "Content-Type": "application/json",
            "x-header-deviceid": self._device_id,
        }

        _LOGGER.debug("Inkposter: logging in as %s", self._email)
        resp = await session.post(url, params=params, json=body, headers=headers)
        await _raise_for_status(resp)
        data = await resp.json()
        self._apply_auth_response(data)
        _LOGGER.debug("Inkposter: login successful (expires_at=%s)", self._expires_at)
        return data

    async def _async_refresh(self) -> None:
        """Refresh the access token."""
        session = async_get_clientsession(self._hass)
        url = f"{API_BASE}/auth/refresh-token"
        headers = {
            **DEFAULT_HEADERS,
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._access_token}",
            "x-header-deviceid": self._device_id,
        }
        body = {"deviceId": self._device_id}

        _LOGGER.debug("Inkposter: refreshing access token")
        resp = await session.post(url, json=body, headers=headers)
        await _raise_for_status(resp)
        data = await resp.json()
        self._apply_auth_response(data)
        _LOGGER.debug("Inkposter: token refreshed (expires_at=%s)", self._expires_at)

    def _apply_auth_response(self, data: dict[str, Any]) -> None:
        """Apply tokens from a login/refresh response."""
        self._access_token = data["accessToken"]
        self._refresh_token = data["refreshToken"]
        # expiresIn is a Unix timestamp (seconds), not a duration
        self._expires_at = float(data["expiresIn"])
        self._hass.async_create_task(self._save_tokens())

    def _is_token_expiring_soon(self) -> bool:
        return time.time() >= self._expires_at - REFRESH_BUFFER_SECS

    async def async_ensure_token(self) -> None:
        """Ensure we have a valid access token (load, refresh, or login)."""
        async with self._refresh_lock:
            # Try loading persisted tokens first.
            if not self._access_token:
                if await self._load_persisted_tokens():
                    if not self._is_token_expiring_soon():
                        return
                    try:
                        await self._async_refresh()
                        return
                    except Exception:
                        _LOGGER.debug("Refresh of persisted token failed, logging in")

            # If we have a token that's still valid, we're good.
            if self._access_token and not self._is_token_expiring_soon():
                return

            # Try refresh if we have a token at all.
            if self._access_token:
                try:
                    await self._async_refresh()
                    return
                except Exception:
                    _LOGGER.debug("Token refresh failed, falling back to login")

            # Last resort: fresh login.
            await self.async_login()

    async def _async_refresh_or_login(self) -> None:
        """Refresh token under lock, falling back to a fresh login."""
        async with self._refresh_lock:
            try:
                await self._async_refresh()
            except Exception:
                await self.async_login()

    async def _async_request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        data: Any = None,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
    ) -> Any:
        """Make an authenticated API request with auto-refresh on 401."""
        await self.async_ensure_token()

        session = async_get_clientsession(self._hass)
        url = f"{API_BASE}/{path.lstrip('/')}"
        req_headers = self._auth_headers(headers)

        resp = await session.request(
            method, url, json=json, data=data, headers=req_headers, params=params
        )

        if resp.status == 401:
            _LOGGER.debug("Got 401 from %s, refreshing token", path)
            await self._async_refresh_or_login()
            req_headers = self._auth_headers(headers)
            resp = await session.request(
                method, url, json=json, data=data, headers=req_headers, params=params
            )

        await _raise_for_status(resp)

        if resp.content_type and "json" in resp.content_type:
            return await resp.json()
        return await resp.read()

    # ------------------------------------------------------------------
    # Frames & models
    # ------------------------------------------------------------------

    async def async_get_frames(self) -> list[dict[str, Any]]:
        """Get the list of user frames from the cloud API."""
        data = await self._async_request("GET", "/user/frames", params={"limit": "100"})
        return data.get("frames", [])

    async def async_get_converter_profile(
        self, model_alias: str
    ) -> ConverterProfile:
        """Fetch and cache GET /models/{model_alias}/epaper-converter-profile."""
        if model_alias in self._converter_profiles:
            return self._converter_profiles[model_alias]

        try:
            payload = await self._async_request(
                "GET", f"/models/{model_alias}/epaper-converter-profile"
            )
            profile = ConverterProfile.from_api(payload)
            self._converter_profiles[model_alias] = profile
            return profile
        except Exception as err:
            _LOGGER.debug(
                "Could not fetch converter profile for %s (%s), using defaults",
                model_alias,
                err,
            )
            try:
                panel = resolve_panel_spec(model_alias)
                return DEFAULT_PROFILES.get(panel.canonical_model, ConverterProfile())
            except ValueError:
                return ConverterProfile()

    # ------------------------------------------------------------------
    # Status endpoints
    # ------------------------------------------------------------------

    async def async_get_frame_status(self) -> list[dict[str, Any]]:
        """GET /frame/status -- returns list of {frame_uuid: status_dict}."""
        return await self._async_request("GET", "/frame/status")

    async def async_get_image_status(self) -> list[dict[str, Any]]:
        """GET /frame/image-status -- image transfer progress."""
        return await self._async_request("GET", "/frame/image-status")

    async def async_get_version_check(self) -> list[dict[str, Any]]:
        """GET /frame/version-check -- firmware update availability."""
        return await self._async_request("GET", "/frame/version-check")

    async def async_get_user_profile(self) -> dict[str, Any]:
        """GET /user/profile."""
        return await self._async_request("GET", "/user/profile")

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    async def async_send_action(
        self, frame_uuids: list[str], actions: list[str]
    ) -> dict[str, Any]:
        """POST /frame/actions -- send cloud-side commands to frames."""
        return await self._async_request(
            "POST",
            "/frame/actions",
            json={"frames": frame_uuids, "actions": actions},
            headers={"Content-Type": "application/json"},
        )

    # ------------------------------------------------------------------
    # Image upload (client-side NTX conversion) + display
    # ------------------------------------------------------------------

    async def async_upload_converted(
        self,
        ntx_bytes: bytes,
        model_alias: str,
        orientation: str = "landscape",
        item_id: str | None = None,
    ) -> dict[str, Any]:
        """Upload a pre-converted .ntx image (POST /item/upload-converted).

        Returns {"itemId": "<server-assigned-uuid>"}.
        """
        import aiohttp

        client_item_id = item_id or str(uuid.uuid4()).upper()

        def _build_form() -> aiohttp.FormData:
            form = aiohttp.FormData()
            form.add_field(
                "file",
                ntx_bytes,
                filename="converted_image.ntx",
                content_type="application/octet-stream",
            )
            form.add_field("modelAlias", model_alias, content_type="text/plain")
            form.add_field("orientation", orientation, content_type="text/plain")
            form.add_field("itemId", client_item_id, content_type="text/plain")
            return form

        await self.async_ensure_token()
        session = async_get_clientsession(self._hass)
        url = f"{API_BASE}/item/upload-converted"
        headers = self._auth_headers(UPLOAD_EXTRA_HEADERS)

        _LOGGER.debug(
            "Inkposter: uploading converted NTX (%d bytes, modelAlias=%s, orientation=%s)",
            len(ntx_bytes),
            model_alias,
            orientation,
        )

        resp = await session.post(url, data=_build_form(), headers=headers)

        if resp.status == 401:
            _LOGGER.debug("Got 401 from /item/upload-converted, refreshing token")
            await self._async_refresh_or_login()
            headers = self._auth_headers(UPLOAD_EXTRA_HEADERS)
            resp = await session.post(url, data=_build_form(), headers=headers)

        await _raise_for_status(resp)
        return await resp.json()

    async def async_show_image_on_frame(
        self, frame_uuid: str, item_id: str
    ) -> None:
        """Tell the cloud to display a converted item on a frame.

        POST /item/show-on-frame
        Body: {"frames": ["<frame-uuid>"], "items": ["<item-uuid>"]}
        """
        _LOGGER.debug(
            "Inkposter: showing item %s on frame %s", item_id, frame_uuid
        )
        await self._async_request(
            "POST",
            "/item/show-on-frame",
            json={"frames": [frame_uuid], "items": [item_id]},
            headers={"Content-Type": "application/json"},
        )

    async def async_upload_and_show(
        self,
        frame_uuid: str,
        image_bytes: bytes,
        *,
        model_alias: str,
        orientation: str | None = None,
        rotate: int = 0,
    ) -> dict[str, Any]:
        """Convert image to .ntx, upload to /item/upload-converted, and show on frame."""
        panel = resolve_panel_spec(model_alias)
        resolved_orientation = orientation or panel.default_orientation
        profile = await self.async_get_converter_profile(model_alias)

        ntx_bytes = await self._hass.async_add_executor_job(
            lambda: convert_image_to_ntx(
                image_bytes,
                model_alias,
                rotate=rotate,
                profile=profile,
            )
        )

        upload_resp = await self.async_upload_converted(
            ntx_bytes,
            model_alias=model_alias,
            orientation=resolved_orientation,
        )

        item_id = upload_resp.get("itemId")
        if item_id:
            await self.async_show_image_on_frame(frame_uuid, item_id)

        return {
            "itemId": item_id,
            "ntxSize": len(ntx_bytes),
            "modelAlias": model_alias,
            "orientation": resolved_orientation,
        }
