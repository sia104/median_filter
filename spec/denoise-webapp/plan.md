# Plan: denoise web app

## Architecture

A Python 3.12 package `denoise` (managed with uv) holding a FastAPI app served by
uvicorn. The browser page is three static files shipped inside the package and
served by the same app, so the page needs nothing from other hosts (REQ-033).
No Node toolchain is used.

Pixels always flow through one path: **decode → validate → filter → encode**.

1. `images.decode(data)` reads PNG/JPEG with Pillow and TIFF with tifffile and
   imagecodecs. It reads the structural headers first and refuses images over
   40 MP before allocating pixel data (REQ-021), and refuses anything outside the
   supported forms (REQ-019).
   It returns a `DecodedImage`: a `uint8`/`uint16` array (H×W or H×W×C), the
   source format (`png`, `jpeg`, `tiff`) and whether the last channel is alpha.
2. `filters.validate(name, raw_params)` turns form strings into typed values and
   fills defaults (REQ-009), raising `ParamError` that names the parameter
   (REQ-016, REQ-017). `filters.FILTERS` is the single source of the parameter
   table, which `GET /api/filters` serialises as-is (REQ-004).
3. `filters.denoise(pixels, name, params)` splits off alpha (REQ-010), converts
   the rest to float32 in [0, 1] (so "fraction of full range" parameters mean the
   same thing at 8 and 16 bits), applies the filter, then rounds and clips back
   to the input dtype (REQ-006, REQ-012). Implementations:
   - `median`: `scipy.ndimage.median_filter` per channel.
   - `gaussian`: `scipy.ndimage.gaussian_filter` per channel.
   - `bilateral`: `cv2.bilateralFilter` on float32 per channel (`d` from
     `sigma_spatial`).
   - `nlm`: `skimage.restoration.denoise_nl_means` (fast mode, `channel_axis`
     for colour).
   All are deterministic single-pass operations (REQ-011).
4. `images.encode(decoded, pixels)` writes PNG (Pillow, no metadata, fixed
   compression) for PNG/JPEG inputs and TIFF (tifffile, no datetime) for TIFF
   inputs (REQ-007). `images.preview(pixels, lo, hi)` writes an 8-bit PNG; for
   16-bit sources `lo`/`hi` are the original's min/max (REQ-023–REQ-025).

`app.create_app()` wires the routes: `GET /` (index.html), `GET /api/filters`,
`POST /api/denoise` (with `output=preview` variant), `POST /api/preview`, and the
static mount. It reads uploads in chunks and stops at 25 MiB (REQ-020), maps
errors to 400/413/415 with `{"error": ...}` bodies, sets `Content-Disposition`
(REQ-008), and runs filtering in a worker thread so the event loop stays free.
`cli.main()` (script `denoise-web`) parses `--host`/`--port` (defaults
127.0.0.1:8000) and calls `uvicorn.run` (REQ-001, REQ-002).

## Module boundaries

| Module | Owns | Depends on |
| --- | --- | --- |
| `denoise/filters.py` | parameter table, validation, filter maths | numpy, scipy, opencv, scikit-image |
| `denoise/images.py` | decode, limits, encode, previews | Pillow, tifffile, imagecodecs, numpy |
| `denoise/app.py` | HTTP API, error mapping, upload limit, static serving | filters, images, FastAPI |
| `denoise/cli.py` | start command | app, uvicorn |
| `denoise/static/*` | the web page | the HTTP API only |

## Test strategy

Unit tests use synthetic arrays made in the test; HTTP tests use FastAPI's
`TestClient` against `create_app()`; the CLI test starts the real process on a
free port and requests `/`. The sealed public acceptance tests (stage 2) drive
the running server.

| REQ | Proven by |
| --- | --- |
| REQ-001, REQ-002 | `tests/test_cli.py` (real process, default and custom port) |
| REQ-003, REQ-004, REQ-005, REQ-008, REQ-016–REQ-018, REQ-020, REQ-022, REQ-024 | `tests/test_app.py` |
| REQ-009, REQ-011, REQ-013–REQ-015, REQ-017 | `tests/test_filters.py` |
| REQ-006, REQ-007, REQ-010, REQ-012, REQ-019, REQ-021, REQ-023, REQ-025 | `tests/test_images.py` |
| REQ-026–REQ-033 | `tests/test_static.py` (structure, no external hosts) and browser evaluation in stage 5 |
| REQ-034 | README test in stage 6 |

## Risks

- **NLM speed (REQ-022).** skimage fast-mode NLM on a 1 MP RGB image with
  window 13×13 takes a few seconds; checked by a timed test in `test_app.py`.
- **Bilateral strength (REQ-013/014).** The default `sigma_color` 0.1 against
  noise σ = 0.08 must still gain 2 dB; `test_filters.py` measures it on the
  reference image.
- **Byte-identical output (REQ-011).** PNG/TIFF writers must not embed times;
  checked by posting twice.
- **Pixel limit before decode (REQ-021).** The limit is checked on the sizes the
  decoder will allocate: every PNG IHDR and JPEG frame header (more than one is
  unsupported), and the TIFF page and tile, which tifffile alone decodes.
  Pillow's decompression-bomb guard is not relied on.
