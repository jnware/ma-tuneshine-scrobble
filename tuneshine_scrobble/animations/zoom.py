"""The center zoom animation: the view zooms in, and a tiny copy of the cover grows to fill it."""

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
    REST_MS,
    SIZE,
    SOURCE_SIZE,
    ZOOM,
    Parameters,
    Setting,
    fit_artwork,
    loop_frames,
    motion_frames,
)

# the config value that selects this animation
NAME: Final[str] = "zoom"

# One loop zooms steadily into the middle of the artwork. Once the view has been enlarged
# about twice, a tiny copy of the whole cover fades in at the centre and grows as the zoom
# carries on, until it fills the frame again and the loop rests on the plain artwork before
# it starts over.
DEFAULTS: Final[Parameters] = {
    LOOP_MS: 10000,
    # the loop rests on the full artwork, at the start, for this long; 0 zooms without pausing
    REST_MS: 0,
    # a fine cut keeps the motion continuous: 312 frames of 32 ms, a little over 31 frames
    # a second, so the zoom glides instead of jumping
    FRAME_MS: 32,
    # how far the view is enlarged by the end of the loop; the copy appears once the zoom
    # reaches the 2x marked below
    ZOOM: 4.0,
    # the diameter of the copy when it first appears, in pixels of the 64-pixel artwork
    SIZE: 5.0,
}

# the parameters a user may tune, and the range each may take
SETTINGS: Final[dict[str, Setting]] = {
    LOOP_MS: Setting(minimum=4000, maximum=30000, step=500, integer=True),
    REST_MS: Setting(minimum=0, maximum=10000, step=250, integer=True),
    ZOOM: Setting(minimum=2.5, maximum=8.0, step=0.25),
    SIZE: Setting(minimum=2.0, maximum=12.0, step=0.5),
}

# The copy appears once the view is enlarged this far, and fades in over this fraction of
# the loop rather than popping on at full strength.
_DOT_APPEARS_AT: Final[float] = 2.0
_DOT_FADE: Final[float] = 0.05
# Frames are resized straight to the artwork size; each frame's box is cut from the source
# artwork at its full resolution before it is shrunk, so the zoom samples real detail.
_FRAME_RESAMPLE: Final[Image.Resampling] = Image.Resampling.BILINEAR


def build(
    artwork: Image.Image,
    params: Parameters,
    is_cancelled: Callable[[], bool] | None = None,
) -> list[Image.Image]:
    """
    Build the frames of one center zoom loop.

    The zoom is geometric, so every frame enlarges the view by the same small ratio and it
    reads as a steady inward move rather than one that speeds up or slows down. The view is
    cut from the artwork at its full resolution and only shrunk to the artwork size at the
    end, so the zoomed picture is real detail of the cover and not an upscaled thumbnail.

    :param artwork: The artwork, of any size; it is cropped square at its own resolution.
    :param params: The parameters of the animation.
    :param is_cancelled: A check for whether the frames are no longer wanted.
    :returns: Every frame of one loop.
    """
    view = ARTWORK_SIZE
    zoom = params[ZOOM]
    enlarged = view * zoom
    source_size = max(round(enlarged), min(artwork.size), SOURCE_SIZE)
    source = fit_artwork(artwork, source_size)
    center = source_size / 2
    # the progress at which the zoom has doubled and the copy fades in; the zoom is
    # geometric, so that point sits at the same fraction of the loop whatever its depth
    appears_at = math.log(_DOT_APPEARS_AT) / math.log(zoom)
    dot_ratio = params[SIZE] / view

    cover = source.resize((view, view), _FRAME_RESAMPLE)
    frames = motion_frames(params)
    motion: list[Image.Image] = []
    for index in range(frames):
        if is_cancelled is not None and is_cancelled():
            raise ArtworkCancelledError
        # the moving part runs from no zoom to the full zoom, so it opens on the plain artwork
        # and closes on the copy at full size, which is that same artwork again
        progress = index / max(1, frames - 1)
        half = source_size / (2 * zoom**progress)
        frame = source.resize(
            (view, view),
            _FRAME_RESAMPLE,
            box=(center - half, center - half, center + half, center + half),
        )
        if progress >= appears_at:
            frame = _with_dot(frame, cover, progress, appears_at, dot_ratio)
        motion.append(frame)
    # a loop that rests holds the full artwork still, which is the frame it opens with and
    # the frame the moving part closes on
    return loop_frames(motion[0], motion, params)


def _with_dot(
    frame: Image.Image,
    cover: Image.Image,
    progress: float,
    appears_at: float,
    dot_ratio: float,
) -> Image.Image:
    """
    Return one frame with the tiny copy of the cover laid over its middle.

    The copy starts at its first diameter and grows geometrically until it fills the frame
    at the end of the loop, where it is the whole cover again and the loop closes on the
    frame it started from. It fades in over the first moment of that growth, so it eases on
    rather than popping.

    :param frame: The zoomed view of the artwork for this frame.
    :param cover: The whole artwork at the artwork size, which the copy is cut from.
    :param progress: How far through the loop the frame is, from 0 to 1.
    :param appears_at: The progress at which the copy first appears.
    :param dot_ratio: The copy's first diameter as a fraction of the frame.
    """
    grew = (progress - appears_at) / (1 - appears_at)
    diameter = max(1, round(frame.width * dot_ratio ** (1 - grew)))
    dot = cover.resize((diameter, diameter), _FRAME_RESAMPLE)
    with_dot = frame.copy()
    offset = (frame.width - diameter) // 2
    with_dot.paste(dot, (offset, offset))
    alpha = min(1.0, (progress - appears_at) / _DOT_FADE)
    return Image.blend(frame, with_dot, alpha)
