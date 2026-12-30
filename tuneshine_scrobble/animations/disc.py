"""The rotating disc animation: the artwork on a record that spins on a turntable."""

from __future__ import annotations

import math
from typing import Final

from PIL import Image, ImageDraw

from .parameters import (
    ARTWORK_SIZE,
    FRAME_MS,
    LOOP_MS,
    MOTION_MS,
    Parameters,
    Setting,
    fit_artwork,
    motion_frames,
)

# the config value that selects this animation
NAME: Final[str] = "disc"

# One slow revolution per loop: the artwork turns clockwise, so it reads as a record on a
# player rather than a spinning top. The turn is cut finely enough that every step is a
# fraction of a degree at this size, so the rotation reads as one continuous motion.
DEFAULTS: Final[Parameters] = {
    LOOP_MS: 10000,
    # the turn takes the whole loop; the disc never rests
    MOTION_MS: 10000,
    # one turn is cut into LOOP_MS / FRAME_MS = 312 frames, a 1.15 degree step each at a
    # little over 31 frames a second, so the rotation reads as one continuous motion
    FRAME_MS: 32,
}

# the parameters a user may tune, and the range each may take
SETTINGS: Final[dict[str, Setting]] = {
    LOOP_MS: Setting(minimum=4000, maximum=30000, step=500, integer=True),
}

# The artwork fills a disc the size of a CD, with the CD's centre hole scaled to match: a
# 120 mm disc has a 15 mm hole.
DISC_DIAMETER_MM: Final[float] = 120.0
HOLE_DIAMETER_MM: Final[float] = 15.0

# Rotation is done at this multiple of the artwork size and scaled back down, which keeps
# both the rotating artwork and the round edges smooth at 64 pixels.
_SUPERSAMPLE: Final[int] = 4
# a soft highlight fixed on the disc, as light catches a polished record: it gives the eye
# something steady to read the turn against on flat artwork
_SHEEN_PEAK: Final[float] = 0.10


def build(artwork: Image.Image, params: Parameters) -> list[Image.Image]:
    """
    Build the frames of one rotating disc loop.

    :param artwork: The artwork, of any size; it is fitted to the artwork size.
    :param params: The parameters of the animation.
    :returns: Every frame of one revolution.
    """
    image = fit_artwork(artwork, ARTWORK_SIZE)
    size = image.size
    scale = _SUPERSAMPLE
    big_size = (size[0] * scale, size[1] * scale)
    # the disc spans the whole artwork, so its radius is half the artwork's width
    radius = size[0] / 2
    hole_radius = radius * HOLE_DIAMETER_MM / DISC_DIAMETER_MM
    scaled = image.resize(big_size, Image.Resampling.LANCZOS)
    mask = _disc_mask(big_size, radius * scale, hole_radius * scale)
    sheen = _sheen_mask(big_size, radius * scale, size[1] * scale / 2)
    black = Image.new("RGB", big_size, (0, 0, 0))
    white = Image.new("RGB", big_size, (255, 255, 255))
    center = (big_size[0] / 2, big_size[1] / 2)

    frames = motion_frames(params)
    turn: list[Image.Image] = []
    for index in range(frames):
        turned = scaled.rotate(
            -360 * index / frames,  # negative turns clockwise, as a record does
            # bilinear looks the same as bicubic at this size once the frame is shrunk
            # back to 64 pixels, and turns more than twice as fast
            resample=Image.Resampling.BILINEAR,
            center=center,
        )
        disc = Image.composite(turned, black, mask)
        disc = Image.composite(white, disc, sheen)
        turn.append(disc.resize(size, Image.Resampling.LANCZOS))
    return turn


def _disc_mask(size: tuple[int, int], radius: float, hole_radius: float) -> Image.Image:
    """Draw the alpha mask of the disc: a full circle with the centre hole cut out."""
    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    center_x, center_y = size[0] / 2, size[1] / 2
    draw.ellipse(
        (center_x - radius, center_y - radius, center_x + radius, center_y + radius),
        fill=255,
    )
    draw.ellipse(
        (
            center_x - hole_radius,
            center_y - hole_radius,
            center_x + hole_radius,
            center_y + hole_radius,
        ),
        fill=0,
    )
    return mask


def _sheen_mask(size: tuple[int, int], radius: float, center: float) -> Image.Image:
    """Draw the alpha mask of the two soft wedges of light that sit on the disc."""
    mask = Image.new("L", size, 0)
    values = []
    for y in range(size[1]):
        for x in range(size[0]):
            delta_x = x - center
            delta_y = y - center
            distance = math.hypot(delta_x, delta_y)
            if distance > radius:
                values.append(0)
                continue
            # two wedges, one on each side, at the angle light would glance off the disc
            angle = math.atan2(delta_y, delta_x)
            spread = round(255 * _SHEEN_PEAK * (0.5 + 0.5 * math.cos(2 * (angle - 0.4))) ** 4)
            # fade the light out towards the rim and the hole so it never looks painted on
            edge = min(1.0, distance / (radius * 0.35)) * min(
                1.0, (radius - distance) / (radius * 0.25)
            )
            values.append(round(spread * edge))
    mask.putdata(values)
    return mask
