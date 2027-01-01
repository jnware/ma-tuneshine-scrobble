"""The rotating disc animation: the artwork on a record that spins on a turntable."""

from __future__ import annotations

import math
from collections.abc import Callable
from functools import lru_cache
from typing import Final

from PIL import Image, ImageDraw

from tuneshine_scrobble.errors import ArtworkCancelledError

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

# The mask and its fixed light are cut at this multiple of the artwork size and scaled down,
# which keeps the round edges smooth at 64 pixels.
_SUPERSAMPLE: Final[int] = 4
# The artwork is turned with this many pixels of repeated edge around it, so bilinear
# sampling near the rim never reaches the black outside the picture.
_ROTATION_PAD: Final[int] = 2
# The artwork sits inside the frame with this much black left round it, in pixels of the
# artwork, so the soft light on the rim of the disc has somewhere to fall.
_RIM_INSET: Final[float] = 0.6
# A soft, faint line of light traces both the outer edge of the disc and the edge of the
# centre hole: it lifts the disc off the black and makes the hole read as a hole. It never
# turns with the artwork. The glow falls away over this many pixels of the artwork either
# side of the edge, at this fraction of white at the edge itself.
_RIM_GLOW: Final[float] = 0.30
_RIM_SOFTNESS: Final[float] = 0.55
# Two soft wedges of light, one on each side of the disc, at this angle from the bottom
# horizontal edge, so light caught on the disc reads as a shine and gives the eye something
# steady to read the turn against. They never turn either. They run the whole way from the
# hole to the rim, softening away to either side of the diagonal rather than stopping at a
# hard line.
_SHEEN_PEAK: Final[float] = 0.26
_SHEEN_ANGLE_DEGREES: Final[float] = 45.0
# how narrowly the sheen hugs that diagonal: the higher, the tighter the two wedges
_SHEEN_TIGHTNESS: Final[float] = 3.0


def build(
    artwork: Image.Image,
    params: Parameters,
    is_cancelled: Callable[[], bool] | None = None,
) -> list[Image.Image]:
    """
    Build the frames of one rotating disc loop.

    :param artwork: The artwork, of any size; it is fitted to the artwork size.
    :param params: The parameters of the animation.
    :param is_cancelled: A check for whether the frames are no longer wanted.
    :returns: Every frame of one revolution.
    """
    image = fit_artwork(artwork, ARTWORK_SIZE)
    size = image.size
    # The disc's masks are cut once at the supersampled size and kept, since only the
    # artwork under them turns. Rotating the artwork itself at its own size and padding its
    # edges a little keeps the round rim smooth while avoiding a costly supersampled turn.
    canvas = _pad_image(image, _ROTATION_PAD)
    center = (canvas.width / 2, canvas.height / 2)
    crop = (_ROTATION_PAD, _ROTATION_PAD, _ROTATION_PAD + size[0], _ROTATION_PAD + size[1])
    mask, light = _disc_masks(size)
    black = Image.new("RGB", size, (0, 0, 0))
    white = Image.new("RGB", size, (255, 255, 255))

    frames = motion_frames(params)
    turn: list[Image.Image] = []
    for index in range(frames):
        if is_cancelled is not None and is_cancelled():
            raise ArtworkCancelledError
        turned = canvas.rotate(
            -360 * index / frames,  # negative turns clockwise, as a record does
            resample=Image.Resampling.BILINEAR,
            center=center,
        ).crop(crop)
        disc = Image.composite(turned, black, mask)
        turn.append(Image.composite(white, disc, light))
    return turn


