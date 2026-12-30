"""Client-side image converter for the Inkposter Netronix (.ntx) format.

Reverse-engineered from the InkPoster iOS/iPadOS app (v2.3.29) after the
cloud API deprecated server-side conversion (POST /api/v1/item/convert -> 410)
in favor of client-side conversion + POST /api/v1/item/upload-converted.

Binary .ntx layout:
1. Image is resized/cropped (with optional rotation) to exact panel dimensions.
2. Optional color adjustments (from /models/{alias}/epaper-converter-profile)
   and Floyd-Steinberg dithering to the 6-color Spectra 6 palette are applied.
3. For Spectra 31.5" (2560x1440), pairs of rows are interleaved horizontally
   into 5120x720: even row y -> even columns, odd row y+1 -> odd columns.
4. Pixels are mapped to 4-bit color codes and packed 2 pixels per byte
   (high nibble first) into panel tiles, with unused tile columns padded
   with 0xFF and vertical flip applied where required by the panel.
5. The packed tile buffer is compressed with LZMA1 (alone format, dict_size=4096,
   lc=3, lp=0, pb=2) with the 64-bit little-endian uncompressed size written at
   bytes [5..13].
6. The first 128 bytes of the LZMA1 stream are encrypted in-place with
   AES-128-CBC (no padding) using the Netronix key and IV.
"""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import lzma
import struct
from typing import Any

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image, ImageEnhance, ImageOps

from .const import (
    MODEL_ALIAS_MAP,
    MODEL_TO_ALIAS,
    NTX_AES_IV,
    NTX_AES_KEY,
    NTX_ENCRYPT_LEN,
    NTX_LZMA_DICT_SIZE,
    SPECTRA6_PALETTE_RGB,
)


@dataclass(frozen=True)
class PanelSpec:
    """Hardware tile layout and color mapping for an Inkposter e-paper panel."""

    canonical_model: str
    default_alias: str
    width: int
    height: int
    tile_width: int
    tile_height: int
    tile_widths: tuple[int, ...]
    interleave_rows: bool
    flip_vertical: bool
    # Maps palette index (0=Black, 1=White, 2=Yellow, 3=Red, 4=Green, 5=Blue)
    # to the 4-bit hardware nibble written into the .ntx tile buffer.
    palette_to_nibble: tuple[int, int, int, int, int, int]
    default_orientation: str

    @property
    def unpacked_size(self) -> int:
        """Total byte length of the packed 4bpp tile buffer before LZMA."""
        return (len(self.tile_widths) * self.tile_width * self.tile_height) // 2


# Standard 6-color Spectra 6 nibble codes:
#   Black=0x00, White=0x01, Yellow=0x02, Red=0x03, Green=0x06, Blue=0x05
_SPECTRA6_NIBBLES: tuple[int, int, int, int, int, int] = (0, 1, 2, 3, 6, 5)

# 40.5" panel nibble codes:
#   Black=0x00, White=0x07, Yellow=0x02, Red=0x04, Green=0x03, Blue=0x01
_PANEL_40_5_NIBBLES: tuple[int, int, int, int, int, int] = (0, 7, 2, 4, 3, 1)


PANEL_SPECS: dict[str, PanelSpec] = {
    "Frame_13_3": PanelSpec(
        canonical_model="Frame_13_3",
        default_alias="spectra_13_3",
        width=1200,
        height=1600,
        tile_width=600,
        tile_height=1600,
        tile_widths=(600, 600),
        interleave_rows=False,
        flip_vertical=False,
        palette_to_nibble=_SPECTRA6_NIBBLES,
        default_orientation="portrait",
    ),
    "Frame_28_5": PanelSpec(
        canonical_model="Frame_28_5",
        default_alias="sharp_28_5",
        width=2160,
        height=3060,
        tile_width=2160,
        tile_height=3060,
        tile_widths=(2160,),
        interleave_rows=False,
        flip_vertical=True,
        palette_to_nibble=_SPECTRA6_NIBBLES,
        default_orientation="portrait",
    ),
    "Frame_31_5": PanelSpec(
        canonical_model="Frame_31_5",
        default_alias="spectra_31_5",
        width=2560,
        height=1440,
        tile_width=800,
        tile_height=720,
        tile_widths=(800, 800, 800, 160, 800, 800, 800, 160),
        interleave_rows=True,
        flip_vertical=False,
        palette_to_nibble=_SPECTRA6_NIBBLES,
        default_orientation="landscape",
    ),
    "Frame_40_5": PanelSpec(
        canonical_model="Frame_40_5",
        default_alias="sharp_40_5",
        width=3060,
        height=4320,
        tile_width=3060,
        tile_height=4320,
        tile_widths=(3060,),
        interleave_rows=False,
        flip_vertical=True,
        palette_to_nibble=_PANEL_40_5_NIBBLES,
        default_orientation="portrait",
    ),
}


