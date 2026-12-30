"""The Inkposter integration."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, TypeAlias

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
import homeassistant.helpers.config_validation as cv

from .const import (
    BLE_ACTION_FETCH,
    CONF_BLE_ADDRESS,
    CONF_FRAME_MODEL,
    CONF_FRAME_UUID,
    CONF_MODEL_ALIAS,
    CONF_ORIENTATION,
    CONF_ROTATE,
    CONF_SHARED_KEY,
    DOMAIN,
)
from .ntx import resolve_model_alias

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.BUTTON,
    Platform.MEDIA_PLAYER,
]

InkposterConfigEntry: TypeAlias = ConfigEntry


@dataclass
class RuntimeData:
    """Runtime data for the Inkposter integration."""

    api_client: Any = None
    cloud_coordinator: Any = None
    ble_coordinator: Any = None
    device_info: dict[str, Any] | None = None
    last_image_item_id: str | None = None
    last_image_preview: bytes | None = None


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the Inkposter component."""
    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: InkposterConfigEntry
) -> bool:
    """Set up Inkposter from a config entry."""
    from .api_client import InkposterApiClient
    from .const import CONF_EMAIL, CONF_PASSWORD
    from .coordinator import InkposterCloudCoordinator

    email = entry.data[CONF_EMAIL]
    password = entry.data[CONF_PASSWORD]
    frame_uuid = entry.data[CONF_FRAME_UUID]
    shared_key = entry.data.get(CONF_SHARED_KEY)
    ble_address = entry.data.get(CONF_BLE_ADDRESS)

    api_client = InkposterApiClient(
        hass=hass,
        email=email,
        password=password,
        entry_id=entry.entry_id,
    )

    await api_client.async_ensure_token()

    cloud_coordinator = InkposterCloudCoordinator(
        hass=hass,
        api_client=api_client,
        frame_uuid=frame_uuid,
        entry_id=entry.entry_id,
    )

    runtime_data = RuntimeData(
        api_client=api_client,
        cloud_coordinator=cloud_coordinator,
    )
    entry.runtime_data = runtime_data  # type: ignore[attr-defined]

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = runtime_data

    # Load cached data from disk first.
    await cloud_coordinator.async_load_cached_data()
    await _async_load_cached_preview(hass, entry.entry_id, runtime_data)

    # Fetch initial data (non-fatal if device is offline).
    await cloud_coordinator.async_config_entry_first_refresh()

    # Set up optional BLE coordinator.
    if ble_address:
        try:
            from .coordinator import InkposterBleCoordinator

            ble_coordinator = InkposterBleCoordinator(
                hass=hass,
                address=ble_address,
                shared_key=shared_key,
            )
            runtime_data.ble_coordinator = ble_coordinator
        except Exception:
            _LOGGER.debug(
                "Could not set up BLE coordinator for %s", ble_address
            )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Start the BLE coordinator AFTER platforms have subscribed.
    if runtime_data.ble_coordinator is not None:
        entry.async_on_unload(runtime_data.ble_coordinator.async_start())

    # Register services (idempotent).
    _async_register_services(hass)

    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: InkposterConfigEntry
) -> bool:
    """Unload an Inkposter config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return unload_ok


async def async_trigger_ble_fetch(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Send BLE FETCH to the device to trigger immediate image pull (non-fatal)."""
    ble_address = entry.data.get(CONF_BLE_ADDRESS)
    shared_key = entry.data.get(CONF_SHARED_KEY)
    if not ble_address:
        return
    try:
        from homeassistant.components import bluetooth
        from .ble import async_send_command

        ble_device = bluetooth.async_ble_device_from_address(
            hass, ble_address, connectable=True
        )
        if ble_device is None:
            _LOGGER.debug(
                "BLE device %s not reachable for post-upload fetch", ble_address
            )
            return
        await async_send_command(
            ble_device, action=BLE_ACTION_FETCH, skey_hex=shared_key
        )
    except Exception:
        _LOGGER.debug("BLE FETCH after upload failed (non-fatal)", exc_info=True)


_PREVIEW_STORAGE_VERSION = 1
_PREVIEW_STORAGE_PREFIX = f"{DOMAIN}.preview"


