"""HTTP behaviour that the acceptance suite does not reach.

`tests/acceptance` drives the real server for the main paths of REQ-001 to
REQ-024; these tests cover the edges of the app's own decisions: the download
filename, form-field errors, the upload byte limit and staying responsive while
a filter runs.
"""

import asyncio
import io
import time
from email.message import Message

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from denoise.app import create_app

MiB = 1024**2


@pytest.fixture(scope="module")
def client():
    with TestClient(create_app()) as client:
        yield client


def png(pixels):
    buffer = io.BytesIO()
    Image.fromarray(pixels).save(buffer, format="PNG")
    return buffer.getvalue()


SMALL_PNG = png(np.full((9, 11), 128, dtype=np.uint8))


def assert_error(response, status, named=None):
    assert response.status_code == status, response.text[:300]
    body = response.json()
    assert list(body) == ["error"]
    if named:
        assert named in body["error"]


def download_name(response):
    message = Message()
    message["Content-Disposition"] = response.headers["content-disposition"]
    assert message.get_content_disposition() == "attachment"
    return message.get_filename()


# REQ-004: integer parameters are listed as JSON integers, as in the table.
def test_integer_parameter_limits_are_json_integers(client):
    text = client.get("/api/filters").text
    assert '{"name":"size","type":"odd integer","min":3,"max":15,"default":3}' in text
    assert (
        '"name":"patch_distance","type":"integer","min":1,"max":15,"default":6' in text
    )


# REQ-008
@pytest.mark.parametrize(
    ("uploaded", "expected"),
    [
        ("naïve scan.png", "naïve scan_gaussian.png"),
        ("C:\\photos\\cat.jpeg", "cat_gaussian.png"),
        ("../up/cat.png", "cat_gaussian.png"),
        ("/", "image_gaussian.png"),
        ("a;b,c.d.png", "a;b,c.d_gaussian.png"),
    ],
)
def test_download_name_survives_unusual_upload_names(client, uploaded, expected):
    response = client.post(
        "/api/denoise",
        data={"filter": "gaussian"},
        files={"image": (uploaded, SMALL_PNG)},
    )
    assert response.status_code == 200
    assert download_name(response) == expected


# REQ-024: a preview is a display rendering, not the file to save.
def test_preview_output_is_not_offered_as_a_download(client):
    response = client.post(
        "/api/denoise",
        data={"filter": "median", "output": "preview"},
        files={"image": ("x.png", SMALL_PNG)},
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert "content-disposition" not in response.headers


# REQ-016
def test_missing_filter_field_is_a_named_400(client):
    response = client.post("/api/denoise", files={"image": ("x.png", SMALL_PNG)})
    assert_error(response, 400, "filter")


def test_unknown_output_value_is_a_named_400(client):
    response = client.post(
        "/api/denoise",
        data={"filter": "median", "output": "thumbnail"},
        files={"image": ("x.png", SMALL_PNG)},
    )
    assert_error(response, 400, "output")


# REQ-018, REQ-019 on the preview route, which the page calls first.
def test_preview_route_reports_errors_as_json(client):
    assert_error(client.post("/api/preview", data={"image": "not a file"}), 400)
    response = client.post("/api/preview", files={"image": ("x.png", b"nope")})
    assert_error(response, 415)


# REQ-020: the limit is on the uploaded file, so exactly 25 MiB is accepted.
@pytest.mark.parametrize(("size", "status"), [(25 * MiB, 200), (25 * MiB + 1, 413)])
def test_upload_byte_limit_is_exact(client, size, status):
    padded = SMALL_PNG + bytes(size - len(SMALL_PNG))  # decoders stop at IEND
    response = client.post(
        "/api/denoise",
        data={"filter": "median"},
        files={"image": ("padded.png", padded)},
    )
    assert response.status_code == status, response.text[:300]


def test_server_stays_responsive_while_filtering():
    slow = png(np.random.default_rng(5).integers(0, 256, (512, 512, 3), np.uint8))
    fields = {"filter": "nlm", "patch_size": "9", "patch_distance": "15"}

    async def scenario():
        transport = httpx.ASGITransport(app=create_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as ac:
            work = asyncio.create_task(
                ac.post("/api/denoise", data=fields, files={"image": ("s.png", slow)})
            )
            gaps = []
            while not work.done():
                start = time.monotonic()
                assert (await ac.get("/api/filters")).status_code == 200
                await asyncio.sleep(0.01)
                gaps.append(time.monotonic() - start)
            assert (await work).status_code == 200
            return gaps

    gaps = asyncio.run(scenario())
    assert max(gaps) < 0.3, f"a request waited {max(gaps):.2f}s behind the filter"
    assert len(gaps) >= 5, "the filter finished too fast to overlap other requests"
