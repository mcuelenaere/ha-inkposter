"""Media player entity for the Inkposter integration.

Supports media_player.play_media to convert images locally to .ntx, upload them
to the Inkposter cloud (/item/upload-converted), and display them on the frame.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.media_player import (
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import async_display_image
from .const import (
    CONF_FRAME_MODEL,
    CONF_FRAME_NAME,
    CONF_FRAME_UUID,
    CONF_SERIAL_NUMBER,
    DOMAIN,
)
from .coordinator import InkposterCloudCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Inkposter media player."""
    runtime_data = hass.data[DOMAIN][entry.entry_id]
    coordinator: InkposterCloudCoordinator = runtime_data.cloud_coordinator

    frame_uuid = entry.data[CONF_FRAME_UUID]
    frame_name = entry.data.get(CONF_FRAME_NAME, "Inkposter")
    serial_number = entry.data.get(CONF_SERIAL_NUMBER, "")
    frame_model = entry.data.get(CONF_FRAME_MODEL, "")

    device_info = DeviceInfo(
        identifiers={(DOMAIN, frame_uuid)},
        name=frame_name,
        manufacturer="Inkposter",
        model=frame_model,
        serial_number=serial_number or None,
    )

    async_add_entities(
        [
            InkposterMediaPlayer(
                coordinator=coordinator,
                device_info=device_info,
                entry=entry,
                frame_uuid=frame_uuid,
            )
        ],
        update_before_add=False,
    )


class InkposterMediaPlayer(
    CoordinatorEntity[InkposterCloudCoordinator], MediaPlayerEntity
):
    """Media player entity for an Inkposter frame."""

    _attr_has_entity_name = True
    _attr_name = "Display"
    _attr_device_class = MediaPlayerDeviceClass.RECEIVER
    _attr_supported_features = MediaPlayerEntityFeature.PLAY_MEDIA
    _attr_media_content_type = MediaType.IMAGE
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: InkposterCloudCoordinator,
        device_info: DeviceInfo,
        entry: ConfigEntry,
        frame_uuid: str,
    ) -> None:
        super().__init__(coordinator)
        self._device_info = device_info
        self._entry = entry
        self._frame_uuid = frame_uuid
        self._attr_unique_id = f"{frame_uuid}_media_player"

    @property
    def device_info(self) -> DeviceInfo:
        return self._device_info

    @property
    def state(self) -> MediaPlayerState:
        if self.coordinator.data is None:
            return MediaPlayerState.OFF
        return MediaPlayerState.IDLE

    @property
    def available(self) -> bool:
        return self.coordinator.data is not None

    async def async_play_media(
        self,
        media_type: MediaType | str,
        media_id: str,
        **kwargs: Any,
    ) -> None:
        """Convert and upload an image to the Inkposter cloud for display.

        media_id can be:
        - A local file path (e.g. /media/local/photo.jpg)
        - A URL (downloaded via HA's shared aiohttp session)
        """
        image_bytes = await self._async_load_image(media_id)
        if image_bytes is None:
            _LOGGER.error("Could not load image from %s", media_id)
            return

        extra = kwargs.get("extra") or {}
        rotate = extra.get("rotate")
        await async_display_image(
            self.hass, self._entry, image_bytes, rotate=rotate
        )

    async def _async_load_image(self, media_id: str) -> bytes | None:
        """Load image bytes from a file path or URL."""
        if media_id.startswith(("http://", "https://")):
            session = async_get_clientsession(self.hass)
            async with session.get(media_id) as resp:
                if resp.status == 200:
                    return await resp.read()
                _LOGGER.error(
                    "Failed to download image from %s: HTTP %s",
                    media_id,
                    resp.status,
                )
            return None

        try:
            return await self.hass.async_add_executor_job(
                self._read_file, media_id
            )
        except Exception as err:
            _LOGGER.debug("Could not read file %s: %s", media_id, err)
            return None

    @staticmethod
    def _read_file(path: str) -> bytes:
        with open(path, "rb") as f:
            return f.read()
