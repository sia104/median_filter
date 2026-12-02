"""Tests for decoding, size limits, encoding and display previews.

Images are built in memory. Where Pillow cannot write a form (16-bit RGB PNG,
4-bit PNG, header-only files) the test builds the bytes by hand, so the
expectation does not depend on the decoder under test.
"""

import io
import struct
import zlib

import numpy as np
import pytest
import tifffile
from PIL import Image, ImageFile

from denoise import filters, images
from denoise.images import (
    MAX_PIXELS,
    DecodedImage,
    DisplayRange,
    ImageTooLargeError,
    UnsupportedImageError,
    decode,
    display_range,
    encode,
    preview,
)

RNG = np.random.default_rng(20261201)


def random_pixels(shape, dtype=np.uint8):
    return RNG.integers(0, np.iinfo(dtype).max, size=shape, dtype=dtype, endpoint=True)


def pillow_bytes(pixels_or_image, image_format, **options):
    image = (
        pixels_or_image
        if isinstance(pixels_or_image, Image.Image)
        else Image.fromarray(pixels_or_image)
    )
    buffer = io.BytesIO()
    image.save(buffer, format=image_format, **options)
    return buffer.getvalue()


def tiff_bytes(pixels, **options):
    buffer = io.BytesIO()
    tifffile.imwrite(buffer, pixels, **options)
    return buffer.getvalue()


def png_chunk(kind, payload):
    crc = zlib.crc32(kind + payload)
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)


def handmade_png(width, height, bit_depth, colour_type, rows=None):
    """A PNG from first principles; `rows=None` leaves out the pixel data."""
    header = struct.pack(">IIBBBBB", width, height, bit_depth, colour_type, 0, 0, 0)
    chunks = png_chunk(b"IHDR", header)
    if rows is not None:
        scanlines = b"".join(b"\x00" + row for row in rows)  # filter type 0
        chunks += png_chunk(b"IDAT", zlib.compress(scanlines))
    return b"\x89PNG\r\n\x1a\n" + chunks + png_chunk(b"IEND", b"")


def header_only_tiff(shape, dtype):
    """A TIFF whose header claims `shape` but whose pixel data is cut off."""
    buffer = io.BytesIO()
    tifffile.imwrite(buffer, shape=shape, dtype=dtype, metadata=None)
    return buffer.getvalue()[:400]


def patch_tiff_tag(data, tag, value):
    """Rewrite one SHORT or LONG tag in the first IFD of a classic little-endian TIFF."""
    data = bytearray(data)
    assert data[:4] == b"II*\x00"
    (ifd,) = struct.unpack_from("<I", data, 4)
    (count,) = struct.unpack_from("<H", data, ifd)
    for entry in range(ifd + 2, ifd + 2 + 12 * count, 12):
        code, kind = struct.unpack_from("<HH", data, entry)
        if code == tag:
            struct.pack_into("<H" if kind == 3 else "<I", data, entry + 8, value)
            return bytes(data)
    raise AssertionError(f"tag {tag} is not in the first IFD")


@pytest.fixture
def pixel_loads(monkeypatch):
    """Record, and refuse, every start of pixel decoding by Pillow or tifffile.

    Pillow allocates the raster in `load_prepare`; tifffile in `TiffPage.asarray`.
    """
    started = []

    def refuse(decoder):
        def start(*args, **kwargs):
            started.append(decoder)
            raise AssertionError(f"{decoder} started decoding pixels")

        return start

    monkeypatch.setattr(ImageFile.ImageFile, "load_prepare", refuse("Pillow"))
    monkeypatch.setattr(tifffile.TiffPage, "asarray", refuse("tifffile"))
    return started


def png_header(data):
    """(bit depth, colour type, chunk types) read straight from PNG bytes."""
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    kinds, offset = [], 8
    while offset < len(data):
        (length,) = struct.unpack(">I", data[offset : offset + 4])
        kinds.append(data[offset + 4 : offset + 8])
        offset += 12 + length
    return data[24], data[25], kinds


# --- decode: supported forms (REQ-006, REQ-010, REQ-012) ---------------------


@pytest.mark.parametrize(
    ("shape", "has_alpha"),
    [((13, 17), False), ((13, 17, 2), True), ((13, 17, 3), False), ((13, 17, 4), True)],
)
def test_decode_png_keeps_pixels_and_reports_alpha(shape, has_alpha):
    pixels = random_pixels(shape)

    decoded = decode(pillow_bytes(pixels, "PNG"))

    assert decoded.format == "png"
    assert decoded.has_alpha is has_alpha
    assert decoded.pixels.dtype == np.uint8
    np.testing.assert_array_equal(decoded.pixels, pixels)


