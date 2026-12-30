# InkPoster Cloud API (reverse-engineered)

This document describes the InkPoster HTTP API (`api.inkposter.com`),
reverse-engineered from the Android APK and validated via Proxyman captures
and the ha-inkposter Home Assistant integration.

See also `BLE_PROTOCOL.md` for the Bluetooth protocol.

## Base URL

```
https://api.inkposter.com/api/v1/
```

## Client identification

Every request carries two headers that identify the client platform:

| Header              | Value       |
|---------------------|-------------|
| `x-client-id`      | `android`   |
| `x-header-clientid` | `android`  |

The iOS app uses `ios` for both. Each platform has its own signing secret.

## Request signing

Auth endpoints require `timestamp` and `signature` query parameters.

### Algorithm

```
clientId     = "android"
clientSecret = "t5L1zS3D5CAZOE66afhWy8oPVEkZaB5p"
timestamp    = current time in milliseconds since Unix epoch
message      = clientId + str(timestamp)        // e.g. "android1703001234567"
signature    = HMAC-SHA256(clientSecret, message) → lowercase hex (64 chars)
```

### Python example

```python
import hmac, hashlib, time

CLIENT_ID     = "android"
CLIENT_SECRET = "t5L1zS3D5CAZOE66afhWy8oPVEkZaB5p"

def generate_signature():
    ts  = int(time.time() * 1000)
    msg = f"{CLIENT_ID}{ts}"
    sig = hmac.new(CLIENT_SECRET.encode(), msg.encode(), hashlib.sha256).hexdigest()
    return ts, sig
```

The values are appended as query parameters:

```
POST /api/v1/auth/login?timestamp=1703001234567&signature=abc123…
```

## Common headers

All requests to `api.inkposter.com` include:

```
x-header-country:  US
x-header-language: en
x-client-id:       android
x-header-clientid: android
x-header-deviceid: <device-uuid>
Content-Type:      application/json        (for JSON bodies)
Authorization:     Bearer <accessToken>    (for authenticated endpoints)
```

## Authentication

### Endpoints that require signing

These endpoints need `timestamp` + `signature` query params:

- `POST /api/v1/auth/login`
- `POST /api/v1/auth/is-email-exists`
- `POST /api/v1/auth/registration`
- `POST /api/v1/auth/send-confirm-email`
- `POST /api/v1/auth/confirm-email`
- `POST /api/v1/auth/send-forgot-password`
- `POST /api/v1/auth/verify-forgot-password`

### Endpoints that do NOT require signing

- `POST /api/v1/auth/refresh-token` — Bearer token in `Authorization` header
- All non-auth endpoints — Bearer token only

### Login

```
POST /api/v1/auth/login?timestamp={ts}&signature={sig}
```

Request body:

```json
{
  "email": "user@example.com",
  "password": "…",
  "deviceId": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
}
```

Response (200):

```json
{
  "accessToken": "eyJ…",
  "refreshToken": "eyJ…",
  "expiresIn": 1772364318
}
```

> **Note:** `expiresIn` is a **Unix timestamp** (seconds since epoch), not a
> duration. Tokens expire ~14 days after issuance.

### Refresh

```
POST /api/v1/auth/refresh-token
Authorization: Bearer <accessToken>
```

Request body:

```json
{
  "deviceId": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
}
```

Response: same shape as login. Does **not** require request signing.

### Token lifecycle

- Tokens expire after ~14 days (`expiresIn` is a Unix timestamp).
- Refresh proactively before expiry (e.g. 1 hour before).
- On 401 from any API call: attempt refresh, then retry the request.
- If refresh itself fails: fall back to a fresh login.

### Device ID

The `deviceId` is a UUID that identifies the client installation. Generate a
random UUID v4 on first run and persist it alongside the tokens.

## API Endpoints

### User

#### GET /api/v1/user/profile

Returns user profile information.

```json
{
  "id": "b119c889-1881-431c-9ad3-18b7c737adcf",
  "name": "User Name",
  "email": "user@example.com",
  "language": "en",
  "updated": 1771186395068
}
```

#### GET /api/v1/user/frames?limit=100

Returns the list of frames registered to the user's account.

