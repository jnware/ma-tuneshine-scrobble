"""The camera focus animation: the artwork drifts out of focus and back, like autofocus."""

from __future__ import annotations

import math
from typing import Final

from PIL import Image, ImageFilter

# the config value that selects this animation
NAME: Final[str] = "focus"

# One loop holds the artwork sharp for nine seconds, then hunts for focus and settles on it
# again over the last three, like a camera lens moving in and out to find the subject.
LOOP_MS: Final[int] = 12000
SHARP_MS: Final[int] = 9000
HUNT_FRAMES: Final[int] = 60
HUNT_FRAME_MS: Final[int] = (LOOP_MS - SHARP_MS) // HUNT_FRAMES

# The furthest the artwork drifts out of focus, as a Gaussian blur radius in pixels at the
# 64-pixel output size. Deeper than this and the artwork turns to blocks.
_MAX_BLUR_RADIUS: Final[float] = 2.6
# The lens also breathes a little: at the blurriest point the view is this much closer in,
# which, together with the blur, reads as the lens moving to find the focus.
_MAX_ZOOM: Final[float] = 0.06


def build(image: Image.Image) -> tuple[list[Image.Image], list[int]]:
    """
    Build the frames of one camera focus loop for an artwork image.

    :param image: The 64x64 artwork to blur out of focus and back.
    :returns: The sharp artwork followed by the hunting frames, and how long every
        frame stays on screen in milliseconds.
    """
    # the artwork frame opens the loop and stays up while the picture is in focus
    frames = [image.copy()]
    durations = [SHARP_MS]
    for index in range(HUNT_FRAMES):
        progress = (index + 1) / (HUNT_FRAMES + 1)
        # the depth of the hunt rises and falls once over the loop: a sine and a triangle
        # blended so the turn at full blur is rounded but never stalls there, and the
        # loop settles back on the artwork it started from
        depth = 0.5 * (math.sin(math.pi * progress) + 1 - abs(2 * progress - 1))
        frame = _zoom(image, 1 + _MAX_ZOOM * depth)
        frames.append(frame.filter(ImageFilter.GaussianBlur(_MAX_BLUR_RADIUS * depth)))
        durations.append(HUNT_FRAME_MS)
    return frames, durations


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
