"""The camera focus animation: the artwork drifts out of focus and back, like autofocus."""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Final

from PIL import Image, ImageFilter

from tuneshine_scrobble.errors import ArtworkCancelledError

from .parameters import (
    ARTWORK_SIZE,
    FRAME_MS,
    LOOP_MS,
    MOTION_MS,
    SIZE,
    ZOOM,
    Parameters,
    Setting,
    fit_artwork,
    loop_frames,
    motion_frames,
)

# the config value that selects this animation
NAME: Final[str] = "focus"

# One loop holds the artwork sharp, then hunts for focus and settles on it again, like a
# camera lens moving in and out to find the subject.
DEFAULTS: Final[Parameters] = {
    LOOP_MS: 12000,
    # the hunt takes the last three seconds of the loop
    MOTION_MS: 3000,
    # the hunt is cut into 94 frames of 31 to 32 ms, a little over 31 frames a second
    FRAME_MS: 32,
    # the furthest the artwork drifts out of focus, as a blur radius in pixels at the
    # 64-pixel artwork size; deeper than about 3 and the artwork turns to blocks
    SIZE: 2.6,
    # the lens also breathes a little: at the blurriest point the view is this much closer
    # in, which, together with the blur, reads as the lens moving to find the focus
    ZOOM: 0.06,
}

# how far the turn at full blur is rounded off, as a fraction of the hunt's depth: enough
# to soften the corner without slowing the hunt to a stop there
_TURN_ROUNDING: Final[float] = 0.10


# the parameters a user may tune, and the range each may take
SETTINGS: Final[dict[str, Setting]] = {
    LOOP_MS: Setting(minimum=6000, maximum=30000, step=500, integer=True),
    MOTION_MS: Setting(minimum=1000, maximum=6000, step=250, integer=True),
    SIZE: Setting(minimum=1.0, maximum=4.0, step=0.1),
}


def build(
    artwork: Image.Image,
    params: Parameters,
    is_cancelled: Callable[[], bool] | None = None,
) -> list[Image.Image]:
    """
    Build the frames of one camera focus loop.

    :param artwork: The artwork, of any size; it is fitted to the artwork size.
    :param params: The parameters of the animation.
    :param is_cancelled: A check for whether the frames are no longer wanted.
    :returns: The sharp artwork followed by the hunting frames.
    """
    image = fit_artwork(artwork, ARTWORK_SIZE)
    blur = params[SIZE]
    zoom = params[ZOOM]
    frames = motion_frames(params)
    hunt = []
    for index in range(frames):
        if is_cancelled is not None and is_cancelled():
            raise ArtworkCancelledError
        progress = (index + 1) / (frames + 1)
        depth = _hunt_depth(progress)
        frame = _zoom(image, 1 + zoom * depth) if zoom else image.copy()
        hunt.append(frame.filter(ImageFilter.GaussianBlur(blur * depth)))
    return loop_frames(image.copy(), hunt, params)


def _hunt_depth(progress: float) -> float:
    """
    Return how far out of focus the lens is part way through the hunt, from 0 to 1.

    The lens slews out at a steady speed and comes back, like a focus motor, with the
    turnaround rounded off rather than a hard corner. A smooth ease in and out would
    stand still at full blur for several frames, which the encoder then folds into one
    long hold: the picture would freeze rather than keep hunting.

    :param progress: How far through the hunt, from 0 (in focus) to 1 (in focus again).
    """
    triangle = 1 - abs(2 * progress - 1)
    return triangle - _TURN_ROUNDING * math.sin(math.pi * triangle) ** 4


def _zoom(image: Image.Image, scale: float) -> Image.Image:
    """Return the image scaled about its middle, cropping back to the same size."""
    width, height = image.size
    center_x, center_y = (width - 1) / 2, (height - 1) / 2
    inverse = 1 / scale
    return image.transform(
        (width, height),
        Image.Transform.AFFINE,
        (
            inverse,
            0,
            center_x - center_x * inverse,
            0,
            inverse,
            center_y - center_y * inverse,
        ),
        resample=Image.Resampling.BICUBIC,
    )
