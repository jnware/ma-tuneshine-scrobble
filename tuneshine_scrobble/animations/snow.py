"""The snowing animation: small flakes drifting down over the artwork, forever."""

from __future__ import annotations

import math
from typing import Final

from PIL import Image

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
_FLAKE_PEAK: Final[float] = 0.92


def build(artwork: Image.Image, params: Parameters) -> list[Image.Image]:
    """
    Build the frames of one snowing loop.

    :param artwork: The artwork, of any size; it is fitted to the artwork size.
    :param params: The parameters of the animation.
    :returns: Every frame of one loop.
    """
    image = fit_artwork(artwork, ARTWORK_SIZE)
    size = image.size
    flakes = _make_flakes(size, int(params[COUNT]), params[SIZE])
    white = Image.new("RGB", size, (255, 255, 255))
    frames = motion_frames(params)
    snow: list[Image.Image] = []
    for index in range(frames):
        mask = Image.new("L", size)
        mask.putdata(_snow_values(size, flakes, index / frames))
        snow.append(Image.composite(white, image, mask))
    return snow


def _make_flakes(
    size: tuple[int, int], count: int, max_radius: float
) -> list[tuple[float, float, float, float, float]]:
    """
    Return the fixed snowflakes of one loop.

    Each flake is ``(phase_x, spin_start, fall_speed, radius, drift)``: where across the
    artwork it starts, how far around its cycle it starts, how many cycles it falls per
    loop, its size, and how far it sways side to side.

    :param size: The artwork size in pixels.
    :param count: How many flakes to draw.
    :param max_radius: The radius of the widest flake, in pixels.
    """
    min_radius = max_radius * _MIN_FLAKE_RATIO
    flakes: list[tuple[float, float, float, float, float]] = []
    for index in range(count):
        # a fixed spread: no two flakes share a column, a speed or a size, so the snow
        # never pulses in step and the loop has no visible repetition
        phase_x = ((index * 37) % size[0]) + ((index * 13) % 7) / 7
        spin_start = (index * 53) % 100 / 100
        # whole cycles per loop, so every flake returns to where it started
        fall_speed = float(1 + (index * 7) % 3)
        radius = min_radius + (index * 31 % 100) / 100 * (max_radius - min_radius)
        drift = (index * 17) % 9 / 9 * (0.5 if index % 2 else -0.5)
        flakes.append((phase_x, spin_start, fall_speed, radius, drift))
    return flakes


def _snow_values(
    size: tuple[int, int],
    flakes: list[tuple[float, float, float, float, float]],
    progress: float,
) -> list[int]:
    """Return the alpha of every pixel of the snow at a point in the loop."""
    width, height = size
    values = [0.0] * (width * height)
    for phase_x, spin_start, fall_speed, radius, drift in flakes:
        cycle = (spin_start + fall_speed * progress) % 1
        center_x = phase_x + drift * width * 0.08 * math.sin(2 * math.pi * cycle)
        center_y = cycle * height
        reach = math.ceil(radius * 2.5)
        for pixel_y in range(
            max(0, math.floor(center_y - reach)), min(height, math.ceil(center_y + reach) + 1)
        ):
            for pixel_x in range(math.floor(center_x - reach), math.ceil(center_x + reach) + 1):
                # the flake drifts across the artwork's width, so its columns wrap
                delta_x = pixel_x + 0.5 - center_x
                delta_y = pixel_y + 0.5 - center_y
                distance = math.hypot(delta_x, delta_y)
                value = _FLAKE_PEAK * math.exp(-((distance / radius) ** 2) * 2.2)
                index = pixel_y * width + pixel_x % width
                values[index] = max(values[index], value)
    return [round(min(1.0, value) * 255) for value in values]
