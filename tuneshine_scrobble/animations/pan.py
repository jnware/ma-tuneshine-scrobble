"""The panning animation: a zoomed view of the artwork drifting in a slow circle."""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Final

from PIL import Image

from tuneshine_scrobble.errors import ArtworkCancelledError

from .parameters import (
    ARTWORK_SIZE,
    FRAME_MS,
    LOOP_MS,
    MOTION_MS,
    SOURCE_SIZE,
    ZOOM,
    Parameters,
    Setting,
    fit_artwork,
    motion_frames,
)

# the config value that selects this animation
NAME: Final[str] = "pan"

# One slow lap per loop, moving clockwise from the top of the artwork.
DEFAULTS: Final[Parameters] = {
    LOOP_MS: 10000,
    # the lap takes the whole loop; the view never rests
    MOTION_MS: 10000,
    # As with the disc, a fine cut keeps the motion continuous: 312 frames of 32 ms give
    # a 1.15 degree step around the circle at a little over 31 frames a second, so the
    # view glides instead of jumping.
    FRAME_MS: 32,
    # The artwork is enlarged this far before the view looks at it, so the view is tighter
    # than the full cover and has room to travel. At the 64-pixel artwork size that makes
    # a 108-pixel image, with a 64-pixel view riding around its middle.
    ZOOM: 1.7,
}

# the parameters a user may tune, and the range each may take
SETTINGS: Final[dict[str, Setting]] = {
    LOOP_MS: Setting(minimum=4000, maximum=30000, step=500, integer=True),
    ZOOM: Setting(minimum=1.0, maximum=2.0, step=0.05),
}


def build(
    artwork: Image.Image,
    params: Parameters,
    is_cancelled: Callable[[], bool] | None = None,
) -> list[Image.Image]:
    """
    Build the frames of one panning loop.

    The view is cut from the artwork at its full resolution and only shrunk to the
    artwork size at the end, so the zoomed picture is real detail of the cover and not an
    upscaled 64-pixel thumbnail. The view yellow box stays 64 pixels throughout.

    :param artwork: The artwork, of any size; it is cropped square at its own resolution.
    :param params: The parameters of the animation.
    :param is_cancelled: A check for whether the frames are no longer wanted.
    :returns: Every frame of one lap.
    """
    view = ARTWORK_SIZE
    zoom = params[ZOOM]
    # the artwork as the view sees it: the 64-pixel artwork enlarged by the zoom
    enlarged = view * zoom
    source_size = max(round(enlarged), min(artwork.size), SOURCE_SIZE)
    source = fit_artwork(artwork, source_size)
    # how many source pixels one pixel of the enlarged artwork covers
    scale = source_size / enlarged
    # the window rides a circle around the middle of the enlarged artwork. Its radius is
    # half of the room the zoom leaves: it reaches the edges but never the corners.
    radius = (enlarged - view) / 2
    center = enlarged / 2

    frames = motion_frames(params)
    lap: list[Image.Image] = []
    for index in range(frames):
        if is_cancelled is not None and is_cancelled():
            raise ArtworkCancelledError
        # clockwise from the top: angle 0 puts the view at top-center
        angle = 2 * math.pi * index / frames
        window_center_x = center + radius * math.sin(angle)
        window_center_y = center - radius * math.cos(angle)
        left = (window_center_x - view / 2) * scale
        top = (window_center_y - view / 2) * scale
        lap.append(
            source.transform(
                (view, view),
                Image.Transform.AFFINE,
                (scale, 0, left, 0, scale, top),
                resample=Image.Resampling.BILINEAR,
            )
        )
    return lap
