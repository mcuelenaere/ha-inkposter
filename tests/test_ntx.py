"""Unit tests for client-side Netronix (.ntx) image conversion."""

from __future__ import annotations

from io import BytesIO
import lzma
import pathlib
import struct
import sys
import types
import unittest

from PIL import Image

# Load const and ntx directly without importing homeassistant via __init__.py
_PKG_DIR = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / "ha_inkposter"
_pkg = types.ModuleType("ha_inkposter_pkg")
_pkg.__path__ = [str(_PKG_DIR)]
sys.modules["ha_inkposter_pkg"] = _pkg

import importlib  # noqa: E402

const = importlib.import_module("ha_inkposter_pkg.const")
ntx = importlib.import_module("ha_inkposter_pkg.ntx")


class TestNtxConverter(unittest.TestCase):
    """Tests for ntx.py encoding, decoding, and image preparation."""

    def test_panel_specs_unpacked_sizes(self) -> None:
        self.assertEqual(ntx.resolve_panel_spec("spectra_13_3").unpacked_size, 960_000)
        self.assertEqual(ntx.resolve_panel_spec("sharp_28_5").unpacked_size, 3_304_800)
        self.assertEqual(ntx.resolve_panel_spec("spectra_31_5").unpacked_size, 2_304_000)
        self.assertEqual(ntx.resolve_panel_spec("sharp_40_5").unpacked_size, 6_609_600)
        # New numeric model aliases map to the same specs
        self.assertEqual(ntx.resolve_panel_spec("3151").canonical_model, "Frame_31_5")
        self.assertEqual(ntx.resolve_panel_spec("1331").canonical_model, "Frame_13_3")
        self.assertEqual(ntx.resolve_panel_spec("2851").canonical_model, "Frame_28_5")
        self.assertEqual(ntx.resolve_panel_spec("4050").canonical_model, "Frame_40_5")
        self.assertEqual(ntx.resolve_panel_spec("4051").canonical_model, "Frame_40_5")

    def test_roundtrip_all_panels(self) -> None:
        """Encode and decode synthetic patterned images for every panel layout."""
        for alias in ("spectra_13_3", "sharp_28_5", "spectra_31_5", "sharp_40_5"):
            with self.subTest(alias=alias):
                panel = ntx.resolve_panel_spec(alias)
                w, h = panel.width, panel.height
                # Deterministic pattern varying across both X and Y so any flip,
                # interleave, or tile-offset bug fails immediately.
                row_patterns = [
                    bytes(((x // 37 + y // 29) % 6) for x in range(w))
                    for y in range(6)
                ]
                indices = b"".join(row_patterns[(y // 29) % 6] for y in range(h))

                encoded = ntx.encode_ntx_from_indices(indices, panel)
                self.assertGreater(len(encoded), const.NTX_ENCRYPT_LEN)

                # Verify decrypted LZMA header matches Netronix/epaper_converter.c exactly
                lzma_data = ntx._aes_128_cbc_decrypt_prefix(encoded)
                self.assertEqual(lzma_data[0], 0x5D)
                self.assertEqual(
                    struct.unpack_from("<I", lzma_data, 1)[0],
                    const.NTX_LZMA_DICT_SIZE,
                )
                self.assertEqual(
                    struct.unpack_from("<Q", lzma_data, 5)[0],
                    panel.unpacked_size,
                )

                # Verify Spectra 31.5 partial tiles are padded with 0xFF
                if alias == "spectra_31_5":
                    packed = lzma.decompress(lzma_data, format=lzma.FORMAT_ALONE)
                    tile_stride = (panel.tile_width * panel.tile_height) // 2
                    tile3_row0_pad = packed[3 * tile_stride + 80 : 3 * tile_stride + 400]
                    self.assertEqual(tile3_row0_pad, b"\xff" * 320)

                decoded = ntx.decode_ntx_to_indices(encoded, panel)
                self.assertEqual(decoded, indices)

    def test_convert_image_to_ntx_with_rotation(self) -> None:
        """Full JPEG -> .ntx pipeline with rotation and profile adjustments."""
        img = Image.new("RGB", (800, 450), color=(220, 40, 40))
        # Paint a distinct blue corner at top-left to verify 180° rotation moves it to bottom-right
        for y in range(100):
            for x in range(100):
                img.putpixel((x, y), (0, 28, 138))

        buf = BytesIO()
        img.save(buf, format="JPEG", quality=95)
        jpeg_bytes = buf.getvalue()

        profile = ntx.ConverterProfile.from_api(
            {
                "dithering": 6,
                "adjustments": {
                    "hue": 357,
                    "saturation": 10,
                    "brightness": -2,
                    "contrast": 5,
                    "gamma": 0.8,
                },
            }
        )

        ntx_bytes = ntx.convert_image_to_ntx(
            jpeg_bytes, "spectra_31_5", rotate=180, profile=profile
        )
        panel = ntx.resolve_panel_spec("spectra_31_5")
        decoded = ntx.decode_ntx_to_indices(ntx_bytes, panel)
        self.assertEqual(len(decoded), panel.width * panel.height)

        # After 180° rotation, top-left should be mostly red (idx 3) and bottom-right blue (idx 5)
        tl_idx = decoded[20 * panel.width + 20]
        br_idx = decoded[(panel.height - 20) * panel.width + (panel.width - 20)]
        self.assertEqual(tl_idx, 3)  # Red
        self.assertEqual(br_idx, 5)  # Blue


if __name__ == "__main__":
    unittest.main()
