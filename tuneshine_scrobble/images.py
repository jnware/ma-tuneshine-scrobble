"""Prepare Music Assistant artwork for the Tuneshine image endpoint."""

from __future__ import annotations

import colorsys
import hashlib
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from io import BytesIO
from threading import Lock

from PIL import Image, ImageDraw, UnidentifiedImageError

from .animations import ANIMATION_NONE, ANIMATIONS, parameters_for
from .animations.parameters import ARTWORK_SIZE, SOURCE_SIZE, fit_artwork, frame_times, rest_ms
from .errors import ArtworkCancelledError
from .text import TrackText

_MIN_CONTRAST_RATIO = 2.5
_MIN_COLOR_LUMINANCE = 0.20
_UPSCALE = 4
_ALBUM_ICON_SCALE = 2.2
_MIN_COLOR_LIGHTNESS = 25
_MAX_COLOR_LIGHTNESS = 80
_FOREGROUND_HUE_OFFSETS = tuple(0.28 + index * 0.04 for index in range(12))
_STILL_ENCODE_METHOD = 6
# The fastest encoder effort is plenty for a 64-pixel display, and saves most of the time an
# animation takes to encode: an upload is better served by a quick encode than a few kB less.
_ANIMATION_ENCODE_METHOD = 0
# The device refuses an image over 768 kB, so an animation is kept well inside that: a high
# quality that fits the budget is used, and an artwork detailed enough to overflow even the
# lowest has every other frame dropped until it fits. The ladder stays fine, because a big
# jump down in quality makes the encoder fold near-identical frames into one long hold.
ANIMATION_BUDGET = 512 * 1024
# The qualities searched, from the best to the smallest: the first one that fits the
# budget is used. The best fit is chosen from a short sample of frames before the one full
# encode, so a detailed artwork usually needs only one full pass.
_ANIMATION_QUALITIES: tuple[int, ...] = (95, 90, 80, 70, 60, 50, 40, 30, 20, 10)
# frames sampled to estimate how large a full loop is at one quality
_QUALITY_SAMPLE_FRAMES = 16
# keep the sampled estimate this far under the budget, since a sample can come out a
# little smaller than the loop it stands for
_QUALITY_SAMPLE_MARGIN = 0.92
RGBColor = tuple[int, int, int]
_PLACEHOLDER_CACHE_SIZE = 256
_placeholder_cache: OrderedDict[tuple[object, ...], bytes] = OrderedDict()
_placeholder_lock = Lock()


class TuneshineImageError(ValueError):
    """Image data could not be prepared for Tuneshine."""


