"""The HTTP API and the web page (spec: HTTP API, Errors and limits, Display previews).

Every error answers `{"error": "<message>"}`: 400 for a bad form, filter or
parameter, 413 for an upload over 25 MiB or an image over `images.MAX_PIXELS`,
415 for anything that is not a supported image.
"""

import re
from importlib.resources import files
from pathlib import PurePosixPath
from urllib.parse import quote

import numpy as np
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import FormData, UploadFile
from starlette.exceptions import HTTPException

from denoise import filters, images

MAX_UPLOAD_BYTES = 25 * 1024**2

Params = dict[str, int | float]


class RequestError(Exception):
    """A request the API refuses; `status` is the HTTP status to answer with."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def create_app() -> FastAPI:
    app = FastAPI(title="denoise", docs_url=None, redoc_url=None, openapi_url=None)
    index = (files("denoise") / "static" / "index.html").read_text(encoding="utf-8")

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, error: HTTPException) -> JSONResponse:
        return JSONResponse({"error": error.detail}, error.status_code, error.headers)

    @app.exception_handler(RequestError)
    async def request_error(_: Request, error: RequestError) -> JSONResponse:
        return JSONResponse({"error": str(error)}, error.status)

    @app.get("/", response_class=HTMLResponse)
    async def page() -> str:
        return index

    @app.get("/api/filters")
    async def list_filters() -> JSONResponse:
        # Served as-is: a response model would coerce integer limits to floats.
        return JSONResponse(filters.FILTERS)

    @app.post("/api/preview")
    async def preview(request: Request) -> Response:
        async with request.form() as form:
            _, data = await _read_image(form)
        png = await run_in_threadpool(_preview, data)
        return Response(png, media_type="image/png")

    @app.post("/api/denoise")
    async def denoise(request: Request) -> Response:
        async with request.form() as form:
            name = _text(form, "filter")
            if name is None:
                raise RequestError(400, "Form field 'filter' is required")
            output = _text(form, "output")
            if output not in (None, "preview"):
                raise RequestError(
                    400, "Form field 'output' must be 'preview' or omitted"
                )
            raw = {key: value for key, value in form.items() if isinstance(value, str)}
            params = _validated(name, raw)
            upload_name, data = await _read_image(form)
        if output == "preview":
            png = await run_in_threadpool(_denoise_preview, data, name, params)
            return Response(png, media_type="image/png")
        encoded = await run_in_threadpool(_denoise, data, name, params)
        filename = f"{_stem(upload_name)}_{name}{encoded.extension}"
        return Response(
            encoded.data,
            media_type=encoded.media_type,
            headers={"Content-Disposition": _attachment(filename)},
        )

    app.mount("/static", StaticFiles(packages=[("denoise", "static")]), name="static")
    return app


def _text(form: FormData, field: str) -> str | None:
    value = form.get(field)
    return value if isinstance(value, str) else None


def _validated(name: str, raw: dict[str, str]) -> Params:
    try:
        return filters.validate(name, raw)
    except filters.ParamError as error:
        raise RequestError(400, str(error)) from None


async def _read_image(form: FormData) -> tuple[str, bytes]:
    """The uploaded file's name and bytes, refusing a file over the byte limit."""
    upload = form.get("image")
    if not isinstance(upload, UploadFile):
        raise RequestError(400, "Form field 'image' must hold an image file")
    data = await upload.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise RequestError(413, "The uploaded file is larger than the 25 MiB limit")
    return upload.filename or "", data


def _decode(data: bytes) -> images.DecodedImage:
    try:
        return images.decode(data)
    except images.ImageTooLargeError as error:
        raise RequestError(413, str(error)) from None
    except images.ImageError as error:
        raise RequestError(415, str(error)) from None


def _preview(data: bytes) -> bytes:
    decoded = _decode(data)
    return images.preview(decoded.pixels, images.display_range(decoded))


def _filtered(decoded: images.DecodedImage, name: str, params: Params) -> np.ndarray:
    return filters.denoise(decoded.pixels, name, params, has_alpha=decoded.has_alpha)


def _denoise(data: bytes, name: str, params: Params) -> images.Encoded:
    decoded = _decode(data)
    return images.encode(decoded, _filtered(decoded, name, params))


def _denoise_preview(data: bytes, name: str, params: Params) -> bytes:
    decoded = _decode(data)
    return images.preview(
        _filtered(decoded, name, params), images.display_range(decoded)
    )


def _stem(name: str) -> str:
    """An uploaded file's name without directories or extension ("image" if none)."""
    return PurePosixPath(name.replace("\\", "/")).stem or "image"


def _attachment(filename: str) -> str:
    """A Content-Disposition value naming `filename`, quoted per RFC 6266 if needed."""
    if re.fullmatch(r"[\x20-\x7e]+", filename) and not re.search(r'["\\]', filename):
        return f'attachment; filename="{filename}"'
    return f"attachment; filename*=utf-8''{quote(filename, safe='')}"
