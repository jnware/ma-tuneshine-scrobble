"""The snowing animation: small flakes drifting down over the artwork, forever."""

from __future__ import annotations

import math
import random
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from PIL import Image

from tuneshine_scrobble.errors import ArtworkCancelledError

from .parameters import (
    ARTWORK_SIZE,
    COUNT,
    FRAME_MS,
    LOOP_MS,
    MOTION_MS,
    SIZE,
    Parameters,
    Setting,
    fit_artwork,
    motion_frames,
)

# the config value that selects this animation
NAME: Final[str] = "snow"

# Snow falls without pausing: every frame moves every flake, and the loop closes because
# each flake is placed on a fixed vertical cycle, so a flake leaving the bottom is the
# same flake that appears again at the top. A full cycle of the slowest flake is the loop.
DEFAULTS: Final[Parameters] = {
    LOOP_MS: 10000,
    # the snow never rests; the fall takes the whole loop
    MOTION_MS: 10000,
    FRAME_MS: 100,
    # the widest flake's radius, in pixels of the 64-pixel artwork
    SIZE: 1.15,
    COUNT: 28,
}

# the parameters a user may tune, and the range each may take
SETTINGS: Final[dict[str, Setting]] = {
    SIZE: Setting(minimum=1.0, maximum=2.0, step=0.05),
    COUNT: Setting(minimum=8, maximum=60, step=1, integer=True),
}

# the smallest flake is this fraction of the widest, so flakes vary in size but never
# vanish or outgrow the largest one the SIZE setting asks for
_MIN_FLAKE_RATIO: Final[float] = 0.48
# a flake's brightness varies from this fraction of the peak to the peak itself, which
# reads as depth: the dimmer flakes look further away
_MIN_FLAKE_BRIGHTNESS: Final[float] = 0.55
_FLAKE_PEAK: Final[float] = 0.92
# the seed of the flake layout. It never changes, so the same artwork always gets the same
# snowfall, and the cache holds on to it.
_LAYOUT_SEED: Final[int] = 0x5F0A

# Each flake falls a whole number of times per loop so the loop closes on itself. The
# speeds are spread so the snow never moves as one sheet, and the sway and wobble make
# every flake wander instead of dropping in a straight line.
_FALL_SPEEDS: Final[tuple[int, ...]] = (1, 1, 1, 2, 2, 2, 3, 3, 4)
# the number of side to side swings a flake makes per fall, and how far it swings in pixels
_SWAY_CYCLES: Final[tuple[int, ...]] = (1, 1, 2, 2, 3)
_MIN_SWAY: Final[float] = 1.5
_MAX_SWAY: Final[float] = 5.0
# a second, slower sway across the whole loop, so the wobble does not repeat each fall
_MIN_DRIFT: Final[float] = 0.8
_MAX_DRIFT: Final[float] = 2.6
_DRIFT_CYCLES: Final[tuple[int, ...]] = (1, 2, 3)
# the fall itself is not perfectly steady: the flake eases and quickens on its way down,
# by up to this fraction of the artwork height, in a whole number of waves per loop
_MAX_WOBBLE: Final[float] = 0.018
_WOBBLE_CYCLES: Final[tuple[int, ...]] = (2, 3, 4)
# a slight twinkle: the flake's brightness breathes by this fraction, in a whole number
# of waves per loop
_TWINKLE_DEPTH: Final[float] = 0.18
_TWINKLE_CYCLES: Final[tuple[int, ...]] = (1, 2, 3)


@dataclass(frozen=True, slots=True)
class _Flake:
    """One snowflake: where it starts, how fast it falls and how it wanders on the way."""

    start_x: float
    start_y: float
    falls_per_loop: int
    radius: float
    brightness: float
    sway: float
    sway_cycles: int
    sway_phase: float
    drift: float
    drift_cycles: int
    drift_phase: float
    wobble: float
    wobble_cycles: int
    wobble_phase: float
    twinkle_cycles: int
    twinkle_phase: float


def build(
    artwork: Image.Image,
    params: Parameters,
    is_cancelled: Callable[[], bool] | None = None,
) -> list[Image.Image]:
    """
    Build the frames of one snowing loop.

    :param artwork: The artwork, of any size; it is fitted to the artwork size.
    :param params: The parameters of the animation.
    :param is_cancelled: A check for whether the frames are no longer wanted.
    :returns: Every frame of one loop.
    """
    image = fit_artwork(artwork, ARTWORK_SIZE)
    width, height = image.size
    flakes = _make_flakes(width, height, int(params[COUNT]), params[SIZE])
    white = Image.new("RGB", image.size, (255, 255, 255))
    frames = motion_frames(params)
    snow: list[Image.Image] = []
    for index in range(frames):
        if is_cancelled is not None and is_cancelled():
            raise ArtworkCancelledError
        mask = Image.new("L", image.size)
        mask.putdata(_snow_values(width, height, flakes, index / frames))
        snow.append(Image.composite(white, image, mask))
    return snow