```json
{
  "frames": [
    {
      "id": "00000000-0000-0000-0000-000000000000",
      "frameName": "InkPoster 31.5\"",
      "serialNumber": "NX00000000000000W00000",
      "slideshowInterval": 60,
      "syncInterval": 3600,
      "orientation": "landscape",
      "modelId": "00000000-0000-0000-0000-000000000000",
      "modelName": "Affresco 31.5\"",
      "modelAlias": "spectra_31_5",
      "displayResolution": "2560x1440",
      "aspectRatio": "16:9",
      "screenSize": "31.5",
      "currentItem": {"itemId": "...", "private": true},
      "currentSlideshowId": null,
      "sharedKey": "<32-char-hex-string>",
      "sharedKeySequence": "ec",
      "numberOfImageDisplayed": 76,
      "slideshows": []
    }
  ],
  "totalCount": 1
}
```

**Important fields:**
- `sharedKey`: per-device BLE HMAC key (hex string, 16 bytes). Used for authenticating BLE commands.
- `sharedKeySequence`: key index (hex). Should match the `keySeq` byte from BLE status.
- `modelAlias`: maps to frame model (e.g. `spectra_31_5` → `Frame_31_5`).
- `displayResolution`: target resolution for image uploads (e.g. `2560x1440`).

### Frame status

#### GET /api/v1/frame/status

Returns status for all user frames. Response is an array of `{frame_uuid: status}` objects.

```json
[{
  "1c23ee16-...": {
    "isCharging": false,
    "syncInterval": 3600,
    "batteryCapacity": 68,
    "batteryVoltage": 4.17625,
    "storageFreeVolume": 62309248,
    "storageVolume": 62365696,
    "firmwareVersion": "W3150.1.1.706",
    "lastFirmwareCheck": 1771189636000,
    "displayedItems": [{"itemId": "...", "cardId": null, "private": true}],
    "wifiSignalStrength": 67,
    "timestamp": 1771189638289
  }
}]
```

#### GET /api/v1/frame/image-status

Returns image transfer progress for all user frames.

```json
[{
  "1c23ee16-...": {
    "item": {"itemId": "...", "cardId": null, "private": true},
    "attemptNo": 1,
    "progress": 100,
    "sentToEpd": 1,
    "error": 0,
    "timestamp": 1771187333244
  }
}]
```

#### GET /api/v1/frame/version-check

Returns firmware update availability for all user frames.

```json
[{
  "1c23ee16-...": {
    "newVersionAvailable": false,
    "version": "",
    "date": 1771189636000,
    "releaseNotes": "",
    "fwSize": 0,
    "timestamp": 1771189637233
  }
}]
```

### Frame actions

#### POST /api/v1/frame/actions

Send cloud-side commands to frames.

```json
{"frames": ["<frame-uuid>"], "actions": ["<ACTION_NAME>"]}
```

Known actions (from Proxyman captures):
- `REPORT_FRAME_STATUS` — request the device to report fresh status to the cloud
- `CHECK_FW_UPDATE` — trigger a firmware update check

Response (201):

```json
{"timestamp": 1771189610011, "statusCode": 200, "message": "Frames actions has been sent successfully!"}
```

### Image upload and display

> **Protocol change (December 2026):** As of ~17 December 2026, server-side
> conversion (`POST /api/v1/item/convert` and `POST /api/v1/item/is-converted`)
> returns **`410 Gone`** (`"This feature is no longer supported. Please update
> the InkPoster app to the latest version."`). Image conversion now happens
> client-side in the app, producing a `.ntx` file uploaded to
> `POST /api/v1/item/upload-converted`.

#### GET /api/v1/models/{modelAlias}/epaper-converter-profile

Returns the color adjustment and dithering profile for a frame model
(`spectra_13_3`, `sharp_28_5`, `spectra_31_5`, `1331`, `2851`, `3151`, `4050`, `4051`).

Response (200):

```json
{
  "dithering": 6,
  "adjustments": {
    "hue": 357,
    "saturation": 10,
    "brightness": -2,
    "contrast": 5,
    "gamma": 0.8
  },
  "useForPrivateImage": true
}
```

Dithering enum values:
- `0`: none
- `1`: Floyd-Steinberg
- `2`: Floyd-Steinberg (serpentine)
- `3`: Jarvis-Judice-Ninke
- `4`: Jarvis-Judice-Ninke (serpentine)
- `5`: Stucki
- `6`: Stucki (serpentine)

#### Client-side `.ntx` binary format

Reverse-engineered from InkPoster iOS/iPadOS v2.3.29 (`epaper_converter.c` / Netronix encoder):