@dataclass(frozen=True)
class ConverterProfile:
    """Color adjustment profile from GET /models/{alias}/epaper-converter-profile."""

    dithering: int = 6
    hue: float = 0.0
    saturation: float = 0.0
    brightness: float = 0.0
    contrast: float = 0.0
    gamma: float = 1.0

    @classmethod
    def from_api(cls, payload: dict[str, Any] | None) -> ConverterProfile:
        """Build a profile from an API JSON dict."""
        if not payload:
            return cls()
        adj = payload.get("adjustments") or {}
        return cls(
            dithering=int(payload.get("dithering", 6)),
            hue=float(adj.get("hue", 0.0)),
            saturation=float(adj.get("saturation", 0.0)),
            brightness=float(adj.get("brightness", 0.0)),
            contrast=float(adj.get("contrast", 0.0)),
            gamma=float(adj.get("gamma", 1.0)),
        )


# Default server-observed profiles used as fallback when offline.
DEFAULT_PROFILES: dict[str, ConverterProfile] = {
    "Frame_13_3": ConverterProfile(
        dithering=6, hue=0, saturation=6, brightness=-2, contrast=5, gamma=0.8
    ),
    "Frame_28_5": ConverterProfile(
        dithering=6, hue=0, saturation=0, brightness=-5, contrast=0, gamma=0.8
    ),
    "Frame_31_5": ConverterProfile(
        dithering=6, hue=357, saturation=10, brightness=-2, contrast=5, gamma=0.8
    ),
    "Frame_40_5": ConverterProfile(
        dithering=6, hue=0, saturation=0, brightness=-2, contrast=0, gamma=0.8
    ),
}


def resolve_panel_spec(model_or_alias: str) -> PanelSpec:
    """Resolve a canonical model key or API modelAlias to its PanelSpec."""
    key = (model_or_alias or "").strip()
    if key in PANEL_SPECS:
        return PANEL_SPECS[key]
    canonical = MODEL_ALIAS_MAP.get(key)
    if canonical and canonical in PANEL_SPECS:
        return PANEL_SPECS[canonical]
    raise ValueError(f"Unsupported Inkposter model/alias: {model_or_alias!r}")


def resolve_model_alias(
    model_alias: str | None = None,
    frame_model: str | None = None,
) -> str:
    """Return a valid cloud API modelAlias from config entry fields."""
    if model_alias:
        return model_alias
    if frame_model and frame_model in MODEL_TO_ALIAS:
        return MODEL_TO_ALIAS[frame_model]
    if frame_model and frame_model in MODEL_ALIAS_MAP:
        return frame_model
    return "spectra_31_5"


def _build_palette_image() -> Image.Image:
    """Create a 256-entry Pillow 'P' palette image containing the 6 Spectra 6 colors."""
    pal_img = Image.new("P", (1, 1))
    flat: list[int] = []
    for r, g, b in SPECTRA6_PALETTE_RGB:
        flat.extend((r, g, b))
    # Pad remaining 250 entries with black so Pillow quantize only uses 0..5.
    # Duplicate the 6 entries rather than zeros so Pillow doesn't accidentally
    # pick unused index >= 6 for dark pixels.
    while len(flat) < 256 * 3:
        r, g, b = SPECTRA6_PALETTE_RGB[0]
        flat.extend((r, g, b))
    pal_img.putpalette(flat[: 256 * 3])
    return pal_img


_PALETTE_IMAGE = _build_palette_image()