@pytest.mark.parametrize("shape", [(13, 17), (13, 17, 3)])
def test_decode_jpeg_greyscale_and_rgb(shape):
    pixels = np.full(shape, 100, dtype=np.uint8)

    decoded = decode(pillow_bytes(pixels, "JPEG", quality=95))

    assert decoded.format == "jpeg"
    assert decoded.has_alpha is False
    assert decoded.pixels.shape == shape
    assert decoded.pixels.dtype == np.uint8
    assert np.abs(decoded.pixels.astype(int) - 100).max() <= 2  # lossy codec


@pytest.mark.parametrize("dtype", [np.uint8, np.uint16])
@pytest.mark.parametrize(
    "compression", ["raw", "tiff_lzw", "packbits", "tiff_adobe_deflate", "zstd", "lzma"]
)
def test_decode_greyscale_tiff_with_lossless_compression(dtype, compression):
    pixels = random_pixels((11, 19), dtype)

    decoded = decode(pillow_bytes(pixels, "TIFF", compression=compression))

    assert decoded.format == "tiff"
    assert decoded.has_alpha is False
    assert decoded.pixels.dtype == dtype
    np.testing.assert_array_equal(decoded.pixels, pixels)


@pytest.mark.parametrize("compression", [None, "zlib", "lzw"])
@pytest.mark.parametrize("dtype", [np.uint8, np.uint16])
@pytest.mark.parametrize("bigtiff", [False, True], ids=["classic", "bigtiff"])
@pytest.mark.parametrize("byteorder", ["<", ">"])
def test_decode_tiff_in_either_container_and_byte_order(
    byteorder, bigtiff, dtype, compression
):
    pixels = random_pixels((9, 14), dtype)
    if dtype == np.uint16:
        pixels[0, 0] = 0x0102  # asymmetric bytes catch an unswapped read
    data = tiff_bytes(
        pixels,
        byteorder=byteorder,
        bigtiff=bigtiff,
        compression=compression,
        predictor=compression is not None,
    )

    decoded = decode(data)

    assert decoded.pixels.dtype == np.dtype(dtype)
    assert decoded.pixels.dtype.isnative
    np.testing.assert_array_equal(decoded.pixels, pixels)


def test_tiff_is_decoded_in_stored_orientation():
    # Orientation 6 asks viewers to rotate 90 degrees; the stored rows and columns
    # are the image's width and height (REQ-006), so pixels stay where stored.
    stored = np.arange(15, dtype=np.uint8).reshape(3, 5)
    data = tiff_bytes(stored, extratags=[(274, 3, 1, 6, True)])

    decoded = decode(data)

    np.testing.assert_array_equal(decoded.pixels, stored)


@pytest.mark.parametrize("dtype", [np.uint8, np.uint16])
def test_min_is_white_tiff_becomes_ordinary_greyscale(dtype):
    # White-is-zero stores max - v for grey level v. Steps of 100 between 1000 and
    # 26,500 are one preview grey level each, as in the 16-bit preview test below.
    peak = np.iinfo(dtype).max
    steps = np.array([[0, 1, 2, 127], [128, 254, 255, 0]])
    grey = (steps if dtype == np.uint8 else 1000 + 100 * steps).astype(dtype)
    stored = (peak - grey.astype(np.int64)).astype(dtype)
    data = tiff_bytes(stored, photometric="miniswhite", compression="lzw")

    decoded = decode(data)
    shown = preview_pixels(preview(decoded.pixels, display_range(decoded)), grey.shape)
    result = encode(decoded, decoded.pixels)

    assert decoded.pixels.dtype == np.dtype(dtype)
    np.testing.assert_array_equal(decoded.pixels, grey)
    np.testing.assert_array_equal(shown, steps)
    with tifffile.TiffFile(io.BytesIO(result.data)) as tiff:
        assert tiff.pages[0].photometric == tifffile.PHOTOMETRIC.MINISBLACK
        np.testing.assert_array_equal(tiff.pages[0].asarray(), grey)


# --- decode: unsupported forms (REQ-019) --------------------------------------


