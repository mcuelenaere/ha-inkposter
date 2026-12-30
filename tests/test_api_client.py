"""Unit tests for InkposterApiClient (new /item/upload-converted flow)."""

from __future__ import annotations

import asyncio
from io import BytesIO
import importlib
import pathlib
import sys
import types
import unittest

from PIL import Image


def _install_ha_stubs() -> None:
    """Install minimal Home Assistant & aiohttp stubs so api_client can be unit-tested."""
    ha = types.ModuleType("homeassistant")
    ha_core = types.ModuleType("homeassistant.core")
    ha_helpers = types.ModuleType("homeassistant.helpers")
    ha_aiohttp = types.ModuleType("homeassistant.helpers.aiohttp_client")
    ha_storage = types.ModuleType("homeassistant.helpers.storage")

    class HomeAssistant:
        pass

    class Store:
        def __init__(self, hass, version, key):
            self.data = None

        async def async_load(self):
            return self.data

        async def async_save(self, data):
            self.data = data

    ha_core.HomeAssistant = HomeAssistant
    ha_aiohttp.async_get_clientsession = lambda hass: hass.session
    ha_storage.Store = Store

    sys.modules["homeassistant"] = ha
    sys.modules["homeassistant.core"] = ha_core
    sys.modules["homeassistant.helpers"] = ha_helpers
    sys.modules["homeassistant.helpers.aiohttp_client"] = ha_aiohttp
    sys.modules["homeassistant.helpers.storage"] = ha_storage

    if "aiohttp" not in sys.modules:
        aiohttp_mod = types.ModuleType("aiohttp")

        class FakeFormData:
            def __init__(self) -> None:
                self.fields: list[dict] = []

            def add_field(self, name, value, *, filename=None, content_type=None):
                self.fields.append(
                    {
                        "name": name,
                        "value": value,
                        "filename": filename,
                        "content_type": content_type,
                    }
                )

        aiohttp_mod.FormData = FakeFormData
        sys.modules["aiohttp"] = aiohttp_mod


_install_ha_stubs()

_PKG_DIR = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / "ha_inkposter"
_pkg = types.ModuleType("ha_inkposter_api_pkg")
_pkg.__path__ = [str(_PKG_DIR)]
sys.modules["ha_inkposter_api_pkg"] = _pkg

api_client_mod = importlib.import_module("ha_inkposter_api_pkg.api_client")
ntx_mod = importlib.import_module("ha_inkposter_api_pkg.ntx")


class _FakeResponse:
    def __init__(self, status: int, body, *, content_type: str = "application/json", reason: str = "OK"):
        self.status = status
        self._body = body
        self.content_type = content_type
        self.reason = reason

    async def json(self):
        return self._body

    async def text(self):
        return str(self._body)

    async def read(self):
        return self._body if isinstance(self._body, bytes) else str(self._body).encode()


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict] = []

    async def post(self, url, *, params=None, json=None, data=None, headers=None):
        self.calls.append(
            {"method": "POST", "url": url, "params": params, "json": json, "data": data, "headers": headers}
        )
        return self._responses.pop(0)

    async def request(self, method, url, *, params=None, json=None, data=None, headers=None):
        self.calls.append(
            {"method": method, "url": url, "params": params, "json": json, "data": data, "headers": headers}
        )
        return self._responses.pop(0)


class _FakeHass:
    def __init__(self, session: _FakeSession) -> None:
        self.session = session

    def async_create_task(self, coro):
        return asyncio.create_task(coro)

    async def async_add_executor_job(self, func, *args):
        return func(*args)