def prepare_image(
    image_bytes: bytes,
    panel: PanelSpec,
    rotate: int = 0,
) -> Image.Image:
    """Load, orient, optionally rotate, and cover-fit resize an image to panel size."""
    img = Image.open(BytesIO(image_bytes))
    img = ImageOps.exif_transpose(img)
    if img.mode != "RGB":
        img = img.convert("RGB")

    rotate = int(rotate) % 360
    if rotate not in (0, 90, 180, 270):
        raise ValueError(f"Unsupported rotation angle {rotate}; expected 0, 90, 180, or 270")
    if rotate:
        # PIL.Image.rotate rotates counter-clockwise; negate for clockwise degrees.
        img = img.rotate(-rotate, expand=True)

    target_w, target_h = panel.width, panel.height
    src_ratio = img.width / img.height
    tgt_ratio = target_w / target_h
    if src_ratio > tgt_ratio:
        new_h = target_h
        new_w = max(target_w, int(round(target_h * src_ratio)))
    else:
        new_w = target_w
        new_h = max(target_h, int(round(target_w / src_ratio)))

    if (img.width, img.height) != (new_w, new_h):
        img = img.resize((new_w, new_h), Image.LANCZOS)

    left = (new_w - target_w) // 2
    top = (new_h - target_h) // 2
    return img.crop((left, top, left + target_w, top + target_h))


def apply_adjustments(img: Image.Image, profile: ConverterProfile) -> Image.Image:
    """Apply e-paper converter profile color adjustments to an RGB image."""
    out = img

    # Gamma correction (values < 1 brighten midtones for e-paper reflectivity)
    if profile.gamma and abs(profile.gamma - 1.0) > 1e-4:
        gamma = max(0.1, profile.gamma)
        lut = [
            min(255, max(0, int(round(((i / 255.0) ** gamma) * 255.0))))
            for i in range(256)
        ]
        out = out.point(lut * 3)

    # Brightness (-100..100 -> factor 1 + brightness/100)
    if abs(profile.brightness) > 1e-4:
        factor = max(0.0, 1.0 + profile.brightness / 100.0)
        out = ImageEnhance.Brightness(out).enhance(factor)

    # Contrast (-50..100 -> factor 1 + contrast/50, matching epaper_converter.c)
    if abs(profile.contrast) > 1e-4:
        factor = max(0.0, 1.0 + profile.contrast / 50.0)
        out = ImageEnhance.Contrast(out).enhance(factor)

    # Saturation (-100..100 -> factor 1 + saturation/100)
    if abs(profile.saturation) > 1e-4:
        factor = max(0.0, 1.0 + profile.saturation / 100.0)
        out = ImageEnhance.Color(out).enhance(factor)

    # Hue shift in degrees (0..360)
    hue_deg = profile.hue % 360.0
    if abs(hue_deg) > 1e-4:
        shift = int(round((hue_deg / 360.0) * 256.0)) % 256
        if shift:
            h, s, v = out.convert("HSV").split()
            h_lut = [(i + shift) & 0xFF for i in range(256)]
            out = Image.merge("HSV", (h.point(h_lut), s, v)).convert("RGB")

    return out


def dither_to_indices(img: Image.Image, dithering: int = 6) -> bytes:
    """Dither an RGB image to Spectra 6 palette indices (0..5)."""
    dither_mode = (
        Image.Dither.NONE if dithering == 0 else Image.Dither.FLOYDSTEINBERG
    )
    quantized = img.quantize(palette=_PALETTE_IMAGE, dither=dither_mode)
    # Clamp any unexpected index >= 6 back to 0 (Black).
    raw = quantized.tobytes()
    clamp_table = bytes(i if i < 6 else 0 for i in range(256))
    return raw.translate(clamp_table)


def _aes_128_cbc_encrypt_prefix(data: bytes) -> bytes:
    """Encrypt the first NTX_ENCRYPT_LEN (128) bytes with AES-128-CBC (no padding)."""
    if len(data) < NTX_ENCRYPT_LEN:
        raise ValueError(
            f"Compressed NTX payload too short ({len(data)} bytes < {NTX_ENCRYPT_LEN})"
        )
    cipher = Cipher(algorithms.AES(NTX_AES_KEY), modes.CBC(NTX_AES_IV))
    encryptor = cipher.encryptor()
    enc_head = encryptor.update(data[:NTX_ENCRYPT_LEN]) + encryptor.finalize()
    return enc_head + data[NTX_ENCRYPT_LEN:]


