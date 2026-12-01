# Denoise web app

## Goal

A locally run web application for image noise reduction. A user starts the server
with one command, opens the page in a browser, uploads a photo or a 16-bit
greyscale TIFF, picks one of four classic filters (median, Gaussian, bilateral,
non-local means), tunes its parameters, compares the original and filtered image
side by side, and downloads the full-fidelity result. The same operations are
available through an HTTP API that the page itself uses. Everything runs on the
CPU, with no accounts, no model downloads and no stored images.

## Definitions

- **Supported image**: a single-image file in one of these forms:
  - PNG, 8 bits per sample: greyscale, greyscale with alpha, RGB or RGBA.
  - JPEG, 8 bits per sample: greyscale or RGB.
  - TIFF, single page, greyscale, 8 or 16 bits per sample (uncompressed or
    lossless-compressed).
- **Full range**: 255 for 8-bit images, 65535 for 16-bit images.
- **Filters and parameters** (name, type, minimum, maximum, default):

  | Filter | Parameter | Type | Min | Max | Default |
  | --- | --- | --- | --- | --- | --- |
  | `median` | `size` | odd integer | 3 | 15 | 3 |
  | `gaussian` | `sigma` | float | 0.1 | 10.0 | 1.0 |
  | `bilateral` | `sigma_color` | float, fraction of full range | 0.01 | 1.0 | 0.1 |
  | `bilateral` | `sigma_spatial` | float, pixels | 0.5 | 10.0 | 2.0 |
  | `nlm` | `h` | float, fraction of full range | 0.01 | 1.0 | 0.1 |
  | `nlm` | `patch_size` | odd integer | 3 | 9 | 5 |
  | `nlm` | `patch_distance` | integer | 1 | 15 | 6 |

- **Reference noise test**: a 128×128 clean image made of a horizontal linear
  gradient from 20% to 80% of full range on the left half and a constant 50%
  of full range on the right half, with zero-mean Gaussian noise of standard
  deviation 8% of full range added and clipped to the valid range. PSNR is
  measured against the clean image using the full range as the peak value.

## Requirements

### Server

- REQ-001: When the documented start command is run with no options, the server shall listen for HTTP on 127.0.0.1 port 8000.
- REQ-002: Where `--host` and `--port` options are given to the start command, the server shall listen on that host and port instead.
- REQ-003: When a client sends `GET /`, the server shall respond with status 200 and the HTML page of the web app.

### HTTP API

- REQ-004: When a client sends `GET /api/filters`, the server shall respond with status 200 and a JSON array with one object per filter, each holding the filter `name` and a `params` array whose items give the parameter `name`, `type`, `min`, `max` and `default` exactly as in the Definitions table.
- REQ-005: When a client sends `POST /api/denoise` as multipart form data with a supported image in field `image`, a filter name in field `filter` and optional parameter fields named as in the Definitions table, the server shall respond with status 200 and the filtered image.
- REQ-006: When the server returns a filtered image from `POST /api/denoise`, the image shall have the same width, height, channel count and bits per sample as the uploaded image.
- REQ-007: When the uploaded image is a PNG or a JPEG, the server shall return the filtered image as PNG with `Content-Type: image/png`; when it is a TIFF, the server shall return it as TIFF with `Content-Type: image/tiff`.
- REQ-008: When the server returns a filtered image, the response shall carry a `Content-Disposition: attachment` header whose filename is the uploaded file's stem, an underscore, the filter name and the output extension (`.png` or `.tif`), for example `scan_median.tif`.
- REQ-009: If a parameter field of the chosen filter is omitted, then the server shall use that parameter's default value.
- REQ-010: When the uploaded image has an alpha channel, the server shall return the alpha channel unchanged and filter only the colour or grey channels.
- REQ-011: When the same image, filter and parameters are posted twice, the server shall return byte-identical responses.
- REQ-012: When a 16-bit TIFF is filtered, the server shall keep 16-bit precision so that the returned image can hold values above 255.

### Noise reduction quality

