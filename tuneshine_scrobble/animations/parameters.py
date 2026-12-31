"""The parameters every artwork animation is built from."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from PIL import Image, ImageOps

# the artwork is drawn at this size, in pixels; every animation produces frames this big
ARTWORK_SIZE: Final[int] = 64
# Animations are given the artwork at this size. The ones that zoom, turn or slide the
# picture sample it at full size and only shrink it to the artwork size at the end, so the
# motion is cut from real detail instead of upscaled pixels.
SOURCE_SIZE: Final[int] = 256

# The names of the parameters the animations are built from. One small shared set, in
# place of a bespoke name per animation, keeps the settings and the code that reads them
# the same for every animation:
#   LOOP_MS   how long one loop lasts, in milliseconds
#   MOTION_MS how long the moving part of the loop lasts, in milliseconds; the whole loop
#             for an animation that never rests
#   FRAME_MS  how long one frame stays on screen, in milliseconds
#   SIZE      how big the effect is, in pixels of the 64-pixel artwork
#   ZOOM      how far the view is enlarged over the 64-pixel artwork
#   COUNT     how many things the animation draws
#   REST_MS   how long a loop holds the full artwork still between moves, in milliseconds;
#             the moving part is cut from what is left of the loop
LOOP_MS: Final[str] = "loop_ms"
MOTION_MS: Final[str] = "motion_ms"
FRAME_MS: Final[str] = "frame_ms"
SIZE: Final[str] = "size"
ZOOM: Final[str] = "zoom"
COUNT: Final[str] = "count"
REST_MS: Final[str] = "rest_ms"

# the values of one animation's parameters, by name
Parameters = Mapping[str, float]

# A rest never takes the whole loop: the moving part keeps at least this long, so a rest
# tuned past what the loop can spare still leaves a visible move to cut frames from.
MIN_MOTION_MS: Final[int] = 1000


@dataclass(frozen=True, slots=True)
class Setting:
    """One parameter of one animation that the user may tune, within a range."""

    minimum: float
    maximum: float
    step: float
    integer: bool = False

    @property
    def range(self) -> tuple[int, int]:
        """Return the allowed range as the whole numbers a config slider takes."""
        return round(self.minimum), round(self.maximum)

    def clamp(self, value: float) -> float:
        """
        Return a value within the range this setting allows.

        :param value: The value to bring into range.
        """
        clamped = min(max(float(value), self.minimum), self.maximum)
        return round(clamped) if self.integer else clamped


def fit_artwork(source: Image.Image, size: int = ARTWORK_SIZE) -> Image.Image:
    """
    Return the artwork cropped square and scaled to the requested size.

    :param source: The artwork as it was fetched, of any size.
    :param size: The width and height of the square to fit the artwork into.
    """
    return ImageOps.fit(source.convert("RGB"), (size, size), method=Image.Resampling.LANCZOS)


def rest_ms(params: Parameters) -> int:
    """
    Return how long a loop holds the art still before it moves, in milliseconds.

    An animation that names REST_MS rests for that long between moves and cuts the moving
    part from what is left of the loop, so the loop as a whole keeps its length. One that
    does not, times its move with MOTION_MS instead.

    :param params: The parameters of the animation.
    """
    if (rest := params.get(REST_MS)) is not None:
        # the rest leaves room for the move, so a loop always moves for a visible moment
        spare = int(params[LOOP_MS]) - MIN_MOTION_MS
        return min(max(0, int(rest)), max(0, spare))
    return max(0, int(params[LOOP_MS]) - int(params[MOTION_MS]))


def frame_times(params: Parameters) -> list[int]:
    """
    Return how long every frame of one loop stays on screen, in milliseconds.

    The moving part of the loop is cut into frames of about FRAME_MS. A loop that holds
    the artwork still before it moves keeps that rest in one longer opening frame.

    :param params: The parameters of the animation.
    """
    loop = int(params[LOOP_MS])
    rest = rest_ms(params)
    # an animation that rests by REST_MS moves for what is left of the loop; one that times
    # its move with MOTION_MS may state less, but never more than the loop it sits in
    motion = loop - rest if REST_MS in params else min(int(params[MOTION_MS]), loop)
    frame_ms = max(1, int(params[FRAME_MS]))
    frames = max(1, round(motion / frame_ms))
    base, extra = divmod(motion, frames)
    times = [base + (1 if index < extra else 0) for index in range(frames)]
    if rest > 0:
        times.insert(0, rest)
    return times


def motion_frames(params: Parameters) -> int:
    """
    Return how many frames the moving part of one loop is cut into.

    :param params: The parameters of the animation.
    """
    return len(frame_times(params)) - (1 if rest_ms(params) > 0 else 0)


def loop_frames(
    rest_frame: Image.Image, motion: list[Image.Image], params: Parameters
) -> list[Image.Image]:
    """
    Return the frames of one loop: the artwork held still, then the moving frames.

    A loop that never rests returns its moving frames alone.

    :param rest_frame: The frame shown while the loop holds the artwork still.
    :param motion: The frames of the moving part of the loop.
    :param params: The parameters of the animation.
    """
    return [rest_frame, *motion] if rest_ms(params) > 0 else list(motion)