def multi_page_tiff():
    buffer = io.BytesIO()
    with tifffile.TiffWriter(buffer) as writer:
        writer.write(np.zeros((6, 8), dtype=np.uint16))
        writer.write(np.zeros((6, 8), dtype=np.uint16))
    return buffer.getvalue()


def eight_bit_palette_image():
    # 256 colours, so the PNG is stored at 8 bits and only its mode is unsupported.
    image = Image.new("P", (16, 16))
    image.putpalette(bytes(range(256)) * 3)
    image.putdata(range(256))
    return image


def animated_png():
    frames = [Image.new("L", (8, 6), value) for value in (0, 255)]
    return pillow_bytes(frames[0], "PNG", save_all=True, append_images=frames[1:])


def two_frame_mpo():
    """A real multi-picture JPEG container: two frames, written by Pillow."""
    frames = [Image.new("RGB", (8, 6), colour) for colour in ("red", "blue")]
    return pillow_bytes(frames[0], "MPO", save_all=True, append_images=frames[1:])


UNSUPPORTED = {
    "multi-page TIFF": multi_page_tiff,
    "RGB TIFF": lambda: tiff_bytes(np.zeros((6, 8, 3), dtype=np.uint8)),
    "signed 16-bit TIFF": lambda: tiff_bytes(np.zeros((6, 8), dtype=np.int16)),
    "32-bit TIFF": lambda: tiff_bytes(np.zeros((6, 8), dtype=np.uint32)),
    "float TIFF": lambda: tiff_bytes(np.zeros((6, 8), dtype=np.float32)),
    "two-frame MPO": two_frame_mpo,
    "palette TIFF": lambda: pillow_bytes(Image.new("P", (8, 6)), "TIFF"),
    "1-bit TIFF": lambda: pillow_bytes(Image.new("1", (8, 6)), "TIFF"),
    "JPEG-compressed TIFF": lambda: pillow_bytes(
        Image.new("L", (8, 6)), "TIFF", compression="tiff_jpeg"
    ),
    "16-bit greyscale PNG": lambda: pillow_bytes(np.zeros((6, 8), np.uint16), "PNG"),
    "16-bit RGB PNG": lambda: handmade_png(2, 1, 16, 2, [bytes(12)]),
    "4-bit greyscale PNG": lambda: handmade_png(4, 1, 4, 0, [b"\x12\x34"]),
    "1-bit PNG": lambda: pillow_bytes(Image.new("1", (8, 6)), "PNG"),
    "8-bit palette PNG": lambda: pillow_bytes(eight_bit_palette_image(), "PNG"),
    "animated PNG": animated_png,
    "CMYK JPEG": lambda: pillow_bytes(Image.new("CMYK", (8, 6)), "JPEG"),
    "GIF": lambda: pillow_bytes(Image.new("L", (8, 6)), "GIF"),
    "BMP": lambda: pillow_bytes(Image.new("RGB", (8, 6)), "BMP"),
    "WebP": lambda: pillow_bytes(Image.new("RGB", (8, 6)), "WEBP"),
    "truncated PNG": lambda: pillow_bytes(random_pixels((40, 40)), "PNG")[:100],
    "garbage": lambda: b"invalid PNG payload",
    "empty file": lambda: b"",
}


@pytest.mark.parametrize("kind", UNSUPPORTED)
def test_decode_rejects_unsupported_images(kind):
    with pytest.raises(UnsupportedImageError):
        decode(UNSUPPORTED[kind]())


def test_unsupported_message_lists_the_supported_forms():
    with pytest.raises(UnsupportedImageError, match="single-page greyscale TIFF"):
        decode(b"garbage")


# --- decode: pixel limit (REQ-021) --------------------------------------------


def jpeg_claiming(width, height):
    """A real JPEG whose frame header is patched to claim another size."""
    data = bytearray(pillow_bytes(Image.new("L", (8, 8)), "JPEG"))
    sof = data.index(b"\xff\xc0")
    data[sof + 5 : sof + 9] = struct.pack(">HH", height, width)
    return bytes(data)


def png_with_two_headers(first, second):
    """An 8-bit greyscale PNG whose IHDR chunk is repeated with other values.

    `first` and `second` are (width, height, bit depth); Pillow keeps the last.
    """
    data = handmade_png(*first[:2], first[2], 0, [b"\x00" * first[0]] * first[1])
    header = struct.pack(">IIBBBBB", *second[:2], second[2], 0, 0, 0, 0)
    ihdr_end = 8 + 25
    return data[:ihdr_end] + png_chunk(b"IHDR", header) + data[ihdr_end:]