def _make_flakes(width: int, height: int, count: int, max_radius: float) -> list[_Flake]:
    """
    Return the fixed snowflakes of one loop.

    The layout is random but spread out: the flakes start on a jittered grid over the
    whole artwork, so they never bunch up on one side or fall in a line, and every flake
    gets its own speed, size, brightness, sway and wobble.

    :param width: The artwork width in pixels.
    :param height: The artwork height in pixels.
    :param count: How many flakes to draw.
    :param max_radius: The radius of the widest flake, in pixels.
    """
    # a seeded generator keeps the layout repeatable; it is a picture, not a secret
    rng = random.Random(_LAYOUT_SEED)  # noqa: S311
    min_radius = max_radius * _MIN_FLAKE_RATIO
    min_brightness = _FLAKE_PEAK * _MIN_FLAKE_BRIGHTNESS

    # the columns and the starting heights each hold one flake per slot of a grid, each
    # nudged off its slot by a random amount, so no two flakes share a line
    columns = _stratified(rng, width, count)
    rows = _stratified(rng, height, count)
    rng.shuffle(columns)
    rng.shuffle(rows)
    flakes: list[_Flake] = []
    for column, row in zip(columns, rows, strict=True):
        flakes.append(
            _Flake(
                start_x=column,
                start_y=row / height,
                falls_per_loop=rng.choice(_FALL_SPEEDS),
                radius=rng.uniform(min_radius, max_radius),
                brightness=rng.uniform(min_brightness, _FLAKE_PEAK),
                sway=rng.uniform(_MIN_SWAY, _MAX_SWAY),
                sway_cycles=rng.choice(_SWAY_CYCLES),
                sway_phase=rng.random(),
                drift=rng.uniform(_MIN_DRIFT, _MAX_DRIFT),
                drift_cycles=rng.choice(_DRIFT_CYCLES),
                drift_phase=rng.random(),
                wobble=rng.uniform(0.0, _MAX_WOBBLE),
                wobble_cycles=rng.choice(_WOBBLE_CYCLES),
                wobble_phase=rng.random(),
                twinkle_cycles=rng.choice(_TWINKLE_CYCLES),
                twinkle_phase=rng.random(),
            )
        )
    return flakes


def _stratified(rng: random.Random, span: int, count: int) -> list[float]:
    """
    Return one random position per slot of an evenly spaced grid over a span.

    Placing the points this way spreads them over the whole span without the lines that
    evenly spaced positions would draw, and without the gaps and bunches that plain
    random points leave behind.

    :param rng: The random source the jitter comes from.
    :param span: The width or height of the artwork, in pixels.
    :param count: How many positions to return.
    """
    step = span / count
    return [(index + rng.random()) * step for index in range(count)]


def _flake_position(
    width: int, height: int, flake: _Flake, progress: float
) -> tuple[float, float, float]:
    """Return where a flake is, and how bright it is, partway through the loop."""
    cycle = (flake.start_y + flake.falls_per_loop * progress) % 1.0
    # the flake sways side to side once or twice per fall, and drifts on a slower wave over
    # the whole loop, so its path curves and never repeats a straight drop
    x = flake.start_x
    x += flake.sway * math.sin(2 * math.pi * (flake.sway_cycles * cycle + flake.sway_phase))
    x += flake.drift * math.sin(2 * math.pi * (flake.drift_cycles * progress + flake.drift_phase))
    # and it eases and quickens on the way down instead of falling at a steady rate
    y = (
        cycle
        + flake.wobble * math.sin(2 * math.pi * (flake.wobble_cycles * cycle + flake.wobble_phase))
    ) * height
    twinkle = flake.brightness * (
        1
        + _TWINKLE_DEPTH
        * math.sin(2 * math.pi * (flake.twinkle_cycles * progress + flake.twinkle_phase))
    )
    return x % width, y, twinkle


def _snow_values(width: int, height: int, flakes: list[_Flake], progress: float) -> list[int]:
    """Return the alpha of every pixel of the snow at a point in the loop."""
    values = [0.0] * (width * height)
    exp = math.exp
    for flake in flakes:
        center_x, center_y, brightness = _flake_position(width, height, flake, progress)
        radius = flake.radius
        reach = math.ceil(radius * 2.5)
        falloff = -2.2 / (radius * radius)
        y_start = max(0, math.floor(center_y - reach))
        y_end = min(height, math.ceil(center_y + reach) + 1)
        x_start = math.floor(center_x - reach)
        x_end = math.ceil(center_x + reach) + 1
        for pixel_y in range(y_start, y_end):
            delta_y_squared = (pixel_y + 0.5 - center_y) ** 2
            row = pixel_y * width
            for pixel_x in range(x_start, x_end):
                delta_x = pixel_x + 0.5 - center_x
                value = brightness * exp((delta_x * delta_x + delta_y_squared) * falloff)
                # the flake drifts across the artwork's width, so its columns wrap
                index = row + pixel_x % width
                values[index] = max(values[index], value)
    return [round(min(1.0, value) * 255) for value in values]
