"""The shine animation: a highlight sweeping across the artwork."""

from __future__ import annotations

import math
from typing import Final

from PIL import Image

# the config value that selects this animation
NAME: Final[str] = "shine"

# One loop holds the artwork first, then sweeps a highlight across it. An animated WebP can
# only loop as a whole, so the hold is part of the loop: the loop starts and ends on the
# untouched artwork, which keeps the repeat seamless and lets a track change show the new
# artwork before the sweep starts.
LOOP_MS: Final[int] = 10000
SWEEP_FRAMES: Final[int] = 20
SWEEP_FRAME_MS: Final[int] = 40
REST_MS: Final[int] = LOOP_MS - SWEEP_FRAMES * SWEEP_FRAME_MS

# The highlight is a wide soft band with a brighter core. It is a steep diagonal, its band
# line at 75 degrees from horizontal, sweeping across the artwork along its perpendicular.
ANGLE_DEGREES: Final[int] = 75
_ANGLE_RADIANS = math.radians(ANGLE_DEGREES)
_NORMAL_X = math.sin(_ANGLE_RADIANS)
_NORMAL_Y = math.cos(_ANGLE_RADIANS)
_BAND_HALF_WIDTH = 20.0
_BAND_PEAK = 0.42
_CORE_WIDTH = 4.0
_CORE_PEAK = 0.42
# The sweep starts this far into the artwork and ends this far from its far edge, so the
# first and last frames already carry a visible highlight. An animated WebP encoder folds
# frames it cannot tell apart into their neighbour, and a fade-in from nothing produces
# such frames: the sweep would lose animation time. The sine envelope still fades the
# highlight in and out, just not all the way to nothing.
_SWEEP_START = 0.10
_SWEEP_END = 0.95


def build(image: Image.Image) -> tuple[list[Image.Image], list[int]]:
    """
    Build the frames of one shine loop for an artwork image.

    :param image: The 64x64 artwork to sweep the highlight across.
    :returns: The plain artwork followed by the sweeping frames, and how long every
        frame stays on screen in milliseconds.
    """
    size = image.size
    offsets = _sweep_offsets(size)
    start = min(offsets)
    span = max(offsets) - start + 2 * _BAND_HALF_WIDTH
    white = Image.new("RGB", size, (255, 255, 255))
    frames = [image.copy()]
    for index in range(SWEEP_FRAMES):
        progress = (index + 1) / (SWEEP_FRAMES + 1)
        position = _SWEEP_START + (_SWEEP_END - _SWEEP_START) * progress
        center = start - _BAND_HALF_WIDTH + span * position
        mask = Image.new("L", size)
        mask.putdata(_mask_values(offsets, center, math.sin(math.pi * progress)))
        frames.append(Image.composite(white, image, mask))
    return frames, [REST_MS, *([SWEEP_FRAME_MS] * SWEEP_FRAMES)]


def _sweep_offsets(size: tuple[int, int]) -> tuple[float, ...]:
    """Return how far every pixel lies along the axis the highlight sweeps on."""
    return tuple(x * _NORMAL_X + y * _NORMAL_Y for y in range(size[1]) for x in range(size[0]))


def _mask_values(offsets: tuple[float, ...], center: float, amplitude: float) -> list[int]:
    """Return the alpha of every pixel of a highlight band centered across the artwork."""
    peak = amplitude * 255
    values = []
    for offset in offsets:
        distance = abs(offset - center)
        if distance >= _BAND_HALF_WIDTH:
            values.append(0)
            continue
        band = _BAND_PEAK * (0.5 + 0.5 * math.cos(math.pi * distance / _BAND_HALF_WIDTH))
        core = _CORE_PEAK * math.exp(-((distance / _CORE_WIDTH) ** 2))
        values.append(round(min(1.0, band + core) * peak))
    return values
