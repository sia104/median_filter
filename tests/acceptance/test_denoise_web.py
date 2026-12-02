"""Exercise the locally launched web app through its public HTTP interface."""

import io
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import time
from contextlib import contextmanager
from email.message import Message
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
import numpy as np
import pytest
import tifffile
from PIL import Image

PROJECT = Path(__file__).resolve().parents[2]
FILTERS = {
    "median": {"size": ("odd integer", 3, 15, 3)},
    "gaussian": {"sigma": ("float", 0.1, 10.0, 1.0)},
    "bilateral": {
        "sigma_color": ("float", 0.01, 1.0, 0.1),
        "sigma_spatial": ("float", 0.5, 10.0, 2.0),
    },
    "nlm": {
        "h": ("float", 0.01, 1.0, 0.1),
        "patch_size": ("odd integer", 3, 9, 5),
        "patch_distance": ("integer", 1, 15, 6),
    },
}


def free_port(host):
    with socket.socket() as listener:
        listener.bind((host, 0))
        return listener.getsockname()[1]


@contextmanager
def running_server(host="127.0.0.1", *, default_options=False, prefix=()):
    port = 8000 if default_options else free_port(host)
    if default_options:
        with socket.socket() as probe:
            assert probe.connect_ex((host, port)) != 0, "Port 8000 is already in use"
    options = [] if default_options else ["--host", host, "--port", str(port)]
    command = [*prefix, "uv", "run", "denoise-web", *options]
    with subprocess.Popen(
        command,
        cwd=PROJECT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as process:
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    stderr = process.communicate()[1].decode(errors="replace")
                    pytest.fail(f"{command} exited with {process.returncode}: {stderr}")
                try:
                    with socket.create_connection((host, port), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.05)
            else:
                pytest.fail(f"{command} did not listen on {host}:{port}")
            with httpx.Client(
                base_url=f"http://{host}:{port}", timeout=30, trust_env=False
            ) as client:
                yield client
        finally:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()


@pytest.fixture(scope="session")
def server():
    with running_server() as client:
        yield client


# REQ-001
def test_req_001_starts_with_default_address():
    with running_server(default_options=True) as client:
        assert client.get("/").status_code == 200


# REQ-002
def test_req_002_honors_host_and_port():
    with running_server("127.0.0.2") as client:
        assert client.get("/").status_code == 200


# REQ-003
def test_req_003_home_page_is_html(server):
    response = server.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == "text/html"
    assert re.search(r"<(?:html|head|body)\b", response.text, re.IGNORECASE)


# REQ-004
def test_req_004_filter_metadata_matches_specification(server):
    response = server.get("/api/filters")
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == "application/json"
    filters = response.json()
    assert isinstance(filters, list)
    assert sorted(entry["name"] for entry in filters) == sorted(FILTERS)
    for entry in filters:
        expected = FILTERS[entry["name"]]
        assert isinstance(entry["params"], list)
        assert sorted(param["name"] for param in entry["params"]) == sorted(expected)
        for param in entry["params"]:
            assert (
                tuple(param[key] for key in ("type", "min", "max", "default"))
                == (expected[param["name"]])
            )


def encode(pixels, image_format, *, compression=None):
    buffer = io.BytesIO()
    if image_format == "TIFF":
        tifffile.imwrite(buffer, pixels, compression=compression)
    else:
        Image.fromarray(pixels).save(buffer, format=image_format)
    return buffer.getvalue()


def upload(client, route, data, filename, **fields):
    return client.post(route, data=fields, files={"image": (filename, data)})


def denoise(client, data, filename, filter_name="median", **parameters):
    return upload(
        client, "/api/denoise", data, filename, filter=filter_name, **parameters
    )


def png_pixels(response, size):
    assert response.status_code == 200, response.text[:300]
    assert response.headers["content-type"].split(";")[0] == "image/png"
    with Image.open(io.BytesIO(response.content)) as image:
        assert image.format == "PNG"
        assert image.size == size
        assert response.content[24] == 8  # PNG IHDR bits per sample
        return np.asarray(image)


def tiff_pixels(response, size, bits):
    assert response.status_code == 200, response.text[:300]
    assert response.headers["content-type"].split(";")[0] == "image/tiff"
    with tifffile.TiffFile(io.BytesIO(response.content)) as image:
        assert len(image.pages) == 1
        page = image.pages[0]
        assert (page.imagewidth, page.imagelength) == size
        assert page.samplesperpixel == 1
        assert page.bitspersample == bits
        return page.asarray()


# REQ-005, REQ-006, REQ-007, REQ-008: upload, fidelity, output type and filename.
@pytest.mark.parametrize(
    ("image_format", "channels", "bits", "compression"),
    [
        ("PNG", 1, 8, None),
        ("PNG", 2, 8, None),
        ("PNG", 3, 8, None),
        ("PNG", 4, 8, None),
        ("JPEG", 1, 8, None),
        ("JPEG", 3, 8, None),
        ("TIFF", 1, 8, None),
        ("TIFF", 1, 16, "deflate"),
    ],
)
def test_req_005_006_007_008_supported_formats(
    server, image_format, channels, bits, compression
):
    size = (37, 23)
    shape = size[::-1] if channels == 1 else (*size[::-1], channels)
    dtype = np.uint16 if bits == 16 else np.uint8
    pixels = np.random.default_rng(112).integers(0, 2**bits, size=shape, dtype=dtype)
    extension = {"PNG": "png", "JPEG": "jpeg", "TIFF": "tiff"}[image_format]
    data = encode(pixels, image_format, compression=compression)
    response = denoise(server, data, f"sample.detail.{extension}", size=5)
    if image_format == "TIFF":
        result = tiff_pixels(response, size, bits)
        expected_extension = "tif"
    else:
        result = png_pixels(response, size)
        expected_extension = "png"
    assert result.shape == shape
    assert result.dtype == dtype
    disposition = Message()
    disposition["Content-Disposition"] = response.headers["content-disposition"]
    assert disposition.get_content_disposition() == "attachment"
    assert disposition.get_filename() == f"sample.detail_median.{expected_extension}"


# REQ-009, REQ-011: omitted defaults and stable response bytes.
@pytest.mark.parametrize("filter_name", FILTERS)
def test_req_009_011_defaults_and_repeat_requests_are_deterministic(
    server, filter_name
):
    rng = np.random.default_rng(81)
    data = encode(rng.integers(0, 256, size=(31, 47), dtype=np.uint8), "PNG")
    defaults = {
        name: definition[3] for name, definition in FILTERS[filter_name].items()
    }
    first = denoise(server, data, "repeat.png", filter_name)
    repeated = denoise(server, data, "repeat.png", filter_name)
    explicit = denoise(server, data, "repeat.png", filter_name, **defaults)
    assert first.status_code == repeated.status_code == explicit.status_code == 200
    assert first.content == repeated.content == explicit.content


@pytest.mark.parametrize("channels", [2, 4])
# REQ-010
def test_req_010_alpha_is_unchanged(server, channels):
    pixels = np.full((19, 27, channels), 90, dtype=np.uint8)
    pixels[..., -1] = np.random.default_rng(912).integers(0, 256, (19, 27), np.uint8)
    pixels[8, 12, :-1] = 255
    filtered = png_pixels(
        denoise(server, encode(pixels, "PNG"), "transparent.png"), (27, 19)
    )
    np.testing.assert_array_equal(filtered[..., -1], pixels[..., -1])
    np.testing.assert_array_equal(filtered[8, 12, :-1], 90)


# REQ-012
def test_req_012_tiff_preserves_sub_8_bit_steps(server):
    pixels = np.tile(np.arange(24_003, 24_048, dtype=np.uint16), (25, 1))
    response = denoise(server, encode(pixels, "TIFF"), "shallow-gradient.tiff")
    filtered = tiff_pixels(response, (45, 25), 16)
    assert filtered.max() > 255
    np.testing.assert_array_equal(filtered[1:-1, 1:-1], pixels[1:-1, 1:-1])


def reference_noise(bits):
    peak = 2**bits - 1
    row = np.r_[np.linspace(0.2, 0.8, 64), np.full(64, 0.5)]
    clean = np.tile(row * peak, (128, 1))
    noise = np.random.default_rng(20261).normal(0, 0.08 * peak, clean.shape)
    dtype = np.uint8 if bits == 8 else np.uint16
    return clean, np.rint(np.clip(clean + noise, 0, peak)).astype(dtype)


def psnr(clean, observed, peak):
    mse = np.mean(np.square(clean.astype(np.float64) - observed))
    return 10 * np.log10(peak**2 / mse) if mse else float("inf")


# REQ-013, REQ-014: PSNR thresholds at both bit depths.
@pytest.mark.parametrize("bits", [8, 16])
@pytest.mark.parametrize("filter_name", FILTERS)
def test_req_013_014_default_filters_improve_reference_psnr(server, bits, filter_name):
    clean, noisy = reference_noise(bits)
    if bits == 8:
        response = denoise(server, encode(noisy, "PNG"), "gradient.png", filter_name)
        filtered = png_pixels(response, (128, 128))
    else:
        response = denoise(server, encode(noisy, "TIFF"), "gradient.tif", filter_name)
        filtered = tiff_pixels(response, (128, 128), 16)
    peak = 2**bits - 1
    assert psnr(clean, filtered, peak) - psnr(clean, noisy, peak) >= 2


# REQ-015
def test_req_015_median_removes_salt_and_pepper_noise(server):
    clean = np.full((128, 128), 128, dtype=np.uint8)
    noisy = clean.copy()
    rng = np.random.default_rng(8701)
    indices = rng.choice(noisy.size, round(noisy.size * 0.05), replace=False)
    noisy.flat[indices] = rng.choice([0, 255], indices.size)
    response = denoise(server, encode(noisy, "PNG"), "impulse-noise.png", size=3)
    filtered = png_pixels(response, (128, 128))
    assert psnr(clean, filtered, 255) - psnr(clean, noisy, 255) >= 10


def assert_error(response, status, named=None):
    assert response.status_code == status, response.text[:300]
    assert response.headers["content-type"].split(";")[0] == "application/json"
    body = response.json()
    assert set(body) == {"error"}
    assert isinstance(body["error"], str) and body["error"].strip()
    if named:
        assert named in body["error"]


@pytest.fixture
def small_png():
    return encode(np.full((17, 21), 128, dtype=np.uint8), "PNG")


# REQ-016
def test_req_016_unknown_filter_names_what_failed(server, small_png):
    assert_error(denoise(server, small_png, "gray.png", "pyramid"), 400, "pyramid")


@pytest.mark.parametrize(
    ("filter_name", "parameter", "value"),
    [
        ("median", "size", "quartz"),
        ("median", "size", 4),
        ("median", "size", 3.5),
        ("median", "size", 1),
        ("median", "size", 17),
        ("gaussian", "sigma", 0.09),
        ("gaussian", "sigma", 10.1),
        ("gaussian", "sigma", "nan"),
        ("bilateral", "sigma_color", 0.009),
        ("bilateral", "sigma_color", 1.01),
        ("bilateral", "sigma_spatial", 0.49),
        ("bilateral", "sigma_spatial", 10.01),
        ("nlm", "h", 0.009),
        ("nlm", "h", 1.01),
        ("nlm", "patch_size", 6),
        ("nlm", "patch_size", 11),
        ("nlm", "patch_distance", 0),
        ("nlm", "patch_distance", 16),
    ],
)
# REQ-017
def test_req_017_invalid_parameter_names_what_failed(
    server, small_png, filter_name, parameter, value
):
    response = denoise(server, small_png, "gray.png", filter_name, **{parameter: value})
    assert_error(response, 400, parameter)


@pytest.mark.parametrize("filter_name", FILTERS)
@pytest.mark.parametrize("endpoint", [1, 2], ids=["minimum", "maximum"])
def test_req_005_017_accept_indicated_parameter_limits(
    server, small_png, filter_name, endpoint
):
    parameters = {
        name: definition[endpoint] for name, definition in FILTERS[filter_name].items()
    }
    response = denoise(server, small_png, "gray.png", filter_name, **parameters)
    png_pixels(response, (21, 17))


# REQ-018
def test_req_018_missing_image_returns_json_error(server):
    response = server.post("/api/denoise", files={"filter": (None, "median")})
    assert_error(response, 400)


@pytest.mark.parametrize(
    "kind", ["multi-page", "rgb-tiff", "16-bit-png", "invalid", "gif"]
)
# REQ-019
def test_req_019_rejects_unsupported_images(server, kind):
    gray = np.zeros((14, 20), dtype=np.uint16)
    if kind == "multi-page":
        buffer = io.BytesIO()
        with tifffile.TiffWriter(buffer) as writer:
            writer.write(gray)
            writer.write(gray)
        data, filename = buffer.getvalue(), "stack.tif"
    elif kind == "rgb-tiff":
        data = encode(np.zeros((14, 20, 3), dtype=np.uint8), "TIFF")
        filename = "color.tif"
    elif kind == "16-bit-png":
        data, filename = encode(gray, "PNG"), "high-depth.png"
    elif kind == "gif":
        data, filename = encode(gray.astype(np.uint8), "GIF"), "still.gif"
    else:
        data, filename = b"invalid PNG payload", "broken.png"
    assert_error(denoise(server, data, filename), 415)


# REQ-020
def test_req_020_rejects_oversized_file(server):
    pixels = np.zeros((5250, 5100), dtype=np.uint8)
    data = encode(pixels, "TIFF")
    assert len(data) > 25 * 1024**2
    assert pixels.size < 40_000_000
    assert_error(denoise(server, data, "too-many-bytes.tif"), 413)


# REQ-021
def test_req_021_rejects_oversized_image(server):
    pixels = np.zeros((5000, 8001), dtype=np.uint8)
    data = encode(pixels, "PNG")
    assert pixels.size > 40_000_000
    assert len(data) < 25 * 1024**2
    assert_error(denoise(server, data, "too-many-pixels.png"), 413)


@pytest.fixture(scope="session")
def four_cpu_server():
    if platform.machine().lower() not in {"x86_64", "amd64"}:
        pytest.skip("The performance requirement is for x86-64")
    if not hasattr(os, "sched_getaffinity") or shutil.which("taskset") is None:
        pytest.skip("The performance server needs Linux CPU affinity")
    cpus = sorted(os.sched_getaffinity(0))
    if len(cpus) < 4:
        pytest.skip("The performance requirement needs four available CPUs")
    prefix = ("taskset", "--cpu-list", ",".join(map(str, cpus[:4])))
    with running_server(prefix=prefix) as client:
        yield client


@pytest.mark.parametrize("filter_name", FILTERS)
# REQ-022
def test_req_022_default_filter_runtime(four_cpu_server, filter_name):
    pixels = np.random.default_rng(4582).integers(0, 256, (1024, 1024, 3), np.uint8)
    data = encode(pixels, "PNG")
    start = time.monotonic()
    response = denoise(four_cpu_server, data, "megapixel.png", filter_name)
    elapsed = time.monotonic() - start
    assert elapsed <= 15, f"{filter_name} took {elapsed:.2f} seconds"
    assert png_pixels(response, (1024, 1024)).shape == pixels.shape


@pytest.mark.parametrize(
    ("image_format", "channels"), [("PNG", 4), ("JPEG", 3), ("TIFF", 1)]
)
# REQ-023
def test_req_023_original_preview_is_an_eight_bit_png(server, image_format, channels):
    shape = (29, 41) if channels == 1 else (29, 41, channels)
    dtype = np.uint16 if image_format == "TIFF" else np.uint8
    pixels = np.random.default_rng(202).integers(0, np.iinfo(dtype).max, shape, dtype)
    response = upload(
        server,
        "/api/preview",
        encode(pixels, image_format),
        f"source.{image_format.lower()}",
    )
    png_pixels(response, (41, 29))


# REQ-024, REQ-025: an 8-bit filtered preview on the original intensity scale.
def test_req_024_025_previews_share_original_sixteen_bit_scale(server):
    pixels = np.full((19, 29), 3000, dtype=np.uint16)
    pixels[:, 9:19] = 7000
    pixels[:, 19:] = 11000
    pixels[5, 5], pixels[5, 23] = 1000, 13000
    data = encode(pixels, "TIFF")
    original = png_pixels(upload(server, "/api/preview", data, "range.tif"), (29, 19))
    response = denoise(server, data, "range.tif", output="preview")
    filtered = png_pixels(response, (29, 19))
    assert original.min() == 0 and original.max() == 255
    expected = (pixels.astype(float) - 1000) * 255 / 12000
    np.testing.assert_allclose(original, expected, atol=1)
    expected[5, 5] = expected[5, 4]
    expected[5, 23] = expected[5, 22]
    np.testing.assert_allclose(filtered[1:-1, 1:-1], expected[1:-1, 1:-1], atol=1)


class PageResources(HTMLParser):
    def __init__(self):
        super().__init__()
        self.file_picker = False
        self.sources = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "input" and attributes.get("type", "").lower() == "file":
            self.file_picker = True
        if tag == "script" and attributes.get("src"):
            self.sources.append(attributes["src"])
        rel = (attributes.get("rel") or "").lower().split()
        if (
            tag == "link"
            and attributes.get("href")
            and (
                set(rel) & {"stylesheet", "modulepreload"}
                or attributes.get("as") in {"script", "style", "font"}
            )
        ):
            self.sources.append(attributes["href"])


def same_origin(url, root):
    resolved, origin = urlsplit(url), urlsplit(root)
    return (resolved.scheme, resolved.netloc) == (origin.scheme, origin.netloc)


@pytest.fixture(scope="session")
def page_sources(server):
    page = server.get("/")
    assert page.status_code == 200
    root = str(page.url)
    markup = PageResources()
    markup.feed(page.text)
    assets = [(root, page.text)]
    for source in markup.sources:
        address = urljoin(root, source)
        if same_origin(address, root):
            response = server.get(address)
            assert response.status_code == 200, address
            assets.append((address, response.text))
    return markup, assets


# REQ-026
def test_req_026_file_picker_and_file_drop_are_available(page_sources):
    markup, assets = page_sources
    source = "\n".join(body for _, body in assets)
    assert markup.file_picker or re.search(
        r"\btype\s*[:=,]\s*['\"]file['\"]", source, re.IGNORECASE
    )
    assert re.search(r"\b(?:dragover|dragenter)\b", source, re.IGNORECASE)
    assert re.search(r"\b(?:drop|ondrop)\b", source, re.IGNORECASE)
    assert re.search(r"\b(?:dataTransfer|DataTransfer)\b", source)


# REQ-027
def test_req_027_filter_and_parameter_controls_use_api_metadata(page_sources):
    _, assets = page_sources
    source = "\n".join(body for _, body in assets)
    assert "/api/filters" in source
    assert re.search(
        r"<select\b|['\"]select['\"]|\bradiogroup\b", source, re.IGNORECASE
    )
    assert re.search(r"\bparams\b", source)
    for field in ("min", "max", "default"):
        assert re.search(rf"\b{field}\b", source)


# REQ-028, REQ-029: both preview requests and the comparison display.
def test_req_028_029_page_displays_original_and_applied_preview(page_sources):
    _, assets = page_sources
    source = "\n".join(body for _, body in assets)
    assert "/api/preview" in source
    assert "/api/denoise" in source
    assert re.search(r"\bapply\b", source, re.IGNORECASE)
    assert re.search(r"\boriginal\b", source, re.IGNORECASE)
    assert re.search(r"\b(?:filtered|result)\b", source, re.IGNORECASE)
    assert re.search(
        r"<(?:img|canvas)\b|['\"](?:img|canvas)['\"]", source, re.IGNORECASE
    )
    assert re.search(
        r"display\s*:\s*(?:inline-)?(?:grid|flex|table)", source, re.IGNORECASE
    )


# REQ-030
def test_req_030_requests_show_busy_status_and_disable_apply(page_sources):
    _, assets = page_sources
    source = "\n".join(body for _, body in assets)
    assert re.search(r"\b(?:disabled|aria-disabled)\b", source, re.IGNORECASE)
    assert re.search(
        r"\b(?:busy|loading|working|processing|spinner|progress)\b",
        source,
        re.IGNORECASE,
    )


# REQ-031
def test_req_031_page_renders_error_messages(page_sources):
    _, assets = page_sources
    source = "\n".join(body for _, body in assets)
    assert re.search(r"\b(?:alert|textContent|innerText|innerHTML|aria-live)\b", source)
    assert re.search(r"\.error\b|\[['\"]error['\"]\]|\{\s*error\b", source)


# REQ-032
def test_req_032_download_control_saves_filtered_file(page_sources):
    _, assets = page_sources
    source = "\n".join(body for _, body in assets)
    assert "/api/denoise" in source
    assert re.search(r"\bdownload\b", source, re.IGNORECASE)
    assert re.search(
        r"content-disposition|\bfile(?:name)?\b.*\.name\b", source, re.IGNORECASE
    )


# REQ-033
def test_req_033_scripts_styles_and_fonts_are_local(page_sources):
    markup, assets = page_sources
    root = assets[0][0]
    for source in markup.sources:
        if source.startswith("data:"):
            continue
        assert same_origin(urljoin(root, source), root), source
    for address, source in assets:
        imports = re.findall(
            r"""(?:url\(\s*['"]?|(?:@import|\bfrom|\bimport)\s+['"]|\bimport\(\s*['"])([^'"\s)<>;]+)""",
            source,
        )
        for path in imports:
            if path.startswith(("data:", "blob:")):
                continue
            assert same_origin(urljoin(address, path), root), path


# REQ-034
def test_req_034_readme_documents_setup_launch_open_and_tests():
    readme = (PROJECT / "README.md").read_text()
    assert re.search(r"\buv\s+sync\b|\bpip(?:3)?\s+install\b", readme)
    assert re.search(r"\buv\s+run\s+denoise-web\b", readme)
    assert re.search(r"https?://(?:127\.0\.0\.1|localhost):8000\b", readme)
    assert re.search(r"\buv\s+run\s+(?:python\s+-m\s+)?pytest\b", readme)
