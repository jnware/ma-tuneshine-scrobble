"""The shine animation: a highlight sweeping across the artwork."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from PIL import Image

from tuneshine_scrobble.errors import ArtworkCancelledError

from .parameters import (
    ARTWORK_SIZE,
    FRAME_MS,
    LOOP_MS,
    MOTION_MS,
    SIZE,
    Parameters,
    Setting,
    fit_artwork,
    loop_frames,
    motion_frames,
)

# the config value that selects this animation
NAME: Final[str] = "shine"

# One loop holds the artwork still, then sweeps a highlight across it. An animated WebP
# can only loop as a whole, so the hold is part of the loop: the loop starts and ends on
# the untouched artwork, which keeps the repeat seamless and lets a track change show the
# new artwork before the sweep starts.
DEFAULTS: Final[Parameters] = {
    # how long the whole loop lasts, in milliseconds
    LOOP_MS: 10000,
    # how long the sweep itself takes; the rest of the loop holds the artwork still
    MOTION_MS: 800,
    # how long one sweeping frame stays on screen; the sweep is cut into 25 frames of
    # 32 ms, a little over 31 frames a second, so the highlight glides across
    FRAME_MS: 32,
    # half the width of the highlight band across its sweep, in pixels of the artwork
    SIZE: 20,
}

# the parameters a user may tune, and the range each may take
SETTINGS: Final[dict[str, Setting]] = {
    LOOP_MS: Setting(minimum=5000, maximum=30000, step=500, integer=True),
    MOTION_MS: Setting(minimum=400, maximum=2000, step=50, integer=True),
    SIZE: Setting(minimum=8.0, maximum=30.0, step=0.5),
}

# The highlight is a steep diagonal, its band line at this angle from horizontal, sweeping
# across the artwork along its perpendicular. The angle is not a setting: the highlight is
# cut for this one.
ANGLE_DEGREES: Final[int] = 75
_ANGLE_RADIANS = math.radians(ANGLE_DEGREES)
_NORMAL_X = math.sin(_ANGLE_RADIANS)
_NORMAL_Y = math.cos(_ANGLE_RADIANS)
_BAND_PEAK: Final[float] = 0.42
_CORE_PEAK: Final[float] = 0.42
# the bright core of the highlight is this fraction of the band's half width, so it widens
# with the band
_CORE_RATIO: Final[float] = 4.0 / 20.0
# The sweep starts this far into the artwork and ends this far from its far edge, so the
# first and last frames already carry a visible highlight. An animated WebP encoder folds
# frames it cannot tell apart into their neighbour, and a fade-in from nothing produces
# such frames: the sweep would lose animation time. The sine envelope still fades the
# highlight in and out, just not all the way to nothing.
_SWEEP_START: Final[float] = 0.10
_SWEEP_END: Final[float] = 0.95


def build(
    artwork: Image.Image,
    params: Parameters,
    is_cancelled: Callable[[], bool] | None = None,
) -> list[Image.Image]:
    """
    Build the frames of one shine loop.

    :param artwork: The artwork, of any size; it is fitted to the artwork size.
    :param params: The parameters of the animation.
    :param is_cancelled: A check for whether the frames are no longer wanted.
    :returns: The plain artwork followed by the sweeping frames.
    """
    image = fit_artwork(artwork, ARTWORK_SIZE)
    sweep = _Sweep(image, params[SIZE], _offsets(image.size))
    frames = motion_frames(params)
    motion: list[Image.Image] = []
    for index in range(frames):
        if is_cancelled is not None and is_cancelled():
            raise ArtworkCancelledError
        motion.append(sweep.frame(index, frames))
    return loop_frames(image.copy(), motion, params)


def _offsets(size: tuple[int, int]) -> tuple[float, ...]:
    """Return how far every pixel of an artwork of this size lies along the sweep axis."""
    return tuple(x * _NORMAL_X + y * _NORMAL_Y for y in range(size[1]) for x in range(size[0]))


@dataclass(frozen=True, slots=True)
class _Sweep:
    """The highlight band sweeping across one artwork, and how it is drawn."""

    image: Image.Image
    half_width: float
    # how far every pixel of the artwork lies along the sweep axis
    offsets: tuple[float, ...]

    @property
    def core_width(self) -> float:
        """Return the half width of the band's brighter core, in pixels."""
        return self.half_width * _CORE_RATIO

    def frame(self, index: int, frames: int) -> Image.Image:
        """
        Draw one frame of the sweep.

        :param index: Which frame of the sweep to draw.
        :param frames: How many frames the sweep is cut into.
        """
        progress = (index + 1) / (frames + 1)
        position = _SWEEP_START + (_SWEEP_END - _SWEEP_START) * progress
        offsets = self.offsets
        start = min(offsets)
        span = max(offsets) - start + 2 * self.half_width
        center = start - self.half_width + span * position
        mask = Image.new("L", self.image.size)
        mask.putdata(self._mask_values(offsets, center, math.sin(math.pi * progress)))
        white = Image.new("RGB", self.image.size, (255, 255, 255))
        return Image.composite(white, self.image, mask)

    def _mask_values(
        self, offsets: tuple[float, ...], center: float, amplitude: float
    ) -> list[int]:
        """Return the alpha of every pixel of the highlight band across the artwork."""
        peak = amplitude * 255
        values = []
        for offset in offsets:
            distance = abs(offset - center)
            if distance >= self.half_width:
                values.append(0)
                continue
            soft = _BAND_PEAK * (0.5 + 0.5 * math.cos(math.pi * distance / self.half_width))
            core = _CORE_PEAK * math.exp(-((distance / self.core_width) ** 2))
            values.append(round(min(1.0, soft + core) * peak))
        return values