def _aes_128_cbc_decrypt_prefix(data: bytes) -> bytes:
    """Decrypt the first NTX_ENCRYPT_LEN (128) bytes with AES-128-CBC (no padding)."""
    if len(data) < NTX_ENCRYPT_LEN:
        raise ValueError(
            f"Encrypted NTX payload too short ({len(data)} bytes < {NTX_ENCRYPT_LEN})"
        )
    cipher = Cipher(algorithms.AES(NTX_AES_KEY), modes.CBC(NTX_AES_IV))
    decryptor = cipher.decryptor()
    dec_head = decryptor.update(data[:NTX_ENCRYPT_LEN]) + decryptor.finalize()
    return dec_head + data[NTX_ENCRYPT_LEN:]


def pack_indices_to_tiles(indices: bytes, panel: PanelSpec) -> bytes:
    """Pack palette index bytes (0..5, size W*H) into the 4bpp NTX tile buffer."""
    w, h = panel.width, panel.height
    expected = w * h
    if len(indices) != expected:
        raise ValueError(f"Expected {expected} pixel indices, got {len(indices)}")

    # Build fast byte translation tables for low and high 4-bit nibbles.
    lo_tbl = bytearray(256)
    hi_tbl = bytearray(256)
    for idx, nib in enumerate(panel.palette_to_nibble):
        lo_tbl[idx] = nib & 0x0F
        hi_tbl[idx] = (nib & 0x0F) << 4
    lo_table = bytes(lo_tbl)
    hi_table = bytes(hi_tbl)

    tile_row_bytes = panel.tile_width // 2
    tile_stride = (panel.tile_width * panel.tile_height) // 2
    out = bytearray(b"\xff") * panel.unpacked_size

    if panel.interleave_rows:
        # Each pair of rows (2*ry, 2*ry+1) interleaves horizontally:
        # pixel 2*x = row[2*ry, x] (high nibble), pixel 2*x+1 = row[2*ry+1, x] (low nibble).
        # Thus packed byte x in the interleaved row is (hi[even_row[x]] | lo[odd_row[x]]).
        rows_out = panel.tile_height
        packed_row_len = w  # (2 * w) pixels / 2 pixels-per-byte = w bytes
        for ry in range(rows_out):
            src_ry = (rows_out - 1 - ry) if panel.flip_vertical else ry
            even_start = (2 * src_ry) * w
            odd_start = even_start + w
            hi_bytes = indices[even_start : even_start + w].translate(hi_table)
            lo_bytes = indices[odd_start : odd_start + w].translate(lo_table)
            packed_row = (
                int.from_bytes(hi_bytes, "big") | int.from_bytes(lo_bytes, "big")
            ).to_bytes(packed_row_len, "big")

            src_byte_off = 0
            for t_idx, tw in enumerate(panel.tile_widths):
                tw_bytes = tw // 2
                dst_off = t_idx * tile_stride + ry * tile_row_bytes
                out[dst_off : dst_off + tw_bytes] = packed_row[
                    src_byte_off : src_byte_off + tw_bytes
                ]
                src_byte_off += tw_bytes
    else:
        rows_out = panel.tile_height
        packed_row_len = w // 2
        for ry in range(rows_out):
            src_ry = (rows_out - 1 - ry) if panel.flip_vertical else ry
            row_start = src_ry * w
            row = indices[row_start : row_start + w]
            hi_bytes = row[0::2].translate(hi_table)
            lo_bytes = row[1::2].translate(lo_table)
            packed_row = (
                int.from_bytes(hi_bytes, "big") | int.from_bytes(lo_bytes, "big")
            ).to_bytes(packed_row_len, "big")

            src_byte_off = 0
            for t_idx, tw in enumerate(panel.tile_widths):
                tw_bytes = tw // 2
                dst_off = t_idx * tile_stride + ry * tile_row_bytes
                out[dst_off : dst_off + tw_bytes] = packed_row[
                    src_byte_off : src_byte_off + tw_bytes
                ]
                src_byte_off += tw_bytes

    return bytes(out)


