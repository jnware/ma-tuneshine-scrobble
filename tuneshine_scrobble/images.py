"""Prepare Music Assistant artwork for the Tuneshine image endpoint."""

from __future__ import annotations

import colorsys
import hashlib
from functools import lru_cache
from io import BytesIO

from PIL import Image, ImageDraw, ImageOps, UnidentifiedImageError

from .animations import ANIMATION_NONE, ANIMATIONS

TUNESHINE_IMAGE_SIZE = (64, 64)
_MIN_CONTRAST_RATIO = 2.5
_MIN_COLOR_LUMINANCE = 0.20
_UPSCALE = 4
_ALBUM_ICON_SCALE = 2.2
_MIN_COLOR_LIGHTNESS = 25
_MAX_COLOR_LIGHTNESS = 80
_FOREGROUND_HUE_OFFSETS = tuple(0.28 + index * 0.04 for index in range(12))
_STILL_ENCODE_METHOD = 6
_ANIMATION_ENCODE_METHOD = 4
RGBColor = tuple[int, int, int]


class TuneshineImageError(ValueError):
    """Image data could not be prepared for Tuneshine."""


def encode_tuneshine_webp(image_data: bytes, *, animation: str = ANIMATION_NONE) -> bytes:
    """
    Crop artwork to a square and encode it as a 64-pixel WebP.

    :param image_data: The artwork to encode, in any format Pillow can read.
    :param animation: The animation to add to the artwork, or ``none`` for a still image.
        The Tuneshine plays an uploaded animated WebP by itself, so the loop needs no
        further updates.
    """
    try:
        with Image.open(BytesIO(image_data)) as source:
            image = ImageOps.fit(
                source.convert("RGB"),
                TUNESHINE_IMAGE_SIZE,
                method=Image.Resampling.LANCZOS,
            )
    except (Image.DecompressionBombError, UnidentifiedImageError, OSError, ValueError) as err:
        raise TuneshineImageError("Artwork could not be converted to WebP") from err
    return _encode_image(image, animation=animation, message="Artwork could not be converted")


def _encode_image(image: Image.Image, *, animation: str, message: str) -> bytes:
    """Encode a 64x64 artwork image as a still WebP or as an animation with the artwork."""
    build = ANIMATIONS.get(animation) if animation != ANIMATION_NONE else None
    if animation != ANIMATION_NONE and build is None:
        raise TuneshineImageError(f"Unknown animation: {animation}")
    output = BytesIO()
    try:
        if build is None:
            image.save(output, format="WEBP", quality=90, method=_STILL_ENCODE_METHOD)
        else:
            frames, durations = build(image)
            # the animation owns every frame of the loop: its first frame is saved as the
            # image and the rest are appended to it
            frames[0].save(
                output,
                format="WEBP",
                save_all=True,
                append_images=frames[1:],
                duration=durations,
                loop=0,
                quality=90,
                method=_ANIMATION_ENCODE_METHOD,
            )
    except (OSError, ValueError) as err:
        raise TuneshineImageError(message) from err
    return output.getvalue()


def get_album_colors(album: str | None, artist: str | None) -> tuple[RGBColor, RGBColor]:
    """Return deterministic bright background and icon colors with moderate contrast."""
    album_key = " ".join((album or "").split()).casefold()
    artist_key = " ".join((artist or "").split()).casefold()
    digest = hashlib.sha256((album_key or artist_key or "unknown album").encode()).digest()

    background_hue = int.from_bytes(digest[0:4]) / 0xFFFFFFFF
    background_saturation = 0.78 + digest[5] / 255 * 0.20
    foreground_saturation = 0.72 + digest[7] / 255 * 0.28
    preferred_offset_index = digest[6] % len(_FOREGROUND_HUE_OFFSETS)
    return _find_bright_palette(
        background_hue,
        background_saturation,
        foreground_saturation,
        preferred_offset_index,
    )


