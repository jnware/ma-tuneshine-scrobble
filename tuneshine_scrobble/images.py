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
_ALBUM_ICON_SCALE = 1.2
RGBColor = tuple[int, int, int]


class TuneshineImageError(ValueError):
    """Artwork could not be decoded or encoded for Tuneshine."""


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

    background = _hls_to_rgb(
        int.from_bytes(digest[0:4]) / 0xFFFFFFFF,
        0.24 + digest[4] / 255 * 0.30,
        0.50 + digest[5] / 255 * 0.35,
    )
    foreground_hue = int.from_bytes(digest[6:10]) / 0xFFFFFFFF
    foreground_saturation = 0.40 + digest[10] / 255 * 0.55
    contrasting_foregrounds = []
    for lightness in range(101):
        candidate = _hls_to_rgb(foreground_hue, lightness / 100, foreground_saturation)
        if _contrast_ratio(candidate, background) >= _WCAG_AA_CONTRAST:
            contrasting_foregrounds.append(candidate)
    foreground = contrasting_foregrounds[
        int.from_bytes(digest[11:15]) % len(contrasting_foregrounds)
    ]
    return background, foreground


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
        for channel, weight in zip(linear_channels, (0.2126, 0.7152, 0.0722))
    )