def encode_ntx_from_indices(indices: bytes, panel: PanelSpec) -> bytes:
    """Pack palette indices into tiles, LZMA1-compress, and AES-encrypt header."""
    packed = pack_indices_to_tiles(indices, panel)

    # Compress with LZMA1 alone format matching epaper_converter.c:
    # preset=6, dict_size=4096, lc=3, lp=0, pb=2 (props byte = 0x5d).
    lzma_data = bytearray(
        lzma.compress(
            packed,
            format=lzma.FORMAT_ALONE,
            filters=[
                {
                    "id": lzma.FILTER_LZMA1,
                    "preset": 6,
                    "dict_size": NTX_LZMA_DICT_SIZE,
                    "lc": 3,
                    "lp": 0,
                    "pb": 2,
                }
            ],
        )
    )
    # Write explicit 64-bit little-endian uncompressed size at bytes [5..13].
    struct.pack_into("<Q", lzma_data, 5, len(packed))

    return _aes_128_cbc_encrypt_prefix(bytes(lzma_data))


def decode_ntx_to_indices(ntx_bytes: bytes, panel: PanelSpec) -> bytes:
    """Decode an .ntx file back into palette indices (0..5, size W*H).

    Primarily useful for testing and round-trip verification.
    """
    lzma_data = _aes_128_cbc_decrypt_prefix(ntx_bytes)
    packed = lzma.decompress(lzma_data, format=lzma.FORMAT_ALONE)
    if len(packed) != panel.unpacked_size:
        raise ValueError(
            f"Unexpected decompressed NTX size: {len(packed)} != {panel.unpacked_size}"
        )

    nibble_to_idx = {nib: idx for idx, nib in enumerate(panel.palette_to_nibble)}
    w, h = panel.width, panel.height
    tile_row_bytes = panel.tile_width // 2
    tile_stride = (panel.tile_width * panel.tile_height) // 2
    out = bytearray(w * h)

    if panel.interleave_rows:
        rows_out = panel.tile_height
        for ry in range(rows_out):
            dst_ry = (rows_out - 1 - ry) if panel.flip_vertical else ry
            even_base = (2 * dst_ry) * w
            odd_base = even_base + w
            x = 0
            for t_idx, tw in enumerate(panel.tile_widths):
                tw_bytes = tw // 2
                base = t_idx * tile_stride + ry * tile_row_bytes
                for b in packed[base : base + tw_bytes]:
                    out[even_base + x] = nibble_to_idx.get((b >> 4) & 0x0F, 0)
                    out[odd_base + x] = nibble_to_idx.get(b & 0x0F, 0)
                    x += 1
    else:
        rows_out = panel.tile_height
        for ry in range(rows_out):
            dst_ry = (rows_out - 1 - ry) if panel.flip_vertical else ry
            row_base = dst_ry * w
            x = 0
            for t_idx, tw in enumerate(panel.tile_widths):
                tw_bytes = tw // 2
                base = t_idx * tile_stride + ry * tile_row_bytes
                for b in packed[base : base + tw_bytes]:
                    out[row_base + x] = nibble_to_idx.get((b >> 4) & 0x0F, 0)
                    out[row_base + x + 1] = nibble_to_idx.get(b & 0x0F, 0)
                    x += 2

    return bytes(out)


def convert_image_to_ntx(
    image_bytes: bytes,
    model_or_alias: str,
    *,
    rotate: int = 0,
    profile: ConverterProfile | None = None,
) -> bytes:
    """Convert raw JPEG/PNG/WebP image bytes into an Inkposter .ntx payload."""
    panel = resolve_panel_spec(model_or_alias)
    active_profile = profile or DEFAULT_PROFILES.get(
        panel.canonical_model, ConverterProfile()
    )
    img = prepare_image(image_bytes, panel, rotate=rotate)
    img = apply_adjustments(img, active_profile)
    indices = dither_to_indices(img, dithering=active_profile.dithering)
    return encode_ntx_from_indices(indices, panel)
