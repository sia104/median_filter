import json

import numpy as np
import pytest

from denoise.filters import FILTERS, ParamError, denoise, validate

# The Definitions table of spec/denoise-webapp/spec.md, written out independently.
SPEC_TABLE = {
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
NAMES = list(SPEC_TABLE)


def defaults(name):
    return {param: spec[3] for param, spec in SPEC_TABLE[name].items()}


def reference_noise(bits):
    """The spec's reference noise test image: (clean float image, noisy array)."""
    peak = 2**bits - 1
    row = np.r_[np.linspace(0.2, 0.8, 64), np.full(64, 0.5)]
    clean = np.tile(row * peak, (128, 1))
    noise = np.random.default_rng(7).normal(0, 0.08 * peak, clean.shape)
    dtype = np.uint8 if bits == 8 else np.uint16
    return clean, np.rint(np.clip(clean + noise, 0, peak)).astype(dtype)


def psnr(clean, observed, peak):
    mse = np.mean(np.square(clean.astype(np.float64) - observed))
    return 10 * np.log10(peak**2 / mse) if mse else float("inf")


# REQ-004: the table serialises to exactly the spec's parameter table.
def test_filters_table_serialises_as_the_spec_table():
    served = json.loads(json.dumps(FILTERS))
    assert [entry["name"] for entry in served] == NAMES
    for entry in served:
        assert set(entry) == {"name", "params"}
        assert {
            param["name"]: tuple(param[k] for k in ("type", "min", "max", "default"))
            for param in entry["params"]
        } == SPEC_TABLE[entry["name"]]
        assert all(len(param) == 5 for param in entry["params"])


# REQ-009
@pytest.mark.parametrize("name", NAMES)
def test_validate_fills_every_default_when_params_are_omitted(name):
    assert validate(name, {}) == defaults(name)


def test_validate_parses_form_strings_into_typed_values():
    params = validate("nlm", {"h": "0.25", "patch_size": "7", "patch_distance": "15"})
    assert params == {"h": 0.25, "patch_size": 7, "patch_distance": 15}
    assert type(params["patch_size"]) is int
    assert validate("gaussian", {"sigma": "3"}) == {"sigma": 3.0}


def test_validate_accepts_range_limits_and_ignores_other_fields():
    assert validate("median", {"size": "15", "sigma": "x", "filter": "median"}) == {
        "size": 15
    }
    assert validate("bilateral", {"sigma_color": "0.01", "sigma_spatial": "10"}) == {
        "sigma_color": 0.01,
        "sigma_spatial": 10.0,
    }


# REQ-016 (raised here, mapped to HTTP by the app)
def test_validate_names_an_unknown_filter():
    with pytest.raises(ParamError, match="wiener"):
        validate("wiener", {})


# REQ-017
@pytest.mark.parametrize(
    ("name", "param", "raw"),
    [
        ("median", "size", "4"),  # even
        ("median", "size", "1"),  # below minimum
        ("median", "size", "17"),  # above maximum
        ("median", "size", "3.5"),  # not an integer
        ("median", "size", "abc"),
        ("median", "size", ""),
        ("gaussian", "sigma", "0.05"),
        ("gaussian", "sigma", "10.5"),
        ("gaussian", "sigma", "nan"),
        ("gaussian", "sigma", "inf"),
        ("gaussian", "sigma", "one"),
        ("bilateral", "sigma_color", "1.5"),
        ("bilateral", "sigma_spatial", "0.4"),
        ("nlm", "h", "0"),
        ("nlm", "patch_size", "11"),
        ("nlm", "patch_distance", "0"),
        ("nlm", "patch_distance", "2.5"),
    ],
)
def test_validate_rejects_bad_values_naming_the_parameter(name, param, raw):
    with pytest.raises(ParamError, match=param):
        validate(name, {param: raw})


# REQ-013, REQ-014
@pytest.mark.parametrize("bits", [8, 16])
@pytest.mark.parametrize("name", NAMES)
def test_default_filters_gain_2db_on_the_reference_image(bits, name):
    clean, noisy = reference_noise(bits)
    filtered = denoise(noisy, name, defaults(name))
    assert filtered.dtype == noisy.dtype and filtered.shape == noisy.shape
    peak = 2**bits - 1
    assert psnr(clean, filtered, peak) - psnr(clean, noisy, peak) >= 2


# REQ-015
def test_median_size_3_gains_10db_on_salt_and_pepper():
    clean = np.full((128, 128), 128, dtype=np.uint8)
    noisy = clean.copy()
    rng = np.random.default_rng(3)
    indices = rng.choice(noisy.size, round(noisy.size * 0.05), replace=False)
    noisy.flat[indices] = rng.choice([0, 255], indices.size)
    filtered = denoise(noisy, "median", {"size": 3})
    assert psnr(clean, filtered, 255) - psnr(clean, noisy, 255) >= 10


# REQ-011
@pytest.mark.parametrize("name", NAMES)
def test_filtering_is_deterministic(name):
    _, noisy = reference_noise(8)
    rgb = np.stack([noisy, noisy[::-1], noisy[:, ::-1]], axis=-1)
    first = denoise(rgb, name, defaults(name))
    assert np.array_equal(first, denoise(rgb.copy(), name, defaults(name)))


# REQ-006: constant channels stay exactly constant, so rounding back is exact.
@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("dtype", [np.uint8, np.uint16])
def test_constant_channels_come_back_unchanged(name, dtype):
    pixels = np.empty((20, 30, 3), dtype=dtype)
    pixels[...] = np.array([1, 128, 254], dtype=dtype) * (
        257 if dtype == np.uint16 else 1
    )
    filtered = denoise(pixels, name, defaults(name))
    assert filtered.dtype == dtype
    np.testing.assert_array_equal(filtered, pixels)


# REQ-006: results are rounded to the nearest value, not truncated.
def test_fractional_results_round_to_nearest():
    # Tiles of [[101, 101], [101, 100]] average 100.75; heavy smoothing gives that.
    pixels = np.tile(np.array([[101, 101], [101, 100]], dtype=np.uint8), (40, 40))
    filtered = denoise(pixels, "gaussian", {"sigma": 10.0})
    assert np.all(filtered == 101)


# REQ-010
@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("channels", [2, 4])
def test_alpha_is_returned_unchanged_and_colour_is_filtered(name, channels):
    pixels = np.full((19, 27, channels), 90, dtype=np.uint8)
    alpha = np.random.default_rng(5).integers(0, 256, (19, 27), dtype=np.uint8)
    pixels[..., -1] = alpha
    pixels[9, 13, :-1] = 100
    filtered = denoise(pixels, name, defaults(name), has_alpha=True)
    np.testing.assert_array_equal(filtered[..., -1], alpha)
    assert np.all(filtered[9, 13, :-1] < 100)


# REQ-012: a linear 16-bit ramp survives Gaussian smoothing at full precision.
def test_16_bit_values_keep_full_precision():
    ramp = np.tile(np.arange(24_003, 24_048, dtype=np.uint16), (25, 1))
    filtered = denoise(ramp, "gaussian", {"sigma": 1.0})
    assert filtered.dtype == np.uint16
    # Away from the border, a Gaussian of a linear ramp is the ramp itself.
    np.testing.assert_allclose(filtered[:, 5:-5], ramp[:, 5:-5], atol=1)


def test_denoise_rejects_unsupported_pixel_arrays():
    with pytest.raises(ValueError, match="uint8 or uint16"):
        denoise(np.zeros((4, 4), dtype=np.float32), "median", {"size": 3})
    with pytest.raises(ValueError, match="alpha"):
        denoise(np.zeros((4, 4), dtype=np.uint8), "median", {"size": 3}, has_alpha=True)


# REQ-005, REQ-009: every parameter reaches its filter. Each value below differs
# from the default, and on the noisy reference image a larger smoothing value
# must leave less noise in the constant right half.
SMOOTHER = {
    ("median", "size"): 7,
    ("gaussian", "sigma"): 3.0,
    ("bilateral", "sigma_color"): 0.5,
    ("bilateral", "sigma_spatial"): 6.0,
    ("nlm", "h"): 0.3,
}
OTHER_VALUES = {
    **SMOOTHER,
    ("nlm", "patch_size"): 3,
    ("nlm", "patch_distance"): 2,
}


@pytest.mark.parametrize(
    ("name", "param"), OTHER_VALUES, ids=[f"{n}-{p}" for n, p in OTHER_VALUES]
)
def test_each_parameter_changes_the_result(name, param):
    _, noisy = reference_noise(8)
    value = OTHER_VALUES[name, param]
    assert value != defaults(name)[param]

    at_default = denoise(noisy, name, defaults(name))
    at_value = denoise(noisy, name, {**defaults(name), param: value})

    assert not np.array_equal(at_value, at_default)
    if (name, param) in SMOOTHER:
        flat = np.s_[8:-8, 72:-8]  # inside the constant half, away from edges
        assert at_value[flat].std() < at_default[flat].std()


def test_median_size_sets_the_window():
    # A 3x3 bright block: a 3x3 window at its centre sees 9 of 9 bright pixels and
    # keeps it; a 5x5 window sees 9 of 25 and erases it.
    pixels = np.zeros((15, 15), dtype=np.uint8)
    pixels[6:9, 6:9] = 255
    assert denoise(pixels, "median", {"size": 3})[7, 7] == 255
    assert denoise(pixels, "median", {"size": 5})[7, 7] == 0
