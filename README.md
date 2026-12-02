# denoise

A local web app for image noise reduction. Upload an image, pick a filter, tune
it, compare the original and filtered image side by side, and download the
full-fidelity result. Everything runs on your CPU; nothing is stored.

## Prerequisites

- [uv](https://docs.astral.sh/uv/getting-started/installation/)
- Python 3.12 or newer (`uv sync` downloads it if it is missing)

## Install

```sh
uv sync
```

## Run

```sh
uv run denoise-web
```

Open <http://127.0.0.1:8000/> in a browser. Stop the server with Ctrl+C.

To listen elsewhere, pass `--host` and `--port`:

```sh
uv run denoise-web --host 127.0.0.1 --port 8080
```

**Warning:** the app has no authentication. A host other than a loopback address
(for example `--host 0.0.0.0`) exposes it to everyone on your network.

## Test

```sh
uv run pytest
uv run ruff check
uv run ruff format --check
```

`tests/test_browser.py` drives the page in headless Firefox, so it needs Firefox
and geckodriver installed. Without them those tests are skipped, or fail when the
`CI` environment variable is set.

## Filters

| Filter | Parameters (defaults) |
| --- | --- |
| `median` | `size` 3 (odd, 3–15) |
| `gaussian` | `sigma` 1.0 (0.1–10.0) |
| `bilateral` | `sigma_color` 0.1 (0.01–1.0, fraction of full range), `sigma_spatial` 2.0 (0.5–10.0 px) |
| `nlm` (non-local means) | `h` 0.1 (0.01–1.0, fraction of full range), `patch_size` 5 (odd, 3–9), `patch_distance` 6 (1–15) |

## Supported images

- PNG, 8-bit greyscale, greyscale with alpha, RGB or RGBA
- JPEG, 8-bit greyscale or RGB
- TIFF, single page, greyscale, 8 or 16 bits per sample, uncompressed or
  losslessly compressed

Uploads may be up to 25 MiB and 40 million pixels. PNG and JPEG results are
saved as PNG; TIFF results are saved as TIFF at the original bit depth. Alpha
channels are kept unchanged.

## API

The page uses the same HTTP API:

- `GET /api/filters`: the filters and their parameters as JSON.
- `POST /api/denoise`: multipart form with `image`, `filter` and optional
  parameter fields; add `output=preview` for an 8-bit PNG rendering.
- `POST /api/preview`: multipart form with `image`; returns an 8-bit PNG.

Errors answer `{"error": "<message>"}` with status 400, 413 or 415.

```sh
curl -s http://127.0.0.1:8000/api/filters
curl -s -F image=@photo.png -F filter=median -F size=5 -OJ http://127.0.0.1:8000/api/denoise
```