1. Resize/crop the image to the panel's native dimensions:
   - `spectra_13_3` / `1331`: `1200x1600` (2 tiles of `600x1600`, `flip=false`)
   - `sharp_28_5` / `2851`: `2160x3060` (1 tile of `2160x3060`, `flip=true`)
   - `spectra_31_5` / `3151`: `2560x1440` → row-pair interleaved to `5120x720` (8 tiles of `800x720` with active widths `[800, 800, 800, 160, 800, 800, 800, 160]`, `flip=false`)
   - `sharp_40_5` / `4050` / `4051`: `3060x4320` (1 tile of `3060x4320`, `flip=true`)
2. Apply color adjustments and dither to the 6-color Spectra 6 palette:
   - Black `(0, 0, 8)` → nibble `0x0`
   - White `(239, 255, 255)` → nibble `0x1` (`0x7` on 40.5")
   - Yellow `(255, 215, 0)` → nibble `0x2`
   - Red `(134, 0, 0)` → nibble `0x3` (`0x4` on 40.5")
   - Green `(20, 93, 20)` → nibble `0x6` (`0x3` on 40.5")
   - Blue `(0, 28, 138)` → nibble `0x5` (`0x1` on 40.5")
3. For `spectra_31_5`, interleave pairs of rows horizontally (`5120x720`): even row `2*ry` at even columns, odd row `2*ry+1` at odd columns.
4. Pack 2 pixels per byte (high nibble first, low nibble second) into the tile buffer (initialized to `0xFF` so partial tiles pad with `0xFF`).
5. Compress with **LZMA1 alone** (`preset=6, dict_size=4096, lc=3, lp=0, pb=2`, props byte `0x5d`) and write the 64-bit little-endian uncompressed size at bytes `[5..13]`.
6. Encrypt **only the first 128 bytes** in-place with **AES-128-CBC** (no padding):
   - Key: `4e6574726f6e69782e496e6316084080` (`b"Netronix.Inc\x16\x08@\x80"`)
   - IV: `6e6f1f3ac2d174fac64390b682316208`

#### POST /api/v1/item/upload-converted

Upload a client-converted `.ntx` image. Uses multipart form data.

Form fields:
- `file`: `.ntx` binary (`filename="converted_image.ntx"`, `Content-Type: application/octet-stream`)
- `modelAlias`: frame model alias, e.g. `spectra_31_5` (`Content-Type: text/plain`)
- `orientation`: `landscape` or `portrait` (`Content-Type: text/plain`)
- `itemId`: client-generated UUID (`Content-Type: text/plain`)

Extra headers:
```
Upload-Draft-Interop-Version: 6
Upload-Complete: ?1
```

Response (200):

```json
{"itemId": "24c850dc-6199-4d03-b868-357aebd9b8a8"}
```

This endpoint is synchronous — no conversion polling is required.

#### POST /api/v1/item/show-on-frame

Tell the cloud to push a converted image to a frame for display.

Source: `FramesApi.smali` `@POST("item/show-on-frame")`, `ShowImagesOnFramesPro.smali` `@JsonProperty("frames")` + `@JsonProperty("items")`.

```json
{"frames": ["<frame-uuid>"], "items": ["<item-uuid>"]}
```

Response (201): `ok`

This is the critical step that actually causes the image to be displayed.
Without this call, the image is uploaded but never assigned to the frame.

### Complete image display flow

1. Fetch converter profile via `GET /models/{modelAlias}/epaper-converter-profile` (cached)
2. Resize/rotate, adjust colors, dither to 6-color palette, pack tiles, LZMA1-compress, and AES-128-CBC encrypt header → `converted_image.ntx`
3. `POST /item/upload-converted` — upload the `.ntx` payload → returns `itemId`
4. `POST /item/show-on-frame` — assign `itemId` to the frame
5. (Optional) Send BLE FETCH command (action=42) to trigger immediate display

## iOS client

The iOS app (`InkposterApp Version:2.3.29 OS:iPadOS-27.3 (iPad)`) uses:

- `x-client-id: ios` / `x-header-clientid: ios`
- A different (unknown) signing secret
- `User-Agent: InkposterApp Version:1.5.3 OS:iPadOS-26.2`

The iOS signing secret is embedded in the app binary and was not extracted.
The Android secret works correctly when using `x-client-id: android`.
