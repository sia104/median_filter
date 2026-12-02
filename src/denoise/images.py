"""Decoding, size limits, encoding and display previews for uploaded images.

Supported images (spec Definitions): 8-bit PNG in L, LA, RGB or RGBA; 8-bit
JPEG in L or RGB; single-page greyscale TIFF at 8 or 16 bits, uncompressed or
losslessly compressed. Anything else raises `UnsupportedImageError`.

Every decoder reads the header first and refuses an image over `MAX_PIXELS`
with `ImageTooLargeError` before any pixel data is decoded. Pillow's
decompression-bomb guard runs only in `Image.open`, so the headers are read
with the format plugins directly: our limit answers first, and always the same
way, whatever the claimed size.
"""

import io
import struct
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal, NamedTuple

import numpy as np
import tifffile
from PIL import Image, ImageFile, JpegImagePlugin, PngImagePlugin, TiffImagePlugin

MAX_PIXELS = 40_000_000

SourceFormat = Literal["png", "jpeg", "tiff"]

SUPPORTED_FORMS = (
    "8-bit PNG (greyscale, greyscale with alpha, RGB or RGBA), "
    "8-bit JPEG (greyscale or RGB), "
    "or single-page greyscale TIFF at 8 or 16 bits"
)

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
JPEG_SIGNATURE = b"\xff\xd8\xff"
TIFF_SIGNATURES = (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+")  # classic, BigTIFF

PNG_MODES = {"L", "LA", "RGB", "RGBA"}
JPEG_MODES = {"L", "RGB"}
ALPHA_MODES = {"LA", "RGBA"}

# Lossless compressions that Pillow's libtiff decodes. JPEG-in-TIFF is lossy and
# so outside the supported forms.
TIFF_COMPRESSIONS = {
    tifffile.COMPRESSION.NONE,
    tifffile.COMPRESSION.LZW,
    tifffile.COMPRESSION.PACKBITS,
    tifffile.COMPRESSION.ADOBE_DEFLATE,
    tifffile.COMPRESSION.DEFLATE,
    tifffile.COMPRESSION.ZSTD,
    tifffile.COMPRESSION.LZMA,
}
TIFF_DTYPES = {8: np.dtype(np.uint8), 16: np.dtype(np.uint16)}


class ImageError(Exception):
    """Base class for an upload that cannot be processed."""


class UnsupportedImageError(ImageError):
    """The bytes are not a supported image (the API answers 415)."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"Unsupported image: {reason}. Upload {SUPPORTED_FORMS}.")


class ImageTooLargeError(ImageError):
    """The image has more than `MAX_PIXELS` pixels (the API answers 413)."""

    def __init__(self, width: int, height: int) -> None:
        super().__init__(
            f"Image is {width}x{height} = {width * height:,} pixels; "
            f"the limit is {MAX_PIXELS:,} pixels."
        )


@dataclass(frozen=True)
class DecodedImage:
    """Pixels as uint8/uint16, H×W or H×W×C, in native byte order."""

    pixels: np.ndarray
    format: SourceFormat
    has_alpha: bool


class Encoded(NamedTuple):
    data: bytes
    media_type: str
    extension: str


@dataclass(frozen=True)
class DisplayRange:
    """Stored values `low`..`high` are shown as 0..255 in a preview."""

    low: int
    high: int

    def __post_init__(self) -> None:
        if not 0 <= self.low < self.high:
            raise ValueError(
                f"display range needs 0 <= low < high, got {self.low}..{self.high}"
            )


EIGHT_BIT_RANGE = DisplayRange(0, 255)
SIXTEEN_BIT_RANGE = DisplayRange(0, 65535)


# --- decode --------------------------------------------------------------------


def decode(data: bytes) -> DecodedImage:
    """Decode a supported image, or raise `ImageTooLargeError`/`UnsupportedImageError`."""
    if data.startswith(PNG_SIGNATURE):
        return _decode_png(data)
    if data.startswith(JPEG_SIGNATURE):
        return _decode_jpeg(data)
    if data[:4] in TIFF_SIGNATURES:
        return _decode_tiff(data)
    raise UnsupportedImageError("not a PNG, JPEG or TIFF file")


@contextmanager
def _undecodable(kind: str) -> Iterator[None]:
    """Turn any decoder failure on untrusted bytes into `UnsupportedImageError`."""
    try:
        yield
    except ImageError:
        raise
    except Exception as error:  # decoders raise many types on malformed input
        raise UnsupportedImageError(f"the {kind} file could not be decoded") from error


def _check_size(width: int, height: int) -> None:
    if width * height > MAX_PIXELS:
        raise ImageTooLargeError(width, height)


def _decode_png(data: bytes) -> DecodedImage:
    # IHDR must be the first chunk; Pillow hides the bit depth (it reads 16-bit
    # RGB and 1/2/4-bit greyscale as 8-bit modes), so read it from the bytes.
    if len(data) < 33 or data[12:16] != b"IHDR":
        raise UnsupportedImageError("the PNG file has no image header")
    width, height, bit_depth = struct.unpack(">IIB", data[16:25])
    _check_size(width, height)
    if bit_depth != 8:
        raise UnsupportedImageError(f"the PNG has {bit_depth} bits per sample")
    with _undecodable("PNG"), PngImagePlugin.PngImageFile(io.BytesIO(data)) as image:
        if image.mode not in PNG_MODES:
            raise UnsupportedImageError(f"the PNG is in {image.mode} mode")
        if getattr(image, "n_frames", 1) != 1:
            raise UnsupportedImageError("the PNG is animated")
        return DecodedImage(_pixels(image), "png", image.mode in ALPHA_MODES)


def _decode_jpeg(data: bytes) -> DecodedImage:
    with _undecodable("JPEG"), JpegImagePlugin.JpegImageFile(io.BytesIO(data)) as image:
        _check_size(*image.size)
        if image.mode not in JPEG_MODES:
            raise UnsupportedImageError(f"the JPEG is in {image.mode} mode")
        return DecodedImage(_pixels(image), "jpeg", False)


def _decode_tiff(data: bytes) -> DecodedImage:
    # tifffile reads the header; Pillow decodes the pixels, because tifffile
    # needs the optional imagecodecs package for LZW and zstd.
    with _undecodable("TIFF"):
        with tifffile.TiffFile(io.BytesIO(data)) as tiff:
            page = tiff.pages.first
            _check_size(page.imagewidth, page.imagelength)
            dtype = _tiff_dtype(page, len(tiff.pages))
        with TiffImagePlugin.TiffImageFile(io.BytesIO(data)) as image:
            pixels = _pixels(image)
        if pixels.shape != (page.imagelength, page.imagewidth) or pixels.dtype != dtype:
            raise UnsupportedImageError("the TIFF pixel data does not match its header")
        return DecodedImage(pixels, "tiff", False)


def _tiff_dtype(page: tifffile.TiffPage, page_count: int) -> np.dtype:
    """The pixel dtype of a supported TIFF page, or raise why it is unsupported."""
    if page_count != 1:
        raise UnsupportedImageError(f"the TIFF has {page_count} pages")
    if page.samplesperpixel != 1 or page.imagedepth != 1:
        raise UnsupportedImageError("the TIFF is not greyscale")
    if page.photometric != tifffile.PHOTOMETRIC.MINISBLACK:
        raise UnsupportedImageError(f"the TIFF is {_name(page.photometric)}")
    if page.sampleformat != tifffile.SAMPLEFORMAT.UINT:
        raise UnsupportedImageError("the TIFF samples are not unsigned integers")
    if page.bitspersample not in TIFF_DTYPES:
        raise UnsupportedImageError(f"the TIFF has {page.bitspersample}-bit samples")
    if page.compression not in TIFF_COMPRESSIONS:
        raise UnsupportedImageError(
            f"the TIFF uses {_name(page.compression)} compression"
        )
    return TIFF_DTYPES[page.bitspersample]


def _name(tag_value: object) -> str:
    """A TIFF tag value's enum name, or the raw value when tifffile has no enum."""
    return str(getattr(tag_value, "name", tag_value))


def _pixels(image: ImageFile.ImageFile) -> np.ndarray:
    image.load()
    pixels = np.array(image)
    return pixels.astype(pixels.dtype.newbyteorder("="), copy=False)


# --- encode --------------------------------------------------------------------


def encode(decoded: DecodedImage, pixels: np.ndarray) -> Encoded:
    """Encode `pixels` (filtered from `decoded`) in the output format of its source.

    PNG and JPEG sources give PNG; TIFF sources give TIFF. Shape and dtype must
    match the source. The output holds no metadata, so equal pixels give equal
    bytes.
    """
    if pixels.shape != decoded.pixels.shape:
        raise ValueError(
            f"pixel shape {pixels.shape} differs from the source's "
            f"{decoded.pixels.shape}"
        )
    if pixels.dtype != decoded.pixels.dtype:
        raise ValueError(
            f"pixel dtype {pixels.dtype} differs from the source's "
            f"{decoded.pixels.dtype}"
        )
    if decoded.format == "tiff":
        buffer = io.BytesIO()
        tifffile.imwrite(
            buffer,
            pixels,
            photometric="minisblack",
            compression="zlib",
            predictor=True,
            metadata=None,
            software=None,
        )
        return Encoded(buffer.getvalue(), "image/tiff", ".tif")
    return Encoded(_png(pixels), "image/png", ".png")


def _png(pixels: np.ndarray) -> bytes:
    """An 8-bit PNG of H×W (L), H×W×2 (LA), H×W×3 (RGB) or H×W×4 (RGBA) pixels."""
    buffer = io.BytesIO()
    Image.fromarray(pixels).save(buffer, format="PNG", compress_level=6)
    return buffer.getvalue()


# --- previews --------------------------------------------------------------------


def display_range(decoded: DecodedImage) -> DisplayRange:
    """The mapping to use for previews of `decoded` and of every result filtered from it.

    8-bit images show their stored values. 16-bit images stretch the original's
    minimum..maximum to 0..255 (REQ-025); a constant 16-bit image has no spread
    to stretch, so it is shown on the full 16-bit range.
    """
    if decoded.pixels.dtype == np.uint8:
        return EIGHT_BIT_RANGE
    low, high = int(decoded.pixels.min()), int(decoded.pixels.max())
    return SIXTEEN_BIT_RANGE if low == high else DisplayRange(low, high)


def preview(pixels: np.ndarray, display: DisplayRange) -> bytes:
    """An 8-bit PNG of `pixels` at the same width and height, mapped by `display`.

    Values below `display.low` show as 0 and above `display.high` as 255.
    """
    if pixels.dtype == np.uint8 and display == EIGHT_BIT_RANGE:
        return _png(pixels)
    span = display.high - display.low
    values = pixels.astype(np.uint32)
    offset = np.clip(values, display.low, display.high) - display.low
    # Integer round-half-up; (offset * 255) stays below 2**32 for 16-bit input.
    shown = (offset * 255 + span // 2) // span
    return _png(shown.astype(np.uint8))