def encode_tuneshine_webp(
    image_data: bytes,
    *,
    animation: str = ANIMATION_NONE,
    tuned: Mapping[str, object] | None = None,
    text: TrackText | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> bytes:
    """
    Crop artwork to a square, draw its text, and encode it as a 64-pixel WebP.

    :param image_data: The artwork to encode, in any format Pillow can read.
    :param animation: The animation to add to the artwork, or ``none`` for a still image.
        The Tuneshine plays an uploaded animated WebP by itself, so the loop needs no
        further updates.
    :param tuned: The tuned animation parameters, by their config key. Each is held within
        the range its setting allows; the rest keep the animation's defaults.
    :param text: The text of the track, or None for no text over the artwork.
    :param is_cancelled: A check for whether the artwork is no longer wanted, called between
        the expensive steps so a stale track stops early.
    :raises ArtworkCancelledError: The check reported the artwork is no longer wanted.
    """
    try:
        with Image.open(BytesIO(image_data)) as source:
            artwork = source.convert("RGB")
    except (Image.DecompressionBombError, UnidentifiedImageError, OSError, ValueError) as err:
        raise TuneshineImageError("Artwork could not be converted to WebP") from err
    _check_cancelled(is_cancelled)
    return _encode_artwork(
        artwork,
        _EncodingOptions(
            animation=animation,
            tuned=tuned,
            text=text,
            message="Artwork could not be converted",
            is_cancelled=is_cancelled,
        ),
    )


@dataclass(frozen=True, slots=True)
class _EncodingOptions:
    """How one artwork is turned into the WebP sent to a device."""

    animation: str
    tuned: Mapping[str, object] | None
    text: TrackText | None
    # the error message used when the image cannot be encoded
    message: str
    is_cancelled: Callable[[], bool] | None = None


def _encode_artwork(artwork: Image.Image, options: _EncodingOptions) -> bytes:
    """
    Encode artwork as a still WebP or as an animation of every frame of one loop.

    :param artwork: The artwork at whatever size it was fetched. A still image is fitted
        to the artwork size. An animation receives the artwork at the source size, so one
        that zooms or turns samples real detail; it fits every frame to the artwork size.
    :param options: How the artwork is encoded and what to call it when encoding fails.
    """
    animation = options.animation
    tuned = options.tuned
    text = options.text
    is_cancelled = options.is_cancelled
    _check_cancelled(is_cancelled)
    if animation == ANIMATION_NONE:
        image = text_layer(fit_artwork(artwork, ARTWORK_SIZE), text)
        _check_cancelled(is_cancelled)
        output = BytesIO()
        try:
            image.save(output, format="WEBP", quality=90, method=_STILL_ENCODE_METHOD)
        except (OSError, ValueError) as err:
            raise TuneshineImageError(options.message) from err
        return output.getvalue()
    if (known := ANIMATIONS.get(animation)) is None:
        raise TuneshineImageError(f"Unknown animation: {animation}")
    params = parameters_for(animation, tuned)
    # the animation owns every frame of the loop: it gets the artwork at the source size
    # and hands back frames at the artwork size, which are saved in one animated WebP
    source = fit_artwork(artwork, SOURCE_SIZE)
    _check_cancelled(is_cancelled)
    frames = known.builder(source, params, is_cancelled)
    _check_cancelled(is_cancelled)
    durations = frame_times(params)
    if text is not None and not text.is_empty:
        # The text stays fixed while the artwork moves under it, so one layer is cut and
        # laid over every frame of the loop: the text does not move along with the artwork,
        # and the lines are set once rather than once per frame.
        layer = text.layer(size=ARTWORK_SIZE)
        _check_cancelled(is_cancelled)
        if layer is not None:
            frames = [_stamp(frame, layer) for frame in frames]
    if rest_ms(params) > 0:
        # the loop opens on the plain artwork and its first moving frame is that artwork
        # again: they are the same picture held still for the rest plus one frame time, so
        # the hold is folded into one frame, which the encoder would do to it anyway
        frames, durations = _fold_rest(frames, durations)
    _check_cancelled(is_cancelled)
    try:
        data = _encode_animation(
            frames, durations, hold=rest_ms(params) > 0, is_cancelled=is_cancelled
        )
    except (OSError, ValueError) as err:
        raise TuneshineImageError(options.message) from err
    return data


def text_layer(image: Image.Image, text: TrackText | None) -> Image.Image:
    """
    Return the artwork with the text of the track drawn over it.

    :param image: The artwork, at the artwork size.
    :param text: The text of the track, or None for no text over the artwork.
    """
    if text is None or text.is_empty:
        return image
    layer = text.layer(size=ARTWORK_SIZE)
    return image if layer is None else _stamp(image, layer)


def _stamp(image: Image.Image, layer: Image.Image) -> Image.Image:
    """
    Lay a transparent layer over one frame of artwork.

    A frame is copied before the layer goes onto it, so a frame the animation keeps in
    common with another, such as the artwork a loop rests on, is not changed twice.

    :param image: The frame to draw on.
    :param layer: The layer to lay over it.
    """
    stamped = image.copy()
    stamped.paste(layer, (0, 0), layer)
    return stamped


def _fold_rest(
    frames: list[Image.Image], durations: list[int]
) -> tuple[list[Image.Image], list[int]]:
    """
    Return the loop with the opening rest folded into the frames that repeat it.

    A loop that rests opens on the plain artwork, which the first frame of its motion can
    be again: the two are one hold on the same picture, so their time is kept on the rest
    frame instead of being split over two identical frames.

    :param frames: The frames of one loop, the first one shown first.
    :param durations: How long each of those frames stays on screen, in milliseconds.
    """
    rest = frames[0].tobytes()
    index = 1
    while index < len(frames) and frames[index].tobytes() == rest:
        index += 1
    if index == 1:
        return frames, durations
    return [frames[0], *frames[index:]], [sum(durations[:index]), *durations[index:]]


def _encode_animation(
    frames: list[Image.Image],
    durations: list[int],
    *,
    hold: bool = False,
    is_cancelled: Callable[[], bool] | None = None,
) -> bytes:
    """
    Encode one loop as an animated WebP that fits the device's image budget.

    The best quality that fits the budget is used. An artwork detailed enough to overflow
    even the lowest quality has every other frame dropped (its time folded into the frame
    kept before it, so the loop stays the same length) and the qualities are tried again,
    until the animation fits.

    :param frames: The frames of one loop, the first one shown first.
    :param durations: How long each of those frames stays on screen, in milliseconds.
    :param hold: Whether the opening frame is the artwork held still, which is kept apart
        when the frames are thinned so the rest stays on the artwork it rests on.
    :param is_cancelled: A check for whether the artwork is no longer wanted.
    """
    while True:
        _check_cancelled(is_cancelled)
        data = _encode_at_best_quality(frames, durations, is_cancelled=is_cancelled)
        if len(data) <= ANIMATION_BUDGET or len(frames) <= 1:
            return data
        # every quality overflowed: drop every other frame and try the qualities again
        frames, durations = _thin_frames(frames, durations, hold=hold)


def _encode_at_best_quality(
    frames: list[Image.Image],
    durations: list[int],
    *,
    is_cancelled: Callable[[], bool] | None = None,
) -> bytes:
    """
    Encode one loop at a high quality that comes within the animation budget.

    A full encode is expensive, so the best fitting quality is predicted from a short
    sample of frames first, then the whole loop is encoded once at that quality. The
    encoded size grows with the quality, so the sample ladder is searched in halves. If
    the full loop still overflows, the lower qualities are searched with full encodes.

    :param frames: The frames of one loop.
    :param durations: How long each of those frames stays on screen, in milliseconds.
    :param is_cancelled: A check for whether the artwork is no longer wanted.
    """
    start = _choose_quality(frames, durations, is_cancelled=is_cancelled)
    _check_cancelled(is_cancelled)
    data = _encode_at_quality(frames, durations, _ANIMATION_QUALITIES[start])
    if len(data) <= ANIMATION_BUDGET:
        return data
    low, high = start + 1, len(_ANIMATION_QUALITIES) - 1
    best: bytes | None = None
    smallest = data
    while low <= high:
        _check_cancelled(is_cancelled)
        middle = (low + high) // 2
        candidate = _encode_at_quality(frames, durations, _ANIMATION_QUALITIES[middle])
        if len(candidate) <= ANIMATION_BUDGET:
            best = candidate
            high = middle - 1
        else:
            if len(candidate) < len(smallest):
                smallest = candidate
            low = middle + 1
    if best is None:
        # every quality overflows: the smallest this loop gets is used, and thinned next
        return smallest
    return best


def _choose_quality(
    frames: list[Image.Image],
    durations: list[int],
    *,
    is_cancelled: Callable[[], bool] | None = None,
) -> int:
    """
    Return the index of the highest quality whose sampled scale stays in the budget.

    :param frames: The frames of one loop.
    :param durations: How long each of those frames stays on screen, in milliseconds.
    :param is_cancelled: A check for whether the artwork is no longer wanted.
    """
    if len(frames) <= _QUALITY_SAMPLE_FRAMES:
        return 0
    step = (len(frames) - 1) / (_QUALITY_SAMPLE_FRAMES - 1)
    indices = [round(index * step) for index in range(_QUALITY_SAMPLE_FRAMES)]
    sample = [frames[index] for index in indices]
    times = [durations[index] for index in indices]
    target = ANIMATION_BUDGET * _QUALITY_SAMPLE_MARGIN

    def fits(quality_index: int) -> bool:
        _check_cancelled(is_cancelled)
        encoded = _encode_at_quality(sample, times, _ANIMATION_QUALITIES[quality_index])
        estimated = len(encoded) * len(frames) / len(sample)
        return estimated <= target

    if fits(0):
        return 0
    low, high = 1, len(_ANIMATION_QUALITIES) - 1
    best = len(_ANIMATION_QUALITIES) - 1
    while low <= high:
        middle = (low + high) // 2
        if fits(middle):
            best = middle
            high = middle - 1
        else:
            low = middle + 1
    return best


def _check_cancelled(is_cancelled: Callable[[], bool] | None) -> None:
    """
    Raise when the artwork is no longer wanted.

    :param is_cancelled: A check for whether the artwork is no longer wanted, or None.
    :raises ArtworkCancelledError: The check reported the artwork is no longer wanted.
    """
    if is_cancelled is not None and is_cancelled():
        raise ArtworkCancelledError


def _encode_at_quality(frames: list[Image.Image], durations: list[int], quality: int) -> bytes:
    """
    Encode one loop as an animated WebP at the given quality.

    :param frames: The frames of one loop.
    :param durations: How long each of those frames stays on screen, in milliseconds.
    :param quality: The WebP quality, from 0 (smallest) to 100 (best).
    """
    output = BytesIO()
    frames[0].save(
        output,
        format="WEBP",
        save_all=True,
        append_images=frames[1:],
        duration=durations,
        loop=0,
        quality=quality,
        method=_ANIMATION_ENCODE_METHOD,
    )
    return output.getvalue()


def _thin_frames(
    frames: list[Image.Image], durations: list[int], *, hold: bool = False
) -> tuple[list[Image.Image], list[int]]:
    """
    Return every other frame of a loop, its time folded into the frame kept before it.

    The loop still lasts as long as before, and still starts on the same frame. A loop that
    rests on the artwork is thinned from its moving frames only: the rest is one long hold
    on the plain artwork, so folding a moving frame into it would hold that frame instead.

    :param frames: The frames of one loop.
    :param durations: How long each of those frames stays on screen, in milliseconds.
    :param hold: Whether the opening frame is the artwork held still.
    """
    if hold and len(frames) > 1:
        kept_motion, motion_times = _thin_frames(frames[1:], durations[1:])
        return [frames[0], *kept_motion], [durations[0], *motion_times]
    kept: list[Image.Image] = []
    times: list[int] = []
    for index, (frame, duration) in enumerate(zip(frames, durations, strict=True)):
        if index % 2 == 0:
            kept.append(frame)
            times.append(duration)
        elif times:
            times[-1] += duration
    return kept, times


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


def get_placeholder_webp(  # noqa: PLR0913 - the public settings mirror encode_tuneshine_webp
    album: str | None,
    artist: str | None,
    *,
    animation: str = ANIMATION_NONE,
    tuned: tuple[tuple[str, object], ...] = (),
    text: TrackText | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> bytes:
    """
    Draw the UI's Lucide Disc3 placeholder over deterministic album colors.

    :param album: The album name the placeholder colors come from.
    :param artist: The artist name, used when the album is unknown.
    :param animation: The animation to add to the placeholder, or ``none`` for still.
    :param tuned: The tuned animation parameters as hashable key/value pairs, by their
        config key, so the cache tells apart placeholders drawn with different tuning.
    :param text: The text of the track, or None for no text over the placeholder.
    :param is_cancelled: A check for whether the artwork is no longer wanted.
    :raises ArtworkCancelledError: The check reported the artwork is no longer wanted.
    """
    key: tuple[object, ...] = (album, artist, animation, tuple(tuned), text)
    with _placeholder_lock:
        if (cached := _placeholder_cache.get(key)) is not None:
            _placeholder_cache.move_to_end(key)
            return cached
    _check_cancelled(is_cancelled)
    background, foreground = get_album_colors(album, artist)
    size = ARTWORK_SIZE * _UPSCALE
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

    artwork = image.resize((SOURCE_SIZE, SOURCE_SIZE), Image.Resampling.LANCZOS)
    _check_cancelled(is_cancelled)
    data = _encode_artwork(
        artwork,
        _EncodingOptions(
            animation=animation,
            tuned=dict(tuned),
            text=text,
            message="Album placeholder could not be encoded",
            is_cancelled=is_cancelled,
        ),
    )
    _check_cancelled(is_cancelled)
    with _placeholder_lock:
        _placeholder_cache[key] = data
        _placeholder_cache.move_to_end(key)
        while len(_placeholder_cache) > _PLACEHOLDER_CACHE_SIZE:
            _placeholder_cache.popitem(last=False)
    return data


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