def _pad_image(image: Image.Image, pad: int) -> Image.Image:
    """
    Return the image with its edge pixels copied outward, so a turn samples them cleanly.

    :param image: The image to pad.
    :param pad: How many pixels to add on every side.
    """
    width, height = image.size
    padded = Image.new("RGB", (width + 2 * pad, height + 2 * pad))
    padded.paste(image, (pad, pad))
    padded.paste(image.crop((0, 0, 1, height)).resize((pad, height)), (0, pad))
    padded.paste(
        image.crop((width - 1, 0, width, height)).resize((pad, height)), (pad + width, pad)
    )
    padded.paste(image.crop((0, 0, width, 1)).resize((width, pad)), (pad, 0))
    padded.paste(
        image.crop((0, height - 1, width, height)).resize((width, pad)), (pad, pad + height)
    )
    return padded


@lru_cache(maxsize=2)
def _disc_masks(size: tuple[int, int]) -> tuple[Image.Image, Image.Image]:
    """
    Return the disc's cut-out mask and its fixed light, both at the artwork size.

    Both are cut at the supersampled size and scaled down, so the rim and the hole keep a
    smooth edge at 64 pixels, and kept for every later frame and artwork.

    :param size: The width and height of the artwork, in pixels.
    """
    big_size = (size[0] * _SUPERSAMPLE, size[1] * _SUPERSAMPLE)
    # the disc spans the artwork, sunk in from the frame by the rim's room for its light
    radius = (size[0] / 2 - _RIM_INSET) * _SUPERSAMPLE
    hole_radius = radius * HOLE_DIAMETER_MM / DISC_DIAMETER_MM
    mask = _disc_mask(big_size, radius, hole_radius)
    light = _light_mask(big_size, radius, hole_radius)
    if big_size != size:
        mask = mask.resize(size, Image.Resampling.LANCZOS)
        light = light.resize(size, Image.Resampling.LANCZOS)
    return mask, light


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


def _light_mask(size: tuple[int, int], radius: float, hole_radius: float) -> Image.Image:
    """
    Draw the alpha mask of the still light on the disc: the rim glow and the sheen.

    The rim follows the outer edge and the edge of the hole, and the sheen is a pair of
    soft wedges lying on the diagonal that runs from the bottom left to the top right of
    the disc. Both are cut once and drawn over every frame, so only the artwork turns.

    :param size: The size of the mask, in supersampled pixels.
    :param radius: The radius of the disc, in those pixels.
    :param hole_radius: The radius of the centre hole, in those pixels.
    """
    mask = Image.new("L", size, 0)
    values = []
    center_x, center_y = size[0] / 2, size[1] / 2
    soft = _RIM_SOFTNESS * _SUPERSAMPLE
    glow_reach = 4 * soft
    sheen_angle = math.pi - math.radians(_SHEEN_ANGLE_DEGREES)
    exp = math.exp
    hypot = math.hypot
    atan2 = math.atan2
    cos = math.cos
    for y in range(size[1]):
        delta_y = y - center_y
        for x in range(size[0]):
            delta_x = x - center_x
            distance = hypot(delta_x, delta_y)
            rim_glow = 0.0
            if abs(distance - radius) < glow_reach:
                rim_glow = exp(-(((distance - radius) / soft) ** 2))
            if abs(distance - hole_radius) < glow_reach:
                rim_glow = max(rim_glow, exp(-(((distance - hole_radius) / soft) ** 2)))
            light = _RIM_GLOW * rim_glow
            if hole_radius < distance < radius:
                angle = atan2(delta_y, delta_x)
                # the light is even from the hole to the rim, and softens away either side
                spread = (0.5 + 0.5 * cos(2 * (angle - sheen_angle))) ** _SHEEN_TIGHTNESS
                light += _SHEEN_PEAK * spread
            values.append(round(255 * min(1.0, light)))
    mask.putdata(values)
    return mask


def _glow(distance: float, softness: float) -> float:
    """
    Return how bright a soft line of light is this far from its edge, from 0 to 1.

    :param distance: How far the point is from the edge the light follows, in pixels.
    :param softness: How far the light fades out from the edge, in pixels.
    """
    return math.exp(-((distance / softness) ** 2))