async def _async_load_cached_preview(
    hass: HomeAssistant, entry_id: str, rd: RuntimeData
) -> None:
    """Restore the last uploaded image preview from disk."""
    import base64
    from homeassistant.helpers.storage import Store

    store: Store[dict[str, Any]] = Store(
        hass, _PREVIEW_STORAGE_VERSION, f"{_PREVIEW_STORAGE_PREFIX}.{entry_id}"
    )
    saved = await store.async_load()
    if saved and saved.get("preview_b64"):
        try:
            rd.last_image_item_id = saved.get("item_id")
            rd.last_image_preview = base64.b64decode(saved["preview_b64"])
        except Exception:
            _LOGGER.debug("Failed to decode cached preview", exc_info=True)


async def _async_save_cached_preview(
    hass: HomeAssistant, entry_id: str, item_id: str | None, preview: bytes
) -> None:
    """Persist the last uploaded image preview to disk."""
    import base64
    from homeassistant.helpers.storage import Store

    store: Store[dict[str, Any]] = Store(
        hass, _PREVIEW_STORAGE_VERSION, f"{_PREVIEW_STORAGE_PREFIX}.{entry_id}"
    )
    await store.async_save(
        {
            "item_id": item_id,
            "preview_b64": base64.b64encode(preview).decode("ascii"),
        }
    )


def _make_preview_jpeg(image_bytes: bytes, max_dim: int = 800) -> bytes | None:
    """Build a right-side-up JPEG thumbnail for the HA media_player card."""
    try:
        from io import BytesIO
        from PIL import Image, ImageOps

        img = Image.open(BytesIO(image_bytes))
        img = ImageOps.exif_transpose(img)
        if img.mode != "RGB":
            img = img.convert("RGB")
        img.thumbnail((max_dim, max_dim), Image.LANCZOS)
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=85)
        return buf.getvalue()
    except Exception:
        _LOGGER.debug("Failed to generate preview JPEG", exc_info=True)
        return None


async def async_display_image(
    hass: HomeAssistant,
    entry: ConfigEntry,
    image_bytes: bytes,
    *,
    rotate: int | None = None,
) -> dict[str, Any]:
    """Convert an image to .ntx, upload to cloud, show on frame, and trigger BLE fetch."""
    rd: RuntimeData = hass.data[DOMAIN][entry.entry_id]
    frame_uuid = entry.data[CONF_FRAME_UUID]
    model_alias = resolve_model_alias(
        model_alias=entry.data.get(CONF_MODEL_ALIAS),
        frame_model=entry.data.get(CONF_FRAME_MODEL),
    )
    orientation = entry.data.get(CONF_ORIENTATION) or None
    effective_rotate = (
        int(rotate)
        if rotate is not None
        else int(entry.options.get(CONF_ROTATE, entry.data.get(CONF_ROTATE, 0)))
    )

    _LOGGER.info(
        "Converting and uploading image (%d bytes) to Inkposter frame %s (alias=%s, rotate=%d)",
        len(image_bytes),
        frame_uuid,
        model_alias,
        effective_rotate,
    )

    result = await rd.api_client.async_upload_and_show(
        frame_uuid,
        image_bytes,
        model_alias=model_alias,
        orientation=orientation,
        rotate=effective_rotate,
    )

    # Cache a lightweight preview so the HA media_player card shows the artwork
    # immediately (and across restarts).
    preview = await hass.async_add_executor_job(_make_preview_jpeg, image_bytes)
    if preview is not None:
        rd.last_image_item_id = result.get("itemId")
        rd.last_image_preview = preview
        hass.async_create_task(
            _async_save_cached_preview(
                hass, entry.entry_id, rd.last_image_item_id, preview
            )
        )
        if rd.cloud_coordinator:
            rd.cloud_coordinator.async_update_listeners()

    await async_trigger_ble_fetch(hass, entry)
    if rd.cloud_coordinator:
        await rd.cloud_coordinator.async_request_refresh()

    return result