def jpeg_with_two_frames(first, second):
    """A real JPEG with its frame header repeated; each claims a (width, height)."""
    data = pillow_bytes(Image.new("L", (8, 8), 90), "JPEG")
    sof = data.index(b"\xff\xc0")
    (length,) = struct.unpack(">H", data[sof + 2 : sof + 4])
    segment = data[sof : sof + 2 + length]

    def claiming(width, height):
        return segment[:5] + struct.pack(">HH", height, width) + segment[9:]

    end = sof + 2 + length
    return data[:sof] + claiming(*first) + claiming(*second) + data[end:]


def jpeg_with_frame_after_stuffed_byte(width, height):
    """A real 8x8 JPEG with a second frame header, claiming `width` x `height`,
    placed just before the scan behind an FF00 byte pair and a length that
    would skip it if FF00 were read as a length-prefixed segment."""
    data = pillow_bytes(Image.new("L", (8, 8), 90), "JPEG")
    sof = data.index(b"\xff\xc0")
    (length,) = struct.unpack(">H", data[sof + 2 : sof + 4])
    frame = (
        data[sof : sof + 5]
        + struct.pack(">HH", height, width)
        + data[sof + 9 : sof + 2 + length]
    )
    sos = data.index(b"\xff\xda")
    hidden = b"\xff\x00" + struct.pack(">H", 2 + len(frame)) + frame
    return data[:sos] + hidden + data[sos:]


def tiff_with_tiles(width, height):
    """A 16x16 tiled TIFF whose tile size is patched to `width` x `height`."""
    data = tiff_bytes(np.zeros((16, 16), np.uint8), tile=(16, 16), compression="zlib")
    return patch_tiff_tag(patch_tiff_tag(data, 322, width), 323, height)


TOO_LARGE = {
    "PNG header": lambda: handmade_png(8001, 5000, 8, 0),
    "second PNG header": lambda: png_with_two_headers((2, 1, 8), (20000, 10000, 8)),
    "first PNG header": lambda: png_with_two_headers((8001, 5000, 8), (2, 1, 8)),
    "second JPEG frame header": lambda: jpeg_with_two_frames((8, 8), (8001, 5000)),
    "first JPEG frame header": lambda: jpeg_with_two_frames((8001, 5000), (8, 8)),
    "TIFF tile larger than the limit": lambda: tiff_with_tiles(65520, 65520),
    "PNG header beyond Pillow's bomb limit": lambda: handmade_png(20000, 10000, 8, 6),
    "JPEG header": lambda: jpeg_claiming(8001, 5000),
    "JPEG frame header after a stuffed FF00": lambda: (
        jpeg_with_frame_after_stuffed_byte(30000, 30000)
    ),
    "8-bit TIFF header": lambda: header_only_tiff((5000, 8001), np.uint8),
    "16-bit TIFF header": lambda: header_only_tiff((5000, 8001), np.uint16),
}


@pytest.mark.parametrize("kind", TOO_LARGE)
def test_decode_refuses_too_many_pixels_from_the_header(kind, pixel_loads):
    with pytest.raises(ImageTooLargeError, match="40,000,000"):
        decode(TOO_LARGE[kind]())
    assert pixel_loads == []


CONFLICTING_HEADERS = {
    "PNG with two sizes": lambda: png_with_two_headers((2, 1, 8), (3, 1, 8)),
    "PNG with two bit depths": lambda: png_with_two_headers((2, 1, 8), (2, 1, 16)),
    "JPEG with two frame sizes": lambda: jpeg_with_two_frames((8, 8), (16, 8)),
    "two-frame MPO": two_frame_mpo,
}


@pytest.mark.parametrize("kind", CONFLICTING_HEADERS)
def test_decode_rejects_conflicting_headers_before_decoding(kind, pixel_loads):
    with pytest.raises(UnsupportedImageError):
        decode(CONFLICTING_HEADERS[kind]())
    assert pixel_loads == []


# The header walkers and Pillow must agree on the size checked against the limit;
# if a walker ever misreads a file, the size Pillow parsed still has to match.
@pytest.mark.parametrize(
    ("walker", "image_format"), [("_png_size", "PNG"), ("_jpeg_size", "JPEG")]
)
def test_decode_rejects_a_size_pillow_parsed_differently(
    walker, image_format, monkeypatch, pixel_loads
):
    data = pillow_bytes(Image.new("L", (8, 8), 90), image_format)
    monkeypatch.setattr(images, walker, lambda _data: (4, 4))
    with pytest.raises(UnsupportedImageError, match="headers disagree"):
        decode(data)
    assert pixel_loads == []