class TestInkposterApiClient(unittest.TestCase):
    """Verify the updated InkposterApiClient cloud calls."""

    def test_upload_and_show_new_protocol(self) -> None:
        async def _run():
            session = _FakeSession(
                [
                    # 1. Login
                    _FakeResponse(
                        200,
                        {
                            "accessToken": "tok-1",
                            "refreshToken": "ref-1",
                            "expiresIn": 9999999999,
                        },
                    ),
                    # 2. GET /models/spectra_31_5/epaper-converter-profile
                    _FakeResponse(
                        200,
                        {
                            "dithering": 6,
                            "adjustments": {
                                "hue": 357,
                                "saturation": 10,
                                "brightness": -2,
                                "contrast": 5,
                                "gamma": 0.8,
                            },
                            "useForPrivateImage": True,
                        },
                    ),
                    # 3. POST /item/upload-converted
                    _FakeResponse(200, {"itemId": "server-item-uuid"}),
                    # 4. POST /item/show-on-frame
                    _FakeResponse(201, b"ok", content_type="text/html"),
                ]
            )
            hass = _FakeHass(session)
            client = api_client_mod.InkposterApiClient(
                hass, "user@example.com", "secret", "entry-1"
            )

            img = Image.new("RGB", (320, 180), color=(255, 255, 255))
            buf = BytesIO()
            img.save(buf, format="JPEG")

            result = await client.async_upload_and_show(
                "frame-uuid-1",
                buf.getvalue(),
                model_alias="spectra_31_5",
                orientation="landscape",
                rotate=0,
            )

            self.assertEqual(result["itemId"], "server-item-uuid")
            self.assertEqual(result["modelAlias"], "spectra_31_5")
            self.assertEqual(result["orientation"], "landscape")
            self.assertGreater(result["ntxSize"], 128)

            # Verify exact endpoint sequence
            urls = [(c["method"], c["url"]) for c in session.calls]
            self.assertEqual(
                urls,
                [
                    ("POST", "https://api.inkposter.com/api/v1/auth/login"),
                    ("GET", "https://api.inkposter.com/api/v1/models/spectra_31_5/epaper-converter-profile"),
                    ("POST", "https://api.inkposter.com/api/v1/item/upload-converted"),
                    ("POST", "https://api.inkposter.com/api/v1/item/show-on-frame"),
                ],
            )

            # Verify upload-converted multipart fields & headers
            upload_call = session.calls[2]
            self.assertEqual(upload_call["headers"]["Upload-Draft-Interop-Version"], "6")
            self.assertEqual(upload_call["headers"]["Upload-Complete"], "?1")
            fields = {f["name"]: f for f in upload_call["data"].fields}
            self.assertEqual(set(fields.keys()), {"file", "modelAlias", "orientation", "itemId"})
            self.assertEqual(fields["file"]["filename"], "converted_image.ntx")
            self.assertEqual(fields["file"]["content_type"], "application/octet-stream")
            self.assertEqual(fields["modelAlias"]["value"], "spectra_31_5")
            self.assertEqual(fields["orientation"]["value"], "landscape")

            # Verify uploaded binary is valid NTX
            panel = ntx_mod.resolve_panel_spec("spectra_31_5")
            decoded = ntx_mod.decode_ntx_to_indices(fields["file"]["value"], panel)
            self.assertEqual(len(decoded), panel.width * panel.height)

            # Verify show-on-frame body
            show_call = session.calls[3]
            self.assertEqual(
                show_call["json"],
                {"frames": ["frame-uuid-1"], "items": ["server-item-uuid"]},
            )

        asyncio.run(_run())

    def test_upload_converted_rebuilds_form_on_401_retry(self) -> None:
        async def _run():
            session = _FakeSession(
                [
                    # 1. Initial upload -> 401
                    _FakeResponse(401, {"message": "Unauthorized"}, reason="Unauthorized"),
                    # 2. Refresh -> 200
                    _FakeResponse(
                        200,
                        {
                            "accessToken": "tok-2",
                            "refreshToken": "ref-2",
                            "expiresIn": 9999999999,
                        },
                    ),
                    # 3. Retry upload -> 200
                    _FakeResponse(200, {"itemId": "retried-item-uuid"}),
                ]
            )
            hass = _FakeHass(session)
            client = api_client_mod.InkposterApiClient(
                hass, "user@example.com", "secret", "entry-2"
            )
            client._access_token = "tok-1"
            client._device_id = "dev-1"
            client._expires_at = 9999999999

            resp = await client.async_upload_converted(
                b"\x00" * 200, model_alias="spectra_31_5", orientation="landscape"
            )
            self.assertEqual(resp["itemId"], "retried-item-uuid")
            # Ensure a distinct FormData instance was built for the retry
            self.assertIsNot(session.calls[0]["data"], session.calls[2]["data"])
            self.assertEqual(session.calls[2]["headers"]["Authorization"], "Bearer tok-2")

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
