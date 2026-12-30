"""The panning animation: a zoomed view of the artwork drifting in a slow circle."""

from __future__ import annotations

import math
from typing import Final

from PIL import Image

# the config value that selects this animation
NAME: Final[str] = "pan"

# One slow lap per loop, moving clockwise from the top of the artwork.
LOOP_MS: Final[int] = 10000
FRAMES: Final[int] = 50
FRAME_MS: Final[int] = LOOP_MS // FRAMES

# The artwork is enlarged this far before the crop window looks at it, so the view is
# tighter than the full cover and has room to travel. At 64 pixels that makes a
# 108-pixel source, with a 64-pixel window riding around its middle.
ZOOM: Final[float] = 1.7


def build(image: Image.Image) -> tuple[list[Image.Image], list[int]]:
    """
    Build the frames of one panning loop for an artwork image.

    :param image: The 64x64 artwork to zoom into and pan across.
    :returns: Every frame of one lap, and how long each stays on screen.
    """
    size = image.size
    source_size = int(size[0] * ZOOM)
    source = image.resize((source_size, source_size), Image.Resampling.LANCZOS)
    # the window rides a circle around the middle of the source. Its radius is how far
    # the window can travel and still touch each edge of the source: half of the
    # difference between the two sizes. So the view reaches the edges but never turns to
    # see the corners.
    radius = (source_size - size[0]) / 2
    center = (source_size / 2, source_size / 2)
    frames = []
    for index in range(FRAMES):
        # clockwise from the top: angle 0 puts the window at top-center
        angle = 2 * math.pi * index / FRAMES
        window_center = (
            center[0] + radius * math.sin(angle),
            center[1] - radius * math.cos(angle),
        )
        left = window_center[0] - size[0] / 2
        top = window_center[1] - size[1] / 2
        frames.append(
            source.transform(
                size,
                Image.Transform.AFFINE,
                (1, 0, left, 0, 1, top),
                resample=Image.Resampling.BICUBIC,
            )
        )
    return frames, [FRAME_MS] * FRAMES
