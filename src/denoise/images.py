"""Decoding, size limits, encoding and display previews for uploaded images.

Supported images (spec Definitions): 8-bit PNG in L, LA, RGB or RGBA; 8-bit
JPEG in L or RGB; single-page greyscale TIFF at 8 or 16 bits, uncompressed or
losslessly compressed. Anything else raises `UnsupportedImageError`.

Every decoder reads the structural headers first and refuses an image over
`MAX_PIXELS` with `ImageTooLargeError` before any pixel buffer is allocated.
The limit is checked on the sizes the decoder will allocate: PNG and JPEG
headers are walked here, every image or frame header is read (Pillow keeps the
last one), headers that disagree are unsupported, and Pillow's parsed size must
equal the checked one. TIFF is read and decoded by tifffile alone, so the
checked page and tile sizes are the allocated ones. Pillow's own
decompression-bomb guard runs only in `Image.open`, which is not used, so our
limit always answers the same way whatever the claimed size.
"""

import io
import struct
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal, NamedTuple

import numpy as np
import tifffile
from PIL import Image, ImageFile, JpegImagePlugin, PngImagePlugin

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

# Lossless compressions, decoded by tifffile with imagecodecs. JPEG-in-TIFF is
# lossy and so outside the supported forms.
TIFF_COMPRESSIONS = {
    tifffile.COMPRESSION.NONE,
    tifffile.COMPRESSION.LZW,
    tifffile.COMPRESSION.PACKBITS,
    tifffile.COMPRESSION.ADOBE_DEFLATE,
    tifffile.COMPRESSION.DEFLATE,
    tifffile.COMPRESSION.ZSTD,
    tifffile.COMPRESSION.LZMA,
}
TIFF_BITS = {8, 16}
TIFF_PHOTOMETRICS = {tifffile.PHOTOMETRIC.MINISBLACK, tifffile.PHOTOMETRIC.MINISWHITE}

# JPEG frame headers (SOF0-SOF15 less DHT, JPG and DAC) and the markers that
# carry no length field (TEM, RST0-7, SOI).
JPEG_FRAME_MARKERS = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}
# FF00 is a stuffed byte, not a segment: Pillow and libjpeg skip just those two bytes.
JPEG_STANDALONE_MARKERS = frozenset({0x00, 0x01, *range(0xD0, 0xD9)})
JPEG_SCAN_OR_END = frozenset({0xDA, 0xD9})
MPF_NUMBER_OF_IMAGES = 0xB001  # CIPA DC-007 multi-picture index tag


class ImageError(Exception):
    """Base class for an upload that cannot be processed."""


