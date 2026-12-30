"""Looping animations that can be added to artwork uploaded to a Tuneshine."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Final

from . import disc, focus, pan, shine, snow

if TYPE_CHECKING:
    from PIL import Image

# the config value that keeps the artwork still
ANIMATION_NONE: Final[str] = "none"

# An animation builder returns every frame of one loop, the frame shown first included,
# and how long each of those frames stays on screen in milliseconds.
AnimationBuilder = Callable[["Image.Image"], tuple[list["Image.Image"], list[int]]]

# every animation, keyed by the config value that selects it
ANIMATIONS: Final[dict[str, AnimationBuilder]] = {
    shine.NAME: shine.build,
    disc.NAME: disc.build,
    focus.NAME: focus.build,
    pan.NAME: pan.build,
    snow.NAME: snow.build,
}

# the artwork animation choices, in the order the config entry offers them
ANIMATION_VALUES: Final[tuple[str, ...]] = (ANIMATION_NONE, *ANIMATIONS)
