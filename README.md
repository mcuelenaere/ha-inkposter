<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="custom_components/ha_inkposter/brand/dark_logo@2x.png">
    <source media="(prefers-color-scheme: light)" srcset="custom_components/ha_inkposter/brand/logo@2x.png">
    <img alt="Inkposter" src="custom_components/ha_inkposter/brand/logo@2x.png" width="320">
  </picture>
</p>

# ha-inkposter

Home Assistant custom integration for [Inkposter](https://inkposter.com) Spectra 6 / e-ink art frames.

## Features

- **Cloud API + Client-side `.ntx` Conversion**: Authenticates with your Inkposter account, fetches per-model color/dithering profiles, converts images locally (resize, rotate, color adjust, Spectra 6 dithering, tiling, LZMA1 compression, AES header encryption), uploads via `/api/v1/item/upload-converted`, and pushes them to your frame.
- **BLE Control (Optional)**: Discovers `InkP-*` frames (including via ESPHome Bluetooth proxies), reads local status, and sends HMAC-authenticated commands (`fetch`, `reboot`, `ghosting_cleaner`) — automatically waking the frame right after an upload.
- **Media Player**: Send images via `media_player.play_media` (URLs, local `/media` files, or `media-source://` items), browse images via Home Assistant's **Browse media** UI, and preview the displayed artwork in the media player card.
- **Sensors**: Battery, battery voltage, charging state, WiFi signal, firmware version, storage usage, current image, image transfer progress, firmware update availability, and BLE secure mode diagnostics.
- **Buttons**: Refresh status (cloud), check firmware update (cloud), fetch image (BLE), reboot (BLE), ghosting cleaner (BLE).
- **Per-frame Options**: Configurable clockwise image rotation (`0°`, `90°`, `180°`, `270°`) for frames mounted upside-down or rotated.

## Supported Models

| Model | API Alias(es) | Native Resolution |
|---|---|---|
| Inkposter 13.3" | `spectra_13_3`, `1331` | `1200×1600` (portrait) |
| Inkposter 28.5" | `sharp_28_5`, `2851` | `2160×3060` (portrait) |
| Inkposter 31.5" | `spectra_31_5`, `3151` | `2560×1440` (landscape) |
| Inkposter 40.5" | `sharp_40_5`, `4050`, `4051` | `3060×4320` (portrait) |

## Installation

### HACS (recommended)

1. Open **HACS** → **Integrations** → menu (`⋮`) → **Custom repositories**
2. Add `https://github.com/mcuelenaere/ha-inkposter` as an **Integration**
3. Search for **Inkposter** and install it
4. Restart Home Assistant

### Manual

1. Copy `custom_components/ha_inkposter` into your Home Assistant `/config/custom_components/` directory
2. Restart Home Assistant

## Setup

1. Go to **Settings** → **Devices & Services** → **Add Integration**
2. Search for **Inkposter** (or click **Configure** if your `InkP-*` frame was auto-discovered via Bluetooth)
3. Sign in with your Inkposter email and password
4. Select the frame to add
5. Optionally link the nearby BLE device for instant post-upload fetch and local commands
6. Click **Configure** on the integration entry if you need to set a default image rotation (e.g. `180°`)

## Usage

### Display an image via Media Player

Pick an image directly from the **Display** entity's **Browse media** button, or call `media_player.play_media`:

```yaml
action: media_player.play_media
target:
  entity_id: media_player.inkposter_display
data:
  media_content_type: image/jpeg
  media_content_id: /media/photos/artwork.jpg
  extra:
    rotate: 180 # optional per-call override
```

### Upload from URL

```yaml
action: ha_inkposter.upload_image_url
target:
  entity_id: media_player.inkposter_display
data:
  url: "https://example.com/image.jpg"
  rotate: 180 # optional per-call override (0, 90, 180, 270)
```

### Upload from Base64 data

```yaml
action: ha_inkposter.upload_image_data
target:
  entity_id: media_player.inkposter_display
data:
  image_data: "<base64-encoded image>"
```

### BLE & Cloud Actions

- `ha_inkposter.fetch` — tell the frame over BLE to immediately pull the queued image
- `ha_inkposter.reboot` — reboot the frame over BLE
- `ha_inkposter.ghosting_cleaner` — run the e-ink ghosting cleaner over BLE
- `ha_inkposter.refresh_status` — request a fresh cloud status report from the frame

## Protocol Documentation

Reverse-engineered protocol notes live under `docs/`:
- [Cloud API & `.ntx` binary format](docs/CLOUD_API.md)
- [BLE GATT protocol](docs/BLE_PROTOCOL.md)

## Development & Tests

```bash
python3 -m unittest discover -s tests -v
```
