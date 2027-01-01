"""Looping animations that can be added to artwork uploaded to a Tuneshine."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from . import disc, focus, pan, shine, snow, zoom
from .parameters import ARTWORK_SIZE, Setting

if TYPE_CHECKING:
    from PIL import Image

    from .parameters import Parameters

# the config value that keeps the artwork still
ANIMATION_NONE: Final[str] = "none"

# An animation builder draws every frame of one loop from the artwork and its parameters,
# the frame shown first included.
AnimationBuilder = Callable[
    ["Image.Image", "Parameters", Callable[[], bool] | None], list["Image.Image"]
]


@dataclass(frozen=True, slots=True)
class Animation:
    """One artwork animation: its parameters and their defaults, and how to draw it."""

    name: str
    builder: AnimationBuilder
    defaults: Mapping[str, float]
    # the parameters it offers to tune, by their name
    settings: Mapping[str, Setting]


# every animation, keyed by the config value that selects it
ANIMATIONS: Final[dict[str, Animation]] = {
    module.NAME: Animation(
        name=module.NAME,
        builder=module.build,
        defaults=module.DEFAULTS,
        settings=module.SETTINGS,
    )
    for module in (shine, disc, focus, pan, zoom, snow)
}

# the artwork animation choices, in the order the config entry offers them
ANIMATION_VALUES: Final[tuple[str, ...]] = (ANIMATION_NONE, *ANIMATIONS)


def settings_of(animation: str) -> dict[str, Setting]:
    """
    Return the tunable parameters of one animation, by their parameter name.

    :param animation: The config value of the animation.
    """
    if (known := ANIMATIONS.get(animation)) is None:
        return {}
    return dict(known.settings)


def parameter_key(animation: str, param: str) -> str:
    """
    Return the config key a tunable parameter of an animation is stored under.

    :param animation: The config value of the animation.
    :param param: The parameter the setting tunes.
    """
    return f"animation_{animation}_{param}"


def tunable(animation: str) -> dict[str, Setting]:
    """
    Return every tunable parameter of one animation, by its config key.

    :param animation: The config value of the animation.
    """
    return {
        parameter_key(animation, param): setting
        for param, setting in settings_of(animation).items()
    }


def parameters_for(animation: str, tuned: Mapping[str, object] | None = None) -> dict[str, float]:
    """
    Return the parameters one loop of an animation is drawn with.

    Every parameter the animation does not tune keeps its default; a tuned value is held
    within the range its setting allows.

    :param animation: The config value of the animation.
    :param tuned: The tuned values, by their config key.
    """
    known = ANIMATIONS[animation]
    params = dict(known.defaults)
    for param, setting in known.settings.items():
        value = (tuned or {}).get(parameter_key(animation, param))
        if value is not None and isinstance(value, int | float):
            params[param] = setting.clamp(value)
    return params


__all__ = [
    "ANIMATIONS",
    "ANIMATION_NONE",
    "ANIMATION_VALUES",
    "ARTWORK_SIZE",
    "Animation",
    "AnimationBuilder",
    "parameters_for",
    "settings_of",
    "tunable",
]