def test_exactly_the_pixel_limit_is_not_too_large():
    assert 8000 * 5000 == MAX_PIXELS
    # The header passes the limit, then decoding finds no pixel data.
    with pytest.raises(UnsupportedImageError):
        decode(handmade_png(8000, 5000, 8, 0))


def test_too_large_beats_unsupported_form():
    with pytest.raises(ImageTooLargeError):
        decode(handmade_png(8001, 5000, 16, 2))


# --- encode (REQ-006, REQ-007, REQ-010, REQ-012) -------------------------------

PNG_COLOUR_TYPE = {1: 0, 2: 4, 3: 2, 4: 6}


@pytest.mark.parametrize("channels", [1, 2, 3, 4])
def test_encode_png_source_as_png_with_same_shape_and_depth(channels):
    shape = (21, 34) if channels == 1 else (21, 34, channels)
    decoded = decode(pillow_bytes(random_pixels(shape), "PNG"))
    pixels = random_pixels(shape)

    data, media_type, extension = encode(decoded, pixels)

    assert (media_type, extension) == ("image/png", ".png")
    bit_depth, colour_type, _ = png_header(data)
    assert (bit_depth, colour_type) == (8, PNG_COLOUR_TYPE[channels])
    with Image.open(io.BytesIO(data)) as image:
        np.testing.assert_array_equal(np.asarray(image), pixels)


@pytest.mark.parametrize("shape", [(21, 34), (21, 34, 3)])
def test_encode_jpeg_source_as_lossless_png(shape):
    decoded = decode(pillow_bytes(np.zeros(shape, np.uint8), "JPEG"))
    pixels = random_pixels(shape)

    data, media_type, extension = encode(decoded, pixels)

    assert (media_type, extension) == ("image/png", ".png")
    assert png_header(data)[0] == 8
    with Image.open(io.BytesIO(data)) as image:
        np.testing.assert_array_equal(np.asarray(image), pixels)


@pytest.mark.parametrize(("dtype", "bits"), [(np.uint8, 8), (np.uint16, 16)])
def test_encode_tiff_source_as_single_page_greyscale_tiff(dtype, bits):
    decoded = decode(tiff_bytes(np.zeros((21, 34), dtype)))
    pixels = random_pixels((21, 34), dtype)

    data, media_type, extension = encode(decoded, pixels)

    assert (media_type, extension) == ("image/tiff", ".tif")
    with tifffile.TiffFile(io.BytesIO(data)) as tiff:
        assert len(tiff.pages) == 1
        page = tiff.pages[0]
        assert (page.imagewidth, page.imagelength) == (34, 21)
        assert (page.samplesperpixel, page.bitspersample) == (1, bits)
        assert page.photometric == tifffile.PHOTOMETRIC.MINISBLACK
        np.testing.assert_array_equal(page.asarray(), pixels)


def test_encode_keeps_sixteen_bit_values_above_255():
    pixels = np.tile(np.arange(24_003, 24_048, dtype=np.uint16), (5, 1))
    decoded = decode(tiff_bytes(pixels))

    data, _, _ = encode(decoded, decoded.pixels)

    np.testing.assert_array_equal(decode(data).pixels, pixels)


@pytest.mark.parametrize(
    "source",
    [
        lambda: pillow_bytes(random_pixels((16, 16, 4)), "PNG"),
        lambda: pillow_bytes(random_pixels((16, 16, 3)), "JPEG"),
        lambda: tiff_bytes(random_pixels((16, 16), np.uint16)),
    ],
    ids=["png", "jpeg", "tiff"],
)
def test_encode_is_byte_identical_and_has_no_timestamps(source):
    decoded = decode(source())

    first = encode(decoded, decoded.pixels)
    second = encode(decode(source()), decoded.pixels.copy())

    assert first == second
    if first.media_type == "image/png":
        assert png_header(first.data)[2] == [b"IHDR", b"IDAT", b"IEND"]
    else:
        with tifffile.TiffFile(io.BytesIO(first.data)) as tiff:
            assert "DateTime" not in tiff.pages[0].tags