class UnsupportedImageError(ImageError):
    """The bytes are not a supported image (the API answers 415)."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"Unsupported image: {reason}. Upload {SUPPORTED_FORMS}.")


class ImageTooLargeError(ImageError):
    """The image, or a buffer its decoder would allocate, has more than
    `MAX_PIXELS` pixels (the API answers 413)."""

    def __init__(self, width: int, height: int, part: str = "Image") -> None:
        super().__init__(
            f"{part} is {width}x{height} = {width * height:,} pixels; "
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


def _check_size(width: int, height: int, part: str = "Image") -> None:
    if width * height > MAX_PIXELS:
        raise ImageTooLargeError(width, height, part)


def _check_parsed_size(image: ImageFile.ImageFile, size: tuple[int, int]) -> None:
    """Pillow must allocate the size that was checked against the limit."""
    if image.size != size:
        raise UnsupportedImageError(f"the {image.format} headers disagree on its size")


def _decode_png(data: bytes) -> DecodedImage:
    width, height = _png_size(data)
    with _undecodable("PNG"), PngImagePlugin.PngImageFile(io.BytesIO(data)) as image:
        _check_parsed_size(image, (width, height))
        if image.mode not in PNG_MODES:
            raise UnsupportedImageError(f"the PNG is in {image.mode} mode")
        if getattr(image, "n_frames", 1) != 1:
            raise UnsupportedImageError("the PNG is animated")
        return DecodedImage(_pixels(image), "png", image.mode in ALPHA_MODES)


def _png_size(data: bytes) -> tuple[int, int]:
    """The width and height of the PNG's only image header, within the limit.

    Walks the chunks before the image data. Pillow keeps the last IHDR it
    meets, so every IHDR is checked against the limit and more than one is
    unsupported. Pillow hides the bit depth (it reads 16-bit RGB and 1/2/4-bit
    greyscale as 8-bit modes), so it is read from the bytes too.
    """
    if data[12:16] != b"IHDR":
        raise UnsupportedImageError("the PNG file has no image header")
    headers = []
    offset = len(PNG_SIGNATURE)
    while offset + 8 <= len(data):
        length, kind = struct.unpack_from(">I4s", data, offset)
        if kind == b"IDAT":
            break
        if kind == b"IHDR":
            headers.append(data[offset + 8 : offset + 8 + length])
        offset += 12 + length
    sizes = [struct.unpack(">II", header[:8]) for header in headers if len(header) >= 8]
    for width, height in sizes:
        _check_size(width, height)
    if len(headers) != 1:
        raise UnsupportedImageError(f"the PNG has {len(headers)} image headers")
    if len(headers[0]) != 13:
        raise UnsupportedImageError("the PNG image header is malformed")
    bit_depth = headers[0][8]
    if bit_depth != 8:
        raise UnsupportedImageError(f"the PNG has {bit_depth} bits per sample")
    return sizes[0]


def _decode_jpeg(data: bytes) -> DecodedImage:
    width, height = _jpeg_size(data)
    with _undecodable("JPEG"), JpegImagePlugin.JpegImageFile(io.BytesIO(data)) as image:
        _check_parsed_size(image, (width, height))
        if image.mode not in JPEG_MODES:
            raise UnsupportedImageError(f"the JPEG is in {image.mode} mode")
        return DecodedImage(_pixels(image), "jpeg", False)


def _jpeg_size(data: bytes) -> tuple[int, int]:
    """The width and height of the JPEG's only frame header, within the limit.

    Walks the marker segments up to the first scan. Pillow keeps the last frame
    header it meets, so every one is checked against the limit and more than one
    is unsupported, as is a multi-picture (MPF) container of several images.
    Stray bytes between segments are skipped, as Pillow and libjpeg do.
    """
    frames: list[tuple[int, int]] = []
    images = 1
    offset = len(JPEG_SIGNATURE) - 1
    while (offset := data.find(b"\xff", offset)) != -1 and offset + 1 < len(data):
        marker = data[offset + 1]
        if marker == 0xFF:  # fill byte
            offset += 1
            continue
        if marker in JPEG_SCAN_OR_END:
            break
        if marker in JPEG_STANDALONE_MARKERS:
            offset += 2
            continue
        if offset + 4 > len(data):
            break
        (length,) = struct.unpack_from(">H", data, offset + 2)
        payload = data[offset + 4 : offset + 2 + length]
        if marker in JPEG_FRAME_MARKERS and len(payload) >= 5:
            height, width = struct.unpack_from(">HH", payload, 1)
            frames.append((width, height))
        elif marker == 0xE2 and payload.startswith(b"MPF\x00"):
            images = _mpf_image_count(payload[4:])
        offset += 2 + length
    for width, height in frames:
        _check_size(width, height)
    if len(frames) != 1:
        raise UnsupportedImageError(f"the JPEG has {len(frames)} frame headers")
    if images != 1:
        raise UnsupportedImageError("the JPEG is a multi-picture file")
    return frames[0]


def _mpf_image_count(index: bytes) -> int:
    """NumberOfImages from an MPF index (a TIFF-style IFD), or 0 if unreadable."""
    order = {b"II": "<", b"MM": ">"}.get(index[:2])
    if order is None or len(index) < 8:
        return 0
    (ifd,) = struct.unpack_from(order + "I", index, 4)
    if ifd + 2 > len(index):
        return 0
    (count,) = struct.unpack_from(order + "H", index, ifd)
    for entry in range(ifd + 2, min(ifd + 2 + 12 * count, len(index) - 11), 12):
        tag, _, _, value = struct.unpack_from(order + "HHII", index, entry)
        if tag == MPF_NUMBER_OF_IMAGES:
            return value
    return 0


def _decode_tiff(data: bytes) -> DecodedImage:
    # tifffile both reads the header and decodes, so the sizes checked here are
    # the ones it allocates: the page, and one tile at a time (maxworkers=1).
    # Strips are at most the page's size. Pixels stay in stored orientation.
    with _undecodable("TIFF"), tifffile.TiffFile(io.BytesIO(data)) as tiff:
        page = tiff.pages.first
        _check_size(page.imagewidth, page.imagelength)
        if page.is_tiled:
            tile_length = page.tilelength * page.tiledepth
            _check_size(page.tilewidth, tile_length, "TIFF tile")
        _check_tiff_form(page, len(tiff.pages))
        pixels = _native(page.asarray(maxworkers=1))
        if page.photometric == tifffile.PHOTOMETRIC.MINISWHITE:
            # tifffile returns stored values; white-is-zero stores max - v.
            pixels = pixels.dtype.type(np.iinfo(pixels.dtype).max) - pixels
        return DecodedImage(pixels, "tiff", False)


def _check_tiff_form(page: tifffile.TiffPage, page_count: int) -> None:
    """Raise why a TIFF page is not a supported form, if it is not."""
    if page_count != 1:
        raise UnsupportedImageError(f"the TIFF has {page_count} pages")
    if page.samplesperpixel != 1 or page.imagedepth != 1:
        raise UnsupportedImageError("the TIFF is not greyscale")
    if page.photometric not in TIFF_PHOTOMETRICS:
        raise UnsupportedImageError(f"the TIFF is {_name(page.photometric)}")
    if page.sampleformat != tifffile.SAMPLEFORMAT.UINT:
        raise UnsupportedImageError("the TIFF samples are not unsigned integers")
    if page.bitspersample not in TIFF_BITS:
        raise UnsupportedImageError(f"the TIFF has {page.bitspersample}-bit samples")
    if page.compression not in TIFF_COMPRESSIONS:
        raise UnsupportedImageError(
            f"the TIFF uses {_name(page.compression)} compression"
        )


def _name(tag_value: object) -> str:
    """A TIFF tag value's enum name, or the raw value when tifffile has no enum."""
    return str(getattr(tag_value, "name", tag_value))


def _pixels(image: ImageFile.ImageFile) -> np.ndarray:
    image.load()
    return _native(np.array(image))


def _native(pixels: np.ndarray) -> np.ndarray:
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