def _async_register_services(hass: HomeAssistant) -> None:
    """Register integration services (idempotent -- safe to call multiple times)."""
    import base64

    from homeassistant.helpers.aiohttp_client import async_get_clientsession
    import voluptuous as vol

    from .const import CLOUD_ACTION_REPORT_STATUS

    if hass.services.has_service(DOMAIN, "upload_image_url"):
        return  # Already registered.

    async def _resolve_entry(call) -> ConfigEntry:
        """Find the config entry for the targeted service call."""
        for entry_id, rd in hass.data.get(DOMAIN, {}).items():
            if hasattr(rd, "api_client") and rd.api_client is not None:
                entry = hass.config_entries.async_get_entry(entry_id)
                if entry is not None:
                    return entry
        raise ValueError("No configured Inkposter integration found")

    async def _handle_upload_image_url(call) -> None:
        url = call.data["url"]
        rotate = call.data.get("rotate")
        entry = await _resolve_entry(call)

        session = async_get_clientsession(hass)
        async with session.get(url) as resp:
            resp.raise_for_status()
            image_bytes = await resp.read()

        await async_display_image(hass, entry, image_bytes, rotate=rotate)

    async def _handle_upload_image_data(call) -> None:
        b64_data = call.data["image_data"]
        rotate = call.data.get("rotate")
        entry = await _resolve_entry(call)
        image_bytes = base64.b64decode(b64_data)

        await async_display_image(hass, entry, image_bytes, rotate=rotate)

    async def _handle_ble_action(call, action: int) -> None:
        from homeassistant.components import bluetooth
        from .ble import async_send_command

        for eid in hass.data.get(DOMAIN, {}):
            entry = hass.config_entries.async_get_entry(eid)
            if not entry:
                continue
            ble_address = entry.data.get(CONF_BLE_ADDRESS)
            shared_key = entry.data.get(CONF_SHARED_KEY)
            if not ble_address:
                continue
            ble_device = bluetooth.async_ble_device_from_address(
                hass, ble_address, connectable=True
            )
            if ble_device is None:
                _LOGGER.warning("BLE device %s not reachable", ble_address)
                continue
            await async_send_command(
                ble_device, action=action, skey_hex=shared_key
            )
            break

    async def _handle_fetch(call) -> None:
        await _handle_ble_action(call, BLE_ACTION_FETCH)

    async def _handle_reboot(call) -> None:
        from .const import BLE_ACTION_REBOOT

        await _handle_ble_action(call, BLE_ACTION_REBOOT)

    async def _handle_ghosting_cleaner(call) -> None:
        from .const import BLE_ACTION_GHOSTING_CLEANER

        await _handle_ble_action(call, BLE_ACTION_GHOSTING_CLEANER)

    async def _handle_refresh_status(call) -> None:
        for eid in hass.data.get(DOMAIN, {}):
            entry = hass.config_entries.async_get_entry(eid)
            if not entry:
                continue
            rd = hass.data[DOMAIN][eid]
            frame_uuid = entry.data.get(CONF_FRAME_UUID)
            if frame_uuid and rd.api_client:
                await rd.api_client.async_send_action(
                    [frame_uuid], [CLOUD_ACTION_REPORT_STATUS]
                )
                if rd.cloud_coordinator:
                    await rd.cloud_coordinator.async_request_refresh()
            break

    rotate_validator = vol.In([0, 90, 180, 270])

    hass.services.async_register(
        DOMAIN,
        "upload_image_url",
        _handle_upload_image_url,
        schema=vol.Schema(
            {
                vol.Required("url"): str,
                vol.Optional("rotate"): vol.All(vol.Coerce(int), rotate_validator),
            },
            extra=vol.ALLOW_EXTRA,
        ),
    )
    hass.services.async_register(
        DOMAIN,
        "upload_image_data",
        _handle_upload_image_data,
        schema=vol.Schema(
            {
                vol.Required("image_data"): str,
                vol.Optional("rotate"): vol.All(vol.Coerce(int), rotate_validator),
            },
            extra=vol.ALLOW_EXTRA,
        ),
    )
    hass.services.async_register(DOMAIN, "fetch", _handle_fetch)
    hass.services.async_register(DOMAIN, "reboot", _handle_reboot)
    hass.services.async_register(DOMAIN, "ghosting_cleaner", _handle_ghosting_cleaner)
    hass.services.async_register(DOMAIN, "refresh_status", _handle_refresh_status)
