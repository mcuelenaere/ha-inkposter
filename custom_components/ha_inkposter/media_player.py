"""Media player entity for the Inkposter integration.

Supports:
- media_player.browse_media (HA Media Browser -> images)
- media_player.play_media (media-source:// URIs, http(s) URLs, or local files)
- Artwork preview via HA's media_player proxy (cached uploads & public cards)
"""

from __future__ import annotations

import logging
import os
from typing import Any

from homeassistant.components import media_source
from homeassistant.components.media_player import (
    BrowseMedia,
    MediaClass,
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.components.media_player.browse_media import (
    async_process_play_media_url,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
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

_CARD_THUMBNAIL_URL = "https://cdn.inkposter.com/thumbnails/item-card/{card_id}.jpg"


def _images_only_filter(item: BrowseMedia) -> bool:
    """Keep only image items when browsing media sources."""
    media_type = getattr(item, "media_content_type", None)
    if media_type == MediaType.IMAGE:
        return True
    return isinstance(media_type, str) and media_type.startswith("image/")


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
    _attr_supported_features = (
        MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.BROWSE_MEDIA
    )
    _attr_media_content_type = MediaType.IMAGE
    _attr_media_image_remotely_accessible = False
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
        self._card_thumb_cache: tuple[str, bytes] | None = None

    @property
    def device_info(self) -> DeviceInfo:
        return self._device_info

    @property
    def state(self) -> MediaPlayerState:
        if self.coordinator.data is None:
            return MediaPlayerState.OFF
        return MediaPlayerState.ON

    @property
    def available(self) -> bool:
        return self.coordinator.data is not None

    def _current_displayed_item(self) -> dict[str, Any]:
        """Return the currently displayed item metadata from coordinator data."""
        if not self.coordinator.data:
            return {}
        frame_status = self.coordinator.data.get("frame_status") or {}
        items = frame_status.get("displayedItems") or []
        if items and isinstance(items[0], dict):
            return items[0]
        img_status = self.coordinator.data.get("image_status") or {}
        item = img_status.get("item")
        if isinstance(item, dict):
            return item
        return {}

    @property
    def media_title(self) -> str | None:
        """Return the current image ID shown on the frame."""
        rd = self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id)
        item = self._current_displayed_item()
        if rd and rd.last_image_item_id and not item.get("cardId"):
            return rd.last_image_item_id
        return item.get("itemId") or (rd.last_image_item_id if rd else None)

    @property
    def media_image_url(self) -> str | None:
        """Return an image identifier so HA requests artwork via async_get_media_image."""
        rd = self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id)
        item = self._current_displayed_item()
        card_id = item.get("cardId")
        item_id = item.get("itemId")

        if rd and rd.last_image_preview is not None:
            if not item_id or item_id == rd.last_image_item_id or not card_id:
                key = rd.last_image_item_id or item_id or "uploaded"
                return f"inkposter://preview/{key}"

        if card_id:
            return _CARD_THUMBNAIL_URL.format(card_id=card_id)

        return None

    async def async_get_media_image(self) -> tuple[bytes | None, str | None]:
        """Return preview image bytes for the HA media_player proxy."""
        rd = self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id)
        item = self._current_displayed_item()
        card_id = item.get("cardId")
        item_id = item.get("itemId")

        if rd and rd.last_image_preview is not None:
            if not item_id or item_id == rd.last_image_item_id or not card_id:
                return (rd.last_image_preview, "image/jpeg")

        if card_id:
            if self._card_thumb_cache and self._card_thumb_cache[0] == card_id:
                return (self._card_thumb_cache[1], "image/jpeg")
            url = _CARD_THUMBNAIL_URL.format(card_id=card_id)
            session = async_get_clientsession(self.hass)
            try:
                async with session.get(url) as resp:
                    if resp.status == 200:
                        data = await resp.read()
                        self._card_thumb_cache = (card_id, data)
                        return (data, resp.content_type or "image/jpeg")
            except Exception:
                _LOGGER.debug("Failed to fetch card thumbnail %s", url, exc_info=True)

        return (None, None)

    async def async_browse_media(
        self,
        media_content_type: MediaType | str | None = None,
        media_content_id: str | None = None,
    ) -> BrowseMedia:
        """Browse Home Assistant media sources for images to send to the frame."""
        try:
            if media_content_id is None:
                return await media_source.async_browse_media(self.hass, None)
            return await media_source.async_browse_media(
                self.hass,
                media_content_id,
                content_filter=_images_only_filter,
            )
        except Exception as err:
            _LOGGER.warning("Media browsing unavailable: %s", err)
            return BrowseMedia(
                title="Media",
                media_class=MediaClass.DIRECTORY,
                media_content_type="directory",
                media_content_id="",
                can_play=False,
                can_expand=False,
                children=[],
            )

    async def async_play_media(
        self,
        media_type: MediaType | str,
        media_id: str,
        **kwargs: Any,
    ) -> None:
        """Convert and upload an image to the Inkposter cloud for display.

        media_id can be:
        - A Home Assistant media-source:// URI (from the Media Browser)
        - A local file path (e.g. /media/photo.jpg or /media/local/photo.jpg)
        - An http(s):// URL
        """
        if media_source.is_media_source_id(media_id):
            play_item = await media_source.async_resolve_media(
                self.hass, media_id, self.entity_id
            )
            media_id = async_process_play_media_url(self.hass, play_item.url)
            _LOGGER.debug("Resolved media source to URL: %s", media_id)

        image_bytes = await self._async_load_image(media_id)
        if image_bytes is None:
            raise HomeAssistantError(f"Could not load image from {media_id}")

        extra = kwargs.get("extra") or {}
        rotate = extra.get("rotate")
        await async_display_image(
            self.hass, self._entry, image_bytes, rotate=rotate
        )
        self.async_write_ha_state()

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

        candidates = [media_id]
        # Map HA media URL path "/media/local/..." to on-disk "/media/..."
        if media_id.startswith("/media/local/"):
            candidates.append("/media/" + media_id.removeprefix("/media/local/"))

        for path in candidates:
            if await self.hass.async_add_executor_job(os.path.exists, path):
                try:
                    return await self.hass.async_add_executor_job(
                        self._read_file, path
                    )
                except Exception as err:
                    _LOGGER.debug("Could not read file %s: %s", path, err)

        return None

    @staticmethod
    def _read_file(path: str) -> bytes:
        with open(path, "rb") as f:
            return f.read()