def test_encode_refuses_pixels_that_do_not_match_the_source():
    decoded = decode(pillow_bytes(random_pixels((8, 8, 3)), "PNG"))
    with pytest.raises(ValueError, match="shape"):
        encode(decoded, random_pixels((8, 8, 4)))
    with pytest.raises(ValueError, match="dtype"):
        encode(decoded, random_pixels((8, 8, 3), np.uint16))


@pytest.mark.parametrize("channels", [2, 4])
def test_alpha_survives_decode_filter_encode(channels):
    pixels = np.full((15, 15, channels), 90, dtype=np.uint8)
    pixels[..., -1] = random_pixels((15, 15))
    pixels[7, 7, :-1] = 255  # an impulse the median filter removes
    decoded = decode(pillow_bytes(pixels, "PNG"))

    filtered = filters.denoise(
        decoded.pixels, "median", {"size": 3}, has_alpha=decoded.has_alpha
    )
    data, _, _ = encode(decoded, filtered)

    result = decode(data)
    assert result.has_alpha
    np.testing.assert_array_equal(result.pixels[..., -1], pixels[..., -1])
    assert (result.pixels[7, 7, :-1] == 90).all()


# --- previews (REQ-023, REQ-025) -----------------------------------------------


def preview_pixels(data, shape):
    bit_depth, _, _ = png_header(data)
    assert bit_depth == 8
    with Image.open(io.BytesIO(data)) as image:
        assert image.format == "PNG"
        assert image.size == (shape[1], shape[0])
        return np.asarray(image)


@pytest.mark.parametrize(
    ("image_format", "shape"),
    [
        ("PNG", (12, 31)),
        ("PNG", (12, 31, 2)),
        ("PNG", (12, 31, 3)),
        ("PNG", (12, 31, 4)),
        ("TIFF", (12, 31)),
    ],
)
def test_eight_bit_preview_shows_stored_values(image_format, shape):
    pixels = random_pixels(shape)
    decoded = decode(pillow_bytes(pixels, image_format))

    shown = preview_pixels(preview(decoded.pixels, display_range(decoded)), shape)

    np.testing.assert_array_equal(shown, pixels)


def test_jpeg_preview_is_an_eight_bit_png_of_the_same_size():
    decoded = decode(pillow_bytes(random_pixels((12, 31, 3)), "JPEG"))

    shown = preview_pixels(preview(decoded.pixels, display_range(decoded)), (12, 31))

    np.testing.assert_array_equal(shown, decoded.pixels)


def test_sixteen_bit_preview_maps_original_min_and_max_to_0_and_255():
    # low = 1000 and high = 1000 + 255 * 100, so each step of 100 is one grey level.
    steps = np.array([[0, 1, 2, 127, 128], [200, 253, 254, 255, 0]])
    pixels = (1000 + 100 * steps).astype(np.uint16)
    decoded = decode(tiff_bytes(pixels))

    display = display_range(decoded)
    shown = preview_pixels(preview(decoded.pixels, display), pixels.shape)

    assert display == DisplayRange(1000, 26_500)
    np.testing.assert_array_equal(shown, steps)


def test_filtered_preview_uses_the_original_mapping():
    original = np.array([[1000, 26_500]], dtype=np.uint16)
    display = display_range(decode(tiff_bytes(original)))
    # Values inside the original range keep their place on its scale instead of
    # being stretched to their own min and max; values outside it clip.
    filtered = np.array([[6000, 11_000, 500, 30_000]], dtype=np.uint16)

    shown = preview_pixels(preview(filtered, display), filtered.shape)

    np.testing.assert_array_equal(shown, [[50, 100, 0, 255]])


@pytest.mark.parametrize(("value", "expected"), [(0, 0), (257 * 40, 40), (65535, 255)])
def test_constant_sixteen_bit_image_previews_on_the_full_range(value, expected):
    decoded = decode(tiff_bytes(np.full((5, 7), value, dtype=np.uint16)))

    shown = preview_pixels(preview(decoded.pixels, display_range(decoded)), (5, 7))

    assert (shown == expected).all()


@pytest.mark.parametrize(("low", "high"), [(5, 5), (9, 3), (-1, 10)])
def test_display_range_must_be_increasing(low, high):
    with pytest.raises(ValueError):
        DisplayRange(low, high)


def test_decoded_image_is_the_public_result_type():
    assert isinstance(decode(pillow_bytes(random_pixels((4, 4)), "PNG")), DecodedImage)
