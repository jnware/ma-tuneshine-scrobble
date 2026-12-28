"""Prepare Music Assistant artwork for the Tuneshine image endpoint."""

from __future__ import annotations

import colorsys
import hashlib
from functools import lru_cache
from io import BytesIO

from PIL import Image, ImageDraw, ImageOps, UnidentifiedImageError

TUNESHINE_IMAGE_SIZE = (64, 64)
_WCAG_AA_CONTRAST = 4.5
_UPSCALE = 4
_ALBUM_ICON_SCALE = 1.8
_MIN_COLOR_LIGHTNESS = 5
_MAX_COLOR_LIGHTNESS = 95
_FOREGROUND_HUE_OFFSETS = tuple(0.28 + index * 0.04 for index in range(12))
RGBColor = tuple[int, int, int]


class TuneshineImageError(ValueError):
    """Image data could not be prepared for Tuneshine."""


def encode_tuneshine_webp(image_data: bytes) -> bytes:
    """Crop artwork to a square and encode it as a 64-pixel WebP."""
    try:
        with Image.open(BytesIO(image_data)) as source:
            image = ImageOps.fit(
                source.convert("RGB"),
                TUNESHINE_IMAGE_SIZE,
                method=Image.Resampling.LANCZOS,
            )
            output = BytesIO()
            image.save(output, format="WEBP", quality=90, method=6)
    except (Image.DecompressionBombError, UnidentifiedImageError, OSError, ValueError) as err:
        raise TuneshineImageError("Artwork could not be converted to WebP") from err
    return output.getvalue()


def get_album_colors(album: str | None, artist: str | None) -> tuple[RGBColor, RGBColor]:
    """Return deterministic background and icon colors with WCAG AA contrast."""
    album_key = " ".join((album or "").split()).casefold()
    artist_key = " ".join((artist or "").split()).casefold()
    digest = hashlib.sha256((album_key or artist_key or "unknown album").encode()).digest()

    background_hue = int.from_bytes(digest[0:4]) / 0xFFFFFFFF
    background_saturation = 0.78 + digest[5] / 255 * 0.20
    foreground_saturation = 0.72 + digest[7] / 255 * 0.28
    preferred_lightness = 0.28 + digest[4] / 255 * 0.32
    preferred_offset_index = digest[6] % len(_FOREGROUND_HUE_OFFSETS)
    preferred_lightness_percent = round(preferred_lightness * 100)
    background_lightnesses = [preferred_lightness_percent / 100]
    for distance in range(1, 91):
        background_lightnesses.extend(
            candidate / 100
            for candidate in (
                preferred_lightness_percent - distance,
                preferred_lightness_percent + distance,
            )
            if _MIN_COLOR_LIGHTNESS <= candidate <= _MAX_COLOR_LIGHTNESS
        )

    for lightness in background_lightnesses:
        background = _hls_to_rgb(background_hue, lightness, background_saturation)
        for offset_index in range(len(_FOREGROUND_HUE_OFFSETS)):
            offset = _FOREGROUND_HUE_OFFSETS[
                (preferred_offset_index + offset_index) % len(_FOREGROUND_HUE_OFFSETS)
            ]
            foreground_hue = (background_hue + offset) % 1
            foregrounds = []
            for candidate_lightness in range(_MIN_COLOR_LIGHTNESS, _MAX_COLOR_LIGHTNESS + 1):
                foreground = _hls_to_rgb(
                    foreground_hue,
                    candidate_lightness / 100,
                    foreground_saturation,
                )
                if _contrast_ratio(foreground, background) >= _WCAG_AA_CONTRAST:
                    foregrounds.append(foreground)
            if foregrounds:
                foreground = foregrounds[int.from_bytes(digest[11:15]) % len(foregrounds)]
                return background, foreground
    raise TuneshineImageError("Could not generate a colorful high-contrast album palette")


@lru_cache(maxsize=256)
def get_placeholder_webp(album: str | None, artist: str | None) -> bytes:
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
    output = BytesIO()
    try:
        image.save(output, format="WEBP", quality=90, method=6)
    except (OSError, ValueError) as err:
        raise TuneshineImageError("Album placeholder could not be encoded") from err
    return output.getvalue()


def _hls_to_rgb(hue: float, lightness: float, saturation: float) -> RGBColor:
    red, green, blue = colorsys.hls_to_rgb(hue, lightness, saturation)
    return round(red * 255), round(green * 255), round(blue * 255)


def _contrast_ratio(first: RGBColor, second: RGBColor) -> float:
    first_luminance = _relative_luminance(first)
    second_luminance = _relative_luminance(second)
    lighter = max(first_luminance, second_luminance)
    darker = min(first_luminance, second_luminance)
    return (lighter + 0.05) / (darker + 0.05)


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