def _find_bright_palette(
    background_hue: float,
    background_saturation: float,
    foreground_saturation: float,
    preferred_offset_index: int,
) -> tuple[RGBColor, RGBColor]:
    """Choose the brightest deterministic pair that meets the moderate contrast floor."""
    backgrounds = _bright_color_candidates(background_hue, background_saturation)
    best_palette: tuple[RGBColor, RGBColor] | None = None
    best_score: tuple[float, float, float] | None = None
    for offset_index in range(len(_FOREGROUND_HUE_OFFSETS)):
        offset = _FOREGROUND_HUE_OFFSETS[
            (preferred_offset_index + offset_index) % len(_FOREGROUND_HUE_OFFSETS)
        ]
        foreground_hue = (background_hue + offset) % 1
        foregrounds = _bright_color_candidates(foreground_hue, foreground_saturation)
        for background, background_luminance in backgrounds:
            for foreground, foreground_luminance in foregrounds:
                lighter = max(background_luminance, foreground_luminance)
                darker = min(background_luminance, foreground_luminance)
                contrast_ratio = (lighter + 0.05) / (darker + 0.05)
                if contrast_ratio < _MIN_CONTRAST_RATIO:
                    continue
                score = (
                    darker,
                    background_luminance + foreground_luminance,
                    -contrast_ratio,
                )
                if best_score is None or score > best_score:
                    best_palette = background, foreground
                    best_score = score

    if best_palette is None:
        raise TuneshineImageError(
            "Could not generate a bright, moderately contrasted album palette"
        )
    return best_palette


def _bright_color_candidates(hue: float, saturation: float) -> list[tuple[RGBColor, float]]:
    """Return saturated colors above the Tuneshine luminance floor."""
    candidates = []
    for lightness in range(_MIN_COLOR_LIGHTNESS, _MAX_COLOR_LIGHTNESS + 1):
        color = _hls_to_rgb(hue, lightness / 100, saturation)
        luminance = _relative_luminance(color)
        if luminance >= _MIN_COLOR_LUMINANCE:
            candidates.append((color, luminance))
    return candidates


@lru_cache(maxsize=256)
def get_placeholder_webp(
    album: str | None, artist: str | None, *, animation: str = ANIMATION_NONE
) -> bytes:
    """Draw the UI's Lucide Disc3 placeholder over deterministic album colors."""
    background, foreground = get_album_colors(album, artist)
    size = TUNESHINE_IMAGE_SIZE[0] * _UPSCALE
    center = size / 2
    icon_scale = _ALBUM_ICON_SCALE * _UPSCALE
    image = Image.new("RGB", (size, size), color=background)
    draw = ImageDraw.Draw(image)
    outer_radius = 10 * icon_scale
    arc_radius = 6 * icon_scale
    center_radius = 2 * icon_scale
    line_width = round(2 * icon_scale)
    draw.ellipse(
        (
            center - outer_radius,
            center - outer_radius,
            center + outer_radius,
            center + outer_radius,
        ),
        outline=foreground,
        width=line_width,
    )
    draw.arc(
        (center - arc_radius, center - arc_radius, center + arc_radius, center + arc_radius),
        start=180,
        end=225,
        fill=foreground,
        width=line_width,
    )
    draw.ellipse(
        (
            center - center_radius,
            center - center_radius,
            center + center_radius,
            center + center_radius,
        ),
        outline=foreground,
        width=line_width,
    )
    draw.arc(
        (center - arc_radius, center - arc_radius, center + arc_radius, center + arc_radius),
        start=0,
        end=45,
        fill=foreground,
        width=line_width,
    )

    image = image.resize(TUNESHINE_IMAGE_SIZE, Image.Resampling.LANCZOS)
    return _encode_image(
        image, animation=animation, message="Album placeholder could not be encoded"
    )


def _hls_to_rgb(hue: float, lightness: float, saturation: float) -> RGBColor:
    red, green, blue = colorsys.hls_to_rgb(hue, lightness, saturation)
    return round(red * 255), round(green * 255), round(blue * 255)


def _relative_luminance(color: RGBColor) -> float:
    channels = [channel / 255 for channel in color]
    linear_channels = [
        channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4
        for channel in channels
    ]
    return sum(
        channel * weight
        for channel, weight in zip(
            linear_channels,
            (0.2126, 0.7152, 0.0722),
            strict=True,
        )
    )