- REQ-013: When the 8-bit reference noise test image is posted with each of the four filters at default parameters, the PSNR of the returned image shall exceed the PSNR of the noisy input by at least 2 dB.
- REQ-014: When the 16-bit reference noise test image is posted as a TIFF with each of the four filters at default parameters, the PSNR of the returned image shall exceed the PSNR of the noisy input by at least 2 dB.
- REQ-015: When an 8-bit greyscale 128×128 image of constant value 128 with 5% of its pixels set to 0 or 255 (salt-and-pepper noise) is posted with filter `median` and `size` 3, the PSNR of the returned image against the clean image shall be at least 10 dB higher than that of the noisy input.

### Errors and limits

- REQ-016: If the `filter` field names no known filter, then the server shall respond with status 400 and a JSON body `{"error": "<message>"}` whose message names the unknown filter.
- REQ-017: If a parameter value is not a number, is outside its range, or is even where the table requires an odd integer, then the server shall respond with status 400 and a JSON body `{"error": "<message>"}` whose message names the parameter.
- REQ-018: If the `image` field is missing, then the server shall respond with status 400 and a JSON body `{"error": "<message>"}`.
- REQ-019: If the uploaded file is not a supported image, including a multi-page TIFF, an RGB TIFF, a 16-bit PNG or a file that cannot be decoded, then the server shall respond with status 415 and a JSON body `{"error": "<message>"}`.
- REQ-020: If the uploaded file is larger than 25 MiB, then the server shall respond with status 413 and a JSON body `{"error": "<message>"}`.
- REQ-021: If the uploaded image has more than 40,000,000 pixels, then the server shall respond with status 413 and a JSON body `{"error": "<message>"}` without filtering it.
- REQ-022: When a 1024×1024 RGB 8-bit PNG is posted with any one filter at default parameters, the server shall respond within 15 seconds on a 4-core x86-64 machine.

### Display previews

- REQ-023: When a client sends `POST /api/preview` with a supported image in field `image`, the server shall respond with status 200 and an 8-bit PNG of the same width and height for display in a browser.
- REQ-024: When a client sends `POST /api/denoise` with the additional form field `output` set to `preview`, the server shall respond with an 8-bit PNG display rendering of the filtered image instead of the full-fidelity file.
- REQ-025: When a preview is made from a 16-bit image, the server shall map the original image's minimum value to 0 and its maximum value to 255 linearly, using the same mapping for the original's preview and the filtered image's preview.

### Web page

- REQ-026: The web page shall let the user choose an image either with a file picker or by dragging a file onto a drop area.
- REQ-027: The web page shall let the user select one of the filters listed by `GET /api/filters` and shall show one input per parameter of the selected filter, pre-filled with its default and limited to its minimum and maximum.
- REQ-028: When the user chooses an image, the web page shall show its preview from `POST /api/preview`.
- REQ-029: When the user activates the Apply control, the web page shall show the original preview and the filtered preview side by side.
- REQ-030: While a request to the server is in progress, the web page shall show a busy indicator and disable the Apply control.
- REQ-031: If the server responds to a request with an error status, then the web page shall show the `error` message from the response body.
- REQ-032: When a filtered result is shown and the user activates the Download control, the browser shall save the full-fidelity filtered image with the filename from REQ-008.
- REQ-033: The web page shall work from the local server alone, loading no scripts, styles or fonts from other hosts.

### Documentation

- REQ-034: The README shall give the commands to install dependencies, start the server, open the web app and run the tests.

## Out of scope

- Neural or other learned denoisers.
- A command-line batch tool.
- Multi-page TIFF stacks, volumes, video, 16-bit colour images and 16-bit PNG.
- Public deployment, user accounts, authentication and rate limiting.
- Preserving EXIF or other metadata.
- Storing uploaded or filtered images on the server after a response.

## Assumptions

- The app is used by one person at a time on their own machine or LAN.
- Filters run on the CPU in Python; no GPU is assumed.
- Colour images are filtered per channel in their stored colour space unless a
  filter's standard colour form is used (for example non-local means on colour
  images); either way REQ-006 and REQ-013 hold.
- JPEG inputs come back as PNG to avoid adding new compression artefacts.

## Risks

- Non-local means is the slowest filter; REQ-022 bounds its time on a 1-megapixel
  image, and large images may take longer than 15 seconds.
- Binding to a non-loopback host with `--host` exposes an unauthenticated service
  on the network; the README must warn about this.
