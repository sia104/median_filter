"""The four noise filters, their parameter table and parameter validation."""

import math
from collections.abc import Callable, Mapping
from typing import Literal, TypedDict

import cv2
import numpy as np
from scipy import ndimage
from skimage.restoration import denoise_nl_means

ParamType = Literal["odd integer", "integer", "float"]


class Param(TypedDict):
    name: str
    type: ParamType
    min: float
    max: float
    default: float


class Filter(TypedDict):
    name: str
    params: list[Param]


# The single source of the parameter table. `GET /api/filters` serves it as-is.
# "Fraction of full range" parameters apply to pixels scaled to [0, 1].
FILTERS: list[Filter] = [
    {
        "name": "median",
        "params": [
            {"name": "size", "type": "odd integer", "min": 3, "max": 15, "default": 3}
        ],
    },
    {
        "name": "gaussian",
        "params": [
            {"name": "sigma", "type": "float", "min": 0.1, "max": 10.0, "default": 1.0}
        ],
    },
    {
        "name": "bilateral",
        "params": [
            {
                "name": "sigma_color",
                "type": "float",
                "min": 0.01,
                "max": 1.0,
                "default": 0.1,
            },
            {
                "name": "sigma_spatial",
                "type": "float",
                "min": 0.5,
                "max": 10.0,
                "default": 2.0,
            },
        ],
    },
    {
        "name": "nlm",
        "params": [
            {"name": "h", "type": "float", "min": 0.01, "max": 1.0, "default": 0.1},
            {
                "name": "patch_size",
                "type": "odd integer",
                "min": 3,
                "max": 9,
                "default": 5,
            },
            {
                "name": "patch_distance",
                "type": "integer",
                "min": 1,
                "max": 15,
                "default": 6,
            },
        ],
    },
]

_BY_NAME = {entry["name"]: entry for entry in FILTERS}


class ParamError(ValueError):
    """An unknown filter or an invalid parameter value; the message names it."""


def validate(name: str, raw: Mapping[str, str]) -> dict[str, int | float]:
    """Parse the form strings for filter `name`'s parameters, filling defaults.

    Only the chosen filter's parameters are read; other keys are ignored.
    """
    entry = _BY_NAME.get(name)
    if entry is None:
        known = ", ".join(_BY_NAME)
        raise ParamError(f"Unknown filter {name!r}; choose one of {known}")
    return {
        param["name"]: _parse(param, raw[param["name"]])
        if param["name"] in raw
        else param["default"]
        for param in entry["params"]
    }


def _parse(param: Param, text: str) -> int | float:
    label = f"Parameter {param['name']!r}"
    limits = f"between {param['min']} and {param['max']}"
    try:
        value: int | float = float(text) if param["type"] == "float" else int(text)
    except ValueError:
        kind = "a number" if param["type"] == "float" else "an integer"
        raise ParamError(f"{label} must be {kind} {limits}, got {text!r}") from None
    if not param["min"] <= value <= param["max"]:  # NaN fails too
        raise ParamError(f"{label} must be {limits}, got {text!r}")
    if param["type"] == "odd integer" and value % 2 == 0:
        raise ParamError(f"{label} must be odd, got {text!r}")
    return value


def denoise(
    pixels: np.ndarray,
    name: str,
    params: Mapping[str, int | float],
    *,
    has_alpha: bool = False,
) -> np.ndarray:
    """Filter a uint8/uint16 image (H×W or H×W×C) with validated `params`.

    When `has_alpha` is true the last channel is alpha and is returned unchanged.
    The result has the input's shape and dtype.
    """
    if pixels.dtype not in (np.uint8, np.uint16):
        raise ValueError(f"pixels must be uint8 or uint16, not {pixels.dtype}")
    if has_alpha and (pixels.ndim != 3 or pixels.shape[2] < 2):
        raise ValueError("an alpha channel needs an H×W×C array with C >= 2")
    peak = np.iinfo(pixels.dtype).max
    planes = pixels if pixels.ndim == 3 else pixels[..., np.newaxis]
    colour = planes[..., :-1] if has_alpha else planes
    smoothed = _FILTER_FUNCTIONS[name](colour.astype(np.float32) / peak, params)
    restored = np.rint(np.clip(smoothed, 0.0, 1.0) * peak).astype(pixels.dtype)
    result = planes.copy()
    result[..., : restored.shape[2]] = restored
    return result.reshape(pixels.shape)


def _per_channel(
    filter_2d: Callable[[np.ndarray], np.ndarray], image: np.ndarray
) -> np.ndarray:
    return np.stack([filter_2d(image[..., c]) for c in range(image.shape[2])], axis=-1)


def _median(image: np.ndarray, params: Mapping[str, int | float]) -> np.ndarray:
    size = int(params["size"])
    return _per_channel(lambda plane: ndimage.median_filter(plane, size=size), image)


def _gaussian(image: np.ndarray, params: Mapping[str, int | float]) -> np.ndarray:
    sigma = params["sigma"]
    return _per_channel(lambda plane: ndimage.gaussian_filter(plane, sigma), image)


def _bilateral(image: np.ndarray, params: Mapping[str, int | float]) -> np.ndarray:
    sigma_color = float(params["sigma_color"])
    sigma_spatial = float(params["sigma_spatial"])
    diameter = 2 * math.ceil(2 * sigma_spatial) + 1
    return _per_channel(
        lambda plane: cv2.bilateralFilter(plane, diameter, sigma_color, sigma_spatial),
        image,
    )


def _nlm(image: np.ndarray, params: Mapping[str, int | float]) -> np.ndarray:
    smoothed = denoise_nl_means(
        image,
        patch_size=int(params["patch_size"]),
        patch_distance=int(params["patch_distance"]),
        h=float(params["h"]),
        fast_mode=True,
        channel_axis=-1,
    )
    return smoothed.reshape(image.shape)


_FILTER_FUNCTIONS: dict[
    str, Callable[[np.ndarray, Mapping[str, int | float]], np.ndarray]
] = {
    "median": _median,
    "gaussian": _gaussian,
    "bilateral": _bilateral,
    "nlm": _nlm,
}
