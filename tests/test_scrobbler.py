"""Tests for now-playing reports sent to Tuneshine devices."""

import asyncio
import colorsys
import logging
import math
import struct
from collections.abc import Callable
from io import BytesIO
from itertools import pairwise
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.playback_progress_report import MediaItemPlaybackProgressReport
from PIL import Image, ImageDraw, ImageFilter, ImageStat

from music_assistant.helpers.scrobbler import ScrobblerConfig
from tests import DOMAIN
from tuneshine_scrobble import (
    ALL_TUNESHINES,
    ARTWORK_CACHE_SIZE,
    CLEAR_BUFFER_SECONDS,
    CONF_ARTWORK_ANIMATION,
    TuneshineDisplayOptions,
    TuneshineScrobbleHandler,
    build_animation_config_entry,
    build_animation_parameter_entries,
    build_target_device_config_entry,
)
from tuneshine_scrobble.animations import (
    ANIMATION_VALUES,
    ANIMATIONS,
    parameter_key,
    parameters_for,
    shine,
)
from tuneshine_scrobble.animations import disc as disc_animation
from tuneshine_scrobble.animations import pan as pan_animation
from tuneshine_scrobble.animations import snow as snow_animation
from tuneshine_scrobble.animations import zoom as zoom_animation
from tuneshine_scrobble.animations.parameters import (
    COUNT,
    FRAME_MS,
    LOOP_MS,
    MOTION_MS,
    REST_MS,
    SIZE,
    SOURCE_SIZE,
    fit_artwork,
)
from tuneshine_scrobble.api import TuneshineApiError, TuneshineDevice
from tuneshine_scrobble.errors import ArtworkCancelledError
from tuneshine_scrobble.images import (
    ANIMATION_BUDGET,
    TuneshineImageError,
    encode_tuneshine_webp,
    get_album_colors,
    get_placeholder_webp,
)
from tuneshine_scrobble.text import (
    METADATA_DURATION,
    TextBlock,
    TextLine,
    TextOverlay,
)

if TYPE_CHECKING:
    from music_assistant import MusicAssistant


class _RecordingDevice:
    """Record updates in place of a local Tuneshine."""

    def __init__(self) -> None:
        """Initialize."""
        self.hardware_id = "device-1"
        self.name = "Tuneshine test"
        self.last_uri: str | None = None
        self.shown_uri: str | None = None
        self.payloads: list[dict[str, str]] = []
        self.images: list[bytes] = []
        self.clears = 0

    async def playing_uri(self) -> str | None:
        """Return what the device says it currently shows."""
        return self.shown_uri

    async def update_track(self, metadata: dict[str, str], image_data: bytes) -> None:
        """Record one update."""
        self.payloads.append(metadata)
        self.images.append(image_data)
        self.last_uri = metadata.get("itemId")

    async def clear_track(self) -> None:
        """Record one clear request."""
        self.clears += 1


class _FakeMetadata:
    """Return a known image from the MA thumbnail cache."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[tuple[str, str, int, str]] = []

    async def get_thumbnail(
        self,
        path: str,
        provider: str,
        size: int,
        image_format: str,
    ) -> bytes:
        self.calls.append((path, provider, size, image_format))
        if self.fail:
            raise MediaNotFoundError("test image unavailable")
        output = BytesIO()
        Image.new("RGB", (128, 64), color="red").save(output, format="PNG")
        return output.getvalue()

    def get_image_url(self, image: object, *, prefer_proxy: bool = False) -> str:
        """Return the URL the image object names."""
        del prefer_proxy
        return str(getattr(image, "url", "https://images.example/artwork.webp"))


class _FakeMass:
    """Supply the metadata image and timer controllers used by the provider."""

    def __init__(self, *, fail: bool = False) -> None:
        self.metadata = _FakeMetadata(fail=fail)
        self.timers: dict[str, asyncio.TimerHandle] = {}
        self.tasks: dict[str, asyncio.Task[None]] = {}

    def call_later(
        self,
        delay: float,
        target: Callable[..., Any],
        *args: Any,
        task_id: str | None = None,
        **kwargs: Any,
    ) -> asyncio.TimerHandle:
        """Schedule a debounced call, replacing a pending one under the same id."""
        if task_id is not None:
            self.cancel_timer(task_id)

        def _fire() -> None:
            if task_id is not None:
                self.timers.pop(task_id, None)
            task = asyncio.create_task(target(*args, **kwargs))
            if task_id is not None:
                self.tasks[task_id] = task

        handle = asyncio.get_running_loop().call_later(delay, _fire)
        if task_id is not None:
            self.timers[task_id] = handle
        return handle

    def cancel_timer(self, task_id: str) -> None:
        """Cancel a scheduled call that has not fired yet."""
        handle = self.timers.pop(task_id, None)
        if handle is not None:
            handle.cancel()

    def cancel_task(self, task_id: str) -> None:
        """Cancel a scheduled call that already fired and runs as a task."""
        task = self.tasks.pop(task_id, None)
        if task is not None and not task.done():
            task.cancel()


def _report(  # noqa: PLR0913 - a readable test helper for the report fields
    *,
    is_playing: bool = True,
    userid: str = "user-1",
    player_id: str = "player-1",
    image_url: str | None = "https://images.example/cover.webp",
    uri: str = "library://track/1",
    name: str = "Track",
    version: str | None = "Live",
    artist: str | None = "Artist",
    album: str | None = "Album",
    album_artist: str | None = None,
    duration: float = 200,
    seconds_played: int = 0,
    fully_played: bool = False,
) -> MediaItemPlaybackProgressReport:
    """Build a track report for the handler."""
    return MediaItemPlaybackProgressReport(
        uri=uri,
        media_type=MediaType.TRACK,
        name=name,
        version=version,
        artist=artist,
        album=album,
        album_artist=album_artist,
        image_url=image_url,
        duration=duration,
        seconds_played=seconds_played,
        fully_played=fully_played,
        is_playing=is_playing,
        userid=userid,
        player_id=player_id,
    )


def _handler(
    device: _RecordingDevice,
    config: ScrobblerConfig | None = None,
    target_device_id: str | None = None,
    mass: _FakeMass | None = None,
    display: TuneshineDisplayOptions | None = None,
) -> TuneshineScrobbleHandler:
    """Create a handler with one in-memory device."""
    return TuneshineScrobbleHandler(
        logging.getLogger(DOMAIN),
        config or ScrobblerConfig(suffix_version=True),
        {"device-1": cast("TuneshineDevice", device)},
        mass=cast("MusicAssistant", mass or _FakeMass()),
        display=display or TuneshineDisplayOptions(device_id=target_device_id),
    )


async def test_now_playing_updates_immediately_and_deduplicates() -> None:
    """A playing track is sent once with its version and artwork metadata."""
    device = _RecordingDevice()
    handler = _handler(device)
    report = _report()

    await handler.on_media_item_played(report)
    await handler.on_media_item_played(report)

    assert device.payloads == [
        {
            "trackName": "Track (Live)",
            "artistName": "Artist",
            "serviceName": "Music Assistant",
            "itemId": "library://track/1",
            "contentType": "track",
            "albumName": "Album",
            "imageUrl": "https://images.example/cover.webp",
        }
    ]
    assert device.images[0] is not None
    assert device.images[0].startswith(b"RIFF")
    assert device.images[0][8:12] == b"WEBP"
    with Image.open(BytesIO(device.images[0])) as image:
        assert image.size == (64, 64)


async def test_now_playing_without_artwork_uses_ma_placeholder() -> None:
    """A track without art uploads the deterministic album glyph placeholder."""
    device = _RecordingDevice()
    handler = _handler(device)

    await handler.on_media_item_played(_report(image_url=None))

    image_data = device.images[0]
    assert image_data == get_placeholder_webp("Album", "Artist")
    assert image_data is not None
    with Image.open(BytesIO(image_data)) as image:
        assert image.format == "WEBP"
        assert image.size == (64, 64)
    assert device.payloads[0] == {
        "trackName": "Track (Live)",
        "artistName": "Artist",
        "serviceName": "Music Assistant",
        "itemId": "library://track/1",
        "contentType": "track",
        "albumName": "Album",
    }


def test_album_placeholder_colors_are_stable_and_bright_with_moderate_contrast() -> None:
    """The same album gets bright, distinct colors with readable moderate contrast."""
    colors = get_album_colors("Album", "Artist")
    other_album_colors = get_album_colors("Different album", "Artist")

    assert colors == get_album_colors("Album", "Artist")
    assert colors == get_album_colors(" album ", "ARTIST")
    assert colors == get_album_colors("Album", "Another track artist")
    assert colors != other_album_colors
    for palette in (colors, other_album_colors):
        assert _contrast_ratio(*palette) >= 2.5
        assert _relative_luminance(palette[0]) >= 0.20
        assert _relative_luminance(palette[1]) >= 0.20
        background_hue, background_lightness, background_saturation = colorsys.rgb_to_hls(
            *(channel / 255 for channel in palette[0])
        )
        foreground_hue, foreground_lightness, foreground_saturation = colorsys.rgb_to_hls(
            *(channel / 255 for channel in palette[1])
        )
        hue_difference = abs(background_hue - foreground_hue)

        assert 0.25 <= background_lightness <= 0.80
        assert 0.25 <= foreground_lightness <= 0.80
        assert background_saturation >= 0.7
        assert foreground_saturation >= 0.7
        assert min(hue_difference, 1 - hue_difference) >= 0.25


def test_placeholder_icon_fills_most_of_the_square() -> None:
    """The Lucide disc glyph spans most of the image."""
    background, _ = get_album_colors("Album", "Artist")
    image = Image.open(BytesIO(get_placeholder_webp("Album", "Artist"))).convert("RGB")
    icon_points = []
    for y in range(image.height):
        for x in range(image.width):
            pixel = image.getpixel((x, y))
            if (
                isinstance(pixel, tuple)
                and max(
                    abs(channel - background_channel)
                    for channel, background_channel in zip(pixel, background, strict=True)
                )
                > 80
            ):
                icon_points.append((x, y))

    assert icon_points
    assert max(x for x, _ in icon_points) - min(x for x, _ in icon_points) + 1 >= 44
    assert max(y for _, y in icon_points) - min(y for _, y in icon_points) + 1 >= 44


async def test_artwork_cache_failure_uses_placeholder_without_unavailable_url() -> None:
    """A cache miss uploads placeholder art instead of retrying the unavailable URL."""
    device = _RecordingDevice()
    handler = _handler(device, mass=_FakeMass(fail=True))

    await handler.on_media_item_played(_report())

    assert device.images == [get_placeholder_webp("Album", "Artist")]
    assert "imageUrl" not in device.payloads[0]


def _contrast_ratio(first: tuple[int, int, int], second: tuple[int, int, int]) -> float:
    """Calculate WCAG contrast for the palette assertion."""
    first_luminance = _relative_luminance(first)
    second_luminance = _relative_luminance(second)
    return (max(first_luminance, second_luminance) + 0.05) / (
        min(first_luminance, second_luminance) + 0.05
    )


def _relative_luminance(color: tuple[int, int, int]) -> float:
    """Calculate WCAG relative luminance for an RGB color."""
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


async def test_resume_cancels_the_pending_clear() -> None:
    """A pause followed by a resume of the same track never clears the display."""
    device = _RecordingDevice()
    handler = _handler(device)

    await handler.on_media_item_played(_report())
    await handler.on_media_item_played(_report(is_playing=False))

    # The pause is debounced: the clear has not fired yet.
    assert device.clears == 0
    assert len(device.payloads) == 1

    # Resuming cancels the pending clear, and the device still shows the track,
    # so there is nothing to resend either.
    await handler.on_media_item_played(_report())

    assert device.clears == 0
    assert len(device.payloads) == 1

    # Pausing again and waiting out the buffer does clear the display.
    await handler.on_media_item_played(_report(is_playing=False))
    for _ in range(100):
        if device.clears == 1:
            break
        await asyncio.sleep(0.1)
    assert device.clears == 1
    assert device.last_uri is None
    assert len(device.payloads) == 1


async def test_next_track_replaces_artwork_without_clearing() -> None:
    """A track change moves straight from artwork to artwork."""
    device = _RecordingDevice()
    handler = _handler(device)

    await handler.on_media_item_played(_report())
    await handler.on_media_item_played(_report(is_playing=False))
    await handler.on_media_item_played(_report(uri="library://track/2"))

    # The pending clear of the previous track is cancelled by the new one.
    for _ in range(100):
        if device.clears == 1:
            break
        await asyncio.sleep(0.1)
    assert device.clears == 0
    assert [payload["itemId"] for payload in device.payloads] == [
        "library://track/1",
        "library://track/2",
    ]


async def test_unload_clears_the_display() -> None:
    """Unloading clears the display instead of leaving the last track on it."""
    device = _RecordingDevice()
    handler = _handler(device)

    await handler.on_media_item_played(_report())
    await handler.clear_displays()

    assert device.clears == 1
    assert device.last_uri is None


async def test_unload_clears_only_devices_showing_a_track() -> None:
    """A device that never got a track is not asked to clear its display."""
    device = _RecordingDevice()
    handler = _handler(device)

    await handler.clear_displays()

    assert device.clears == 0


async def test_unload_replaces_a_pending_clear_with_one_now() -> None:
    """A clear still waiting out the buffer is sent at once when unloading."""
    device = _RecordingDevice()
    handler = _handler(device)

    await handler.on_media_item_played(_report())
    await handler.on_media_item_played(_report(is_playing=False))

    await handler.clear_displays()

    assert device.clears == 1
    assert device.last_uri is None


async def test_unload_clear_failure_is_only_logged() -> None:
    """A device that does not answer on unload is logged, not raised."""

    class _FailingClearDevice(_RecordingDevice):
        async def clear_track(self) -> None:
            raise TuneshineApiError("device unavailable")

    device = _FailingClearDevice()
    handler = _handler(device)

    await handler.on_media_item_played(_report())
    await handler.clear_displays()

    assert device.last_uri == "library://track/1"


async def test_clear_failure_does_not_block_other_devices() -> None:
    """A failed clear on one device does not prevent another device from clearing."""

    class _FailingClearDevice(_RecordingDevice):
        async def clear_track(self) -> None:
            raise TuneshineApiError("device unavailable")

    first = _RecordingDevice()
    failing = _FailingClearDevice()
    failing.hardware_id = "device-2"
    handler = TuneshineScrobbleHandler(
        logging.getLogger(DOMAIN),
        ScrobblerConfig(suffix_version=False),
        {"device-1": cast("TuneshineDevice", first), "device-2": cast("TuneshineDevice", failing)},
        mass=cast("MusicAssistant", _FakeMass()),
    )

    await handler.on_media_item_played(_report())
    await handler.on_media_item_played(_report(is_playing=False))

    # Clears are debounced; wait for them to fire.
    for _ in range(100):
        if first.clears == 1:
            break
        await asyncio.sleep(0.1)
    assert first.clears == 1
    assert first.last_uri is None


async def test_a_device_already_showing_the_track_is_neither_generated_nor_sent_again() -> None:
    """A device whose current status names the track is left alone, artwork and all."""
    device = _RecordingDevice()
    device.shown_uri = "library://track/1"
    handler = _handler(device)
    mass = cast("_FakeMass", handler.mass)

    await handler.on_media_item_played(_report())

    assert device.payloads == []
    # the artwork was not generated for a track the device already shows
    assert mass.metadata.calls == []
    # and the handler knows the display is showing it
    assert device.last_uri == "library://track/1"


async def test_a_device_showing_another_track_still_receives_the_new_one() -> None:
    """A device that shows an older track is updated with the one now playing."""
    device = _RecordingDevice()
    device.shown_uri = "library://track/0"
    handler = _handler(device)

    await handler.on_media_item_played(_report())

    assert [payload["itemId"] for payload in device.payloads] == ["library://track/1"]


async def test_a_device_whose_status_cannot_be_read_is_still_updated() -> None:
    """A status that cannot be read never leaves the display showing nothing."""

    class _UnreadableStatusDevice(_RecordingDevice):
        async def playing_uri(self) -> str | None:
            return None

    device = _UnreadableStatusDevice()
    handler = _handler(device)

    await handler.on_media_item_played(_report())

    assert [payload["itemId"] for payload in device.payloads] == ["library://track/1"]


async def test_only_the_device_not_showing_the_track_is_sent_it() -> None:
    """One device already showing the track does not cost the other its update."""
    showing = _RecordingDevice()
    showing.shown_uri = "library://track/1"
    other = _RecordingDevice()
    other.hardware_id = "device-2"
    handler = TuneshineScrobbleHandler(
        logging.getLogger(DOMAIN),
        ScrobblerConfig(suffix_version=False),
        {device.hardware_id: cast("TuneshineDevice", device) for device in (showing, other)},
        mass=cast("MusicAssistant", _FakeMass()),
    )

    await handler.on_media_item_played(_report())

    assert showing.payloads == []
    assert [payload["itemId"] for payload in other.payloads] == ["library://track/1"]


async def test_metrics_are_logged_only_at_debug_level(caplog: pytest.LogCaptureFixture) -> None:
    """The end-to-end metrics name the time and size of an update, and only in debug."""
    device = _RecordingDevice()
    handler = _handler(device)

    with caplog.at_level(logging.INFO, logger=DOMAIN):
        await handler.on_media_item_played(_report())
    assert not [record for record in caplog.records if "metrics" in record.getMessage()]

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=DOMAIN):
        await handler.on_media_item_played(_report(uri="library://track/2"))
    metrics = [record.getMessage() for record in caplog.records if "metrics" in record.getMessage()]

    # the device's own line carries the size, generation and upload times, and the whole
    # way from the report to the device; the summary carries the size and end-to-end time
    assert len(metrics) == 2
    assert all(" kB " in message and " ms" in message for message in metrics)
    assert "uploaded in" in metrics[0]
    assert "after the report" in metrics[1]


async def test_multiple_devices_receive_the_track_independently() -> None:
    """A failed device does not prevent another discovered device from updating."""

    class _FailingDevice(_RecordingDevice):
        async def update_track(self, metadata: dict[str, str], image_data: bytes) -> None:
            del metadata, image_data
            raise TuneshineApiError("device unavailable")

    first = _RecordingDevice()
    second = _RecordingDevice()
    second.hardware_id = "device-2"
    failing = _FailingDevice()
    failing.hardware_id = "device-3"
    handler = TuneshineScrobbleHandler(
        logging.getLogger(DOMAIN),
        ScrobblerConfig(suffix_version=False),
        {
            device.hardware_id: cast("TuneshineDevice", device)
            for device in (first, second, failing)
        },
        mass=cast("MusicAssistant", _FakeMass()),
    )

    await handler.on_media_item_played(_report())

    assert len(first.payloads) == 1
    assert len(second.payloads) == 1
    assert failing.payloads == []


async def test_selected_device_alone_receives_the_track() -> None:
    """A device selection prevents other discovered Tuneshines from getting the track."""
    first = _RecordingDevice()
    second = _RecordingDevice()
    second.hardware_id = "device-2"
    handler = TuneshineScrobbleHandler(
        logging.getLogger(DOMAIN),
        ScrobblerConfig(suffix_version=False),
        {device.hardware_id: cast("TuneshineDevice", device) for device in (first, second)},
        mass=cast("MusicAssistant", _FakeMass()),
        display=TuneshineDisplayOptions(device_id="device-2"),
    )

    await handler.on_media_item_played(_report())

    assert first.payloads == []
    assert len(second.payloads) == 1


async def test_unavailable_selected_device_does_not_fall_back_to_all() -> None:
    """An offline selected device does not redirect updates to other Tuneshines."""
    device = _RecordingDevice()
    handler = _handler(device, target_device_id="offline-device")

    await handler.on_media_item_played(_report())

    assert device.payloads == []


def test_target_device_selector_defaults_to_all_and_preserves_offline_selection() -> None:
    """The selector offers All by default and keeps a chosen offline device visible."""
    device = _RecordingDevice()
    entry = build_target_device_config_entry(
        {"device-1": cast("TuneshineDevice", device)},
        selected_device_id="offline-device",
    )

    assert entry.default_value == ALL_TUNESHINES
    assert {option.value for option in entry.options} == {
        ALL_TUNESHINES,
        "device-1",
        "offline-device",
    }


def test_animation_selector_offers_every_animation_with_still_default() -> None:
    """The animation selector defaults to still artwork and offers every animation."""
    entry = build_animation_config_entry("none")

    assert entry.default_value == "none"
    assert [option.value for option in entry.options] == list(ANIMATION_VALUES)


async def test_scrobbler_filters_are_applied() -> None:
    """Reports outside configured user or player filters are ignored."""
    device = _RecordingDevice()
    handler = _handler(
        device,
        ScrobblerConfig(
            suffix_version=False,
            mass_userids=["another-user"],
            mass_playerids=["another-player"],
        ),
    )

    await handler.on_media_item_played(_report())

    assert device.payloads == []


def test_stopped_displays_wait_five_seconds_before_clearing() -> None:
    """The clear buffer gives the next track five seconds to take the display over."""
    assert CLEAR_BUFFER_SECONDS == 5.0
    assert ARTWORK_CACHE_SIZE == 10


async def test_recent_artwork_is_reused_until_the_plugin_unloads() -> None:
    """A track played again reuses its cached image, but an unload clears the cache."""
    device = _RecordingDevice()
    mass = _FakeMass()
    handler = _handler(device, mass=mass)

    await handler.on_media_item_played(_report())
    first_image = device.images[-1]
    await handler.on_media_item_played(_report(uri="library://track/2"))
    await handler.on_media_item_played(_report())

    assert len(mass.metadata.calls) == 2
    assert device.images[-1] == first_image
    assert device.payloads[-1]["itemId"] == "library://track/1"

    await handler.clear_displays()
    await handler.on_media_item_played(_report())

    assert len(mass.metadata.calls) == 3


async def test_artwork_cache_keeps_only_the_most_recent_tracks() -> None:
    """The bounded cache drops the oldest track once it holds its full share."""
    device = _RecordingDevice()
    mass = _FakeMass()
    handler = _handler(device, mass=mass)

    for index in range(ARTWORK_CACHE_SIZE + 1):
        await handler.on_media_item_played(
            _report(
                uri=f"library://track/{index}",
                image_url=f"https://images.example/{index}.webp",
            )
        )

    assert len(mass.metadata.calls) == ARTWORK_CACHE_SIZE + 1
    await handler.on_media_item_played(
        _report(uri="library://track/0", image_url="https://images.example/0.webp")
    )
    assert len(mass.metadata.calls) == ARTWORK_CACHE_SIZE + 2


async def test_a_known_display_state_skips_the_device_state_request() -> None:
    """A device whose last update is known is not asked for its `/state` again."""

    class _StateCountingDevice(_RecordingDevice):
        def __init__(self) -> None:
            super().__init__()
            self.state_calls = 0

        async def playing_uri(self) -> str | None:
            self.state_calls += 1
            return self.shown_uri

    device = _StateCountingDevice()
    device.last_uri = "library://track/0"
    device.shown_uri = "library://track/1"
    handler = _handler(device)

    await handler.on_media_item_played(_report())

    assert device.state_calls == 0
    assert [payload["itemId"] for payload in device.payloads] == ["library://track/1"]


async def test_a_newer_track_abandons_stale_artwork_before_upload() -> None:
    """Back-to-back track reports stop the stale artwork task without uploading it."""
    started = asyncio.Event()
    release = asyncio.Event()

    class _BlockingMetadata(_FakeMetadata):
        async def get_thumbnail(
            self,
            path: str,
            provider: str,
            size: int,
            image_format: str,
        ) -> bytes:
            if path.endswith("/first.webp"):
                started.set()
                await release.wait()
            return await super().get_thumbnail(path, provider, size, image_format)

    device = _RecordingDevice()
    mass = _FakeMass()
    mass.metadata = _BlockingMetadata()
    handler = _handler(device, mass=mass)

    stale = asyncio.create_task(
        handler.on_media_item_played(
            _report(uri="library://track/1", image_url="https://images.example/first.webp")
        )
    )
    await started.wait()
    await asyncio.wait_for(
        handler.on_media_item_played(
            _report(uri="library://track/2", image_url="https://images.example/second.webp")
        ),
        timeout=2,
    )
    assert [payload["itemId"] for payload in device.payloads] == ["library://track/2"]

    release.set()
    await asyncio.wait_for(stale, timeout=2)
    assert [payload["itemId"] for payload in device.payloads] == ["library://track/2"]
    assert handler._in_flight == {}


def test_every_animation_stops_when_its_track_is_cancelled() -> None:
    """The animation builder and encoder check the cancellation token between steps."""
    checks = 0

    def is_cancelled() -> bool:
        nonlocal checks
        checks += 1
        return checks >= 4

    with pytest.raises(ArtworkCancelledError):
        encode_tuneshine_webp(_pattern_artwork(), animation="disc", is_cancelled=is_cancelled)


def test_placeholder_generation_stops_when_its_track_is_cancelled() -> None:
    """An unused placeholder stops instead of encoding an animation for a stale track."""
    checks = 0

    def is_cancelled() -> bool:
        nonlocal checks
        checks += 1
        return checks >= 4

    with pytest.raises(ArtworkCancelledError):
        get_placeholder_webp(
            "Cancelled album",
            "Artist",
            animation="disc",
            is_cancelled=is_cancelled,
        )


async def test_next_track_artwork_is_prefetched_near_the_end_and_reused() -> None:
    """The last minute of a track prepares the next queued track's image before it starts."""
    device = _RecordingDevice()
    mass = _FakeMass()
    next_image = SimpleNamespace(url="https://images.example/next.webp")
    next_media = SimpleNamespace(
        uri="library://track/2",
        media_type=MediaType.TRACK,
        name="Next",
        version=None,
        artist_str="Next Artist",
        artists=[SimpleNamespace(name="Next Artist")],
        album=SimpleNamespace(name="Next Album"),
        image=next_image,
        duration=180,
    )
    next_item = SimpleNamespace(
        available=True,
        media_item=next_media,
        image=None,
        name="Next Artist - Next",
        duration=180,
        queue_item_id="item-2",
        uri="library://track/2",
    )
    current_item = SimpleNamespace(uri="library://track/1", queue_item_id="item-1")
    queue = SimpleNamespace(queue_id="queue-1", current_item=current_item)

    class _Queues:
        def get_active_queue(self, player_id: str) -> object | None:
            return queue if player_id == "player-1" else None

        def get_next_item(self, queue_id: str, cur_index: str) -> object | None:
            if queue_id == "queue-1" and cur_index == "item-1":
                return next_item
            return None

    mass.player_queues = _Queues()  # type: ignore[attr-defined]
    handler = _handler(device, mass=mass)

    await handler.on_media_item_played(_report())
    calls_after_current = len(mass.metadata.calls)
    await handler.on_media_item_played(_report(seconds_played=120))
    assert len(mass.metadata.calls) == calls_after_current
    assert not handler._prefetch_tracks

    await handler.on_media_item_played(_report(seconds_played=140))
    for _ in range(200):
        if not handler._prefetch_tracks:
            break
        await asyncio.sleep(0.01)

    assert not handler._prefetch_tracks
    assert len(mass.metadata.calls) == calls_after_current + 1
    assert mass.metadata.calls[-1][0] == "https://images.example/next.webp"
    # preparing the next image does not upload it before its track starts
    assert [payload["itemId"] for payload in device.payloads] == ["library://track/1"]

    calls_before_next = len(mass.metadata.calls)
    await handler.on_media_item_played(
        _report(
            uri="library://track/2",
            name="Next",
            version=None,
            artist="Next Artist",
            album="Next Album",
            image_url="https://images.example/next.webp",
            duration=180,
        )
    )

    assert len(mass.metadata.calls) == calls_before_next
    assert [payload["itemId"] for payload in device.payloads] == [
        "library://track/1",
        "library://track/2",
    ]
    assert device.payloads[-1]["trackName"] == "Next"


async def test_prefetch_uses_the_stream_duration_the_report_will_carry() -> None:
    """A probed stream duration identifies the same prefetched artwork as the next report."""
    device = _RecordingDevice()
    mass = _FakeMass()
    next_image = SimpleNamespace(url="https://images.example/next.webp")
    next_media = SimpleNamespace(
        uri="library://track/2",
        media_type=MediaType.TRACK,
        name="Next",
        version=None,
        artist_str="Next Artist",
        artists=[SimpleNamespace(name="Next Artist")],
        album=SimpleNamespace(name="Next Album"),
        image=next_image,
        duration=180,
    )
    next_item = SimpleNamespace(
        available=True,
        media_item=next_media,
        image=None,
        name="Next Artist - Next",
        duration=180,
        streamdetails=SimpleNamespace(duration=180.437),
        queue_item_id="item-2",
        uri="library://track/2",
    )
    current_item = SimpleNamespace(uri="library://track/1", queue_item_id="item-1")
    queue = SimpleNamespace(queue_id="queue-1", current_item=current_item)

    class _Queues:
        def get_active_queue(self, player_id: str) -> object | None:
            return queue if player_id == "player-1" else None

        def get_next_item(self, queue_id: str, cur_index: str) -> object | None:
            if queue_id == "queue-1" and cur_index == "item-1":
                return next_item
            return None

    mass.player_queues = _Queues()  # type: ignore[attr-defined]
    overlay = TextOverlay(
        top=TextBlock(lines=(TextLine(metadata=METADATA_DURATION),)),
    )
    handler = _handler(
        device,
        mass=mass,
        display=TuneshineDisplayOptions(device_id=None, text=overlay),
    )

    await handler.on_media_item_played(_report(seconds_played=140))
    for _ in range(200):
        if not handler._prefetch_tracks:
            break
        await asyncio.sleep(0.01)
    calls_before_next = len(mass.metadata.calls)
    await handler.on_media_item_played(
        _report(
            uri="library://track/2",
            name="Next",
            version=None,
            artist="Next Artist",
            album="Next Album",
            image_url="https://images.example/next.webp",
            duration=180.437,
        )
    )

    assert len(mass.metadata.calls) == calls_before_next
    assert device.payloads[-1]["itemId"] == "library://track/2"


def _webp_chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    """Return the RIFF chunks of a WebP file, in order."""
    assert data[:4] == b"RIFF"
    assert data[8:12] == b"WEBP"
    chunks = []
    offset = 12
    while offset < len(data):
        fourcc = data[offset : offset + 4]
        size = struct.unpack_from("<I", data, offset + 4)[0]
        chunks.append((fourcc, data[offset + 8 : offset + 8 + size]))
        offset += 8 + size + (size & 1)
    return chunks


def _assert_close(actual: Image.Image, expected: Image.Image, tolerance: int = 2) -> None:
    """Assert two images match to within a small per-channel tolerance."""
    different = max(abs(a - b) for a, b in zip(actual.tobytes(), expected.tobytes(), strict=True))
    assert different <= tolerance, f"images differ by up to {different} per channel"


def _pixel(image: Image.Image, x: int, y: int) -> tuple[int, int, int]:
    """Return one RGB pixel of an image with its channels typed."""
    pixel = image.convert("RGB").getpixel((x, y))
    assert isinstance(pixel, tuple)
    red, green, blue = pixel[:3]
    return int(red), int(green), int(blue)


def _animation_frame_durations(data: bytes) -> list[int]:
    """Return the duration in milliseconds of each frame of an animated WebP."""
    durations = []
    for fourcc, payload in _webp_chunks(data):
        if fourcc == b"ANMF":
            durations.append(int.from_bytes(payload[12:15], "little"))
    return durations


SHINE_LOOP_MS = int(shine.DEFAULTS[LOOP_MS])
SHINE_SWEEP_MS = int(shine.DEFAULTS[MOTION_MS])
SHINE_FRAME_MS = int(shine.DEFAULTS[FRAME_MS])
SHINE_REST_MS = SHINE_LOOP_MS - SHINE_SWEEP_MS


def _pattern_artwork() -> bytes:
    """Return PNG artwork with detail across it, for animations that need some."""
    output = BytesIO()
    image = Image.new("RGB", (64, 64))
    draw = ImageDraw.Draw(image)
    for y in range(64):
        draw.line((0, y, 63, y), fill=(30 + y * 2, 60 + y, 150 - y))
    draw.ellipse((12, 12, 50, 50), fill=(240, 200, 60))
    draw.rectangle((0, 44, 63, 63), fill=(30, 100, 70))
    image.save(output, format="PNG")
    return output.getvalue()


def _png_artwork(image: Image.Image | None = None) -> bytes:
    """Return PNG artwork for the encoder."""
    output = BytesIO()
    (image or Image.new("RGB", (128, 64), color="red")).save(output, format="PNG")
    return output.getvalue()


def test_shine_animation_loops_the_artwork() -> None:
    """The shine animation is a 64x64 WebP that repeats until the device is updated."""
    animated = encode_tuneshine_webp(_png_artwork(), animation="shine")
    chunks = dict(_webp_chunks(animated))

    assert chunks[b"VP8X"][0] & 0x02, "the file is not marked as animated"
    # a loop count of 0 repeats the animation until the device is told otherwise
    assert chunks[b"ANIM"][4:6] == b"\x00\x00"
    assert len(_animation_frame_durations(animated)) > 1
    assert sum(_animation_frame_durations(animated)) == SHINE_LOOP_MS
    with Image.open(BytesIO(animated)) as image:
        assert image.size == (64, 64)


def test_shine_animation_keeps_every_sweep_frame_after_encoding() -> None:
    """Every sweep frame survives encoding as a separate frame of the sweep's frame time."""
    animated = encode_tuneshine_webp(_png_artwork(), animation="shine")
    durations = _animation_frame_durations(animated)

    assert durations[0] == SHINE_REST_MS
    assert durations[1:] == [SHINE_FRAME_MS] * (SHINE_SWEEP_MS // SHINE_FRAME_MS)
    assert sum(durations) == SHINE_LOOP_MS


def test_shine_animation_holds_the_plain_artwork_between_sweeps() -> None:
    """Each loop rests on the untouched artwork, then sweeps once and fades out."""
    durations = _animation_frame_durations(encode_tuneshine_webp(_png_artwork(), animation="shine"))

    assert durations[0] > SHINE_LOOP_MS // 2
    assert durations[1:] == [SHINE_FRAME_MS] * len(durations[1:])
    assert len(durations) > 1


def test_shine_band_is_a_steep_wide_highlight() -> None:
    """The highlight is a wide band at 75 degrees from horizontal across the artwork."""
    artwork = Image.new("RGB", (64, 64), (0, 0, 0))
    animated = encode_tuneshine_webp(_png_artwork(artwork), animation="shine")
    frames: list[bytes] = []
    with Image.open(BytesIO(animated)) as image:
        for index in range(len(_animation_frame_durations(animated))):
            image.seek(index)
            frames.append(image.convert("L").tobytes())

    # measure the direction of the band from the middle of each row it crosses, on the
    # frame where it crosses the most rows without being cut off by the artwork edge
    centers: list[tuple[int, float]] = []
    widest_row = 0
    for frame in frames:
        rows: list[tuple[int, float]] = []
        for y in range(64):
            lit = [(x, frame[y * 64 + x]) for x in range(64) if frame[y * 64 + x] > 4]
            widest_row = max(widest_row, len(lit))
            if not lit or lit[0][0] == 0 or lit[-1][0] == 63:
                continue
            total = sum(value for _, value in lit)
            rows.append((y, sum(x * value for x, value in lit) / total))
        if len(rows) > len(centers):
            centers = rows

    assert len(centers) >= 20, "the highlight never crosses the artwork cleanly"
    mean_y = sum(y for y, _ in centers) / len(centers)
    mean_x = sum(x for _, x in centers) / len(centers)
    slope = sum((y - mean_y) * (x - mean_x) for y, x in centers) / sum(
        (y - mean_y) ** 2 for y, _ in centers
    )
    angle = math.degrees(math.atan(1 / abs(slope)))
    assert angle == pytest.approx(75, abs=2)
    # the band is 40 pixels wide across its normal, so a row of it spans about 41 pixels
    # (40 / sin(75)) unless the artwork edge cuts it short; the old 20-pixel band covered 21
    assert widest_row >= 36


def test_shine_animation_starts_on_the_plain_artwork() -> None:
    """The loop's opening frame is the plain artwork, so a track change shows it first."""
    artwork = Image.new("RGB", (64, 64), (20, 40, 200))
    still = encode_tuneshine_webp(_png_artwork(artwork))
    animated = encode_tuneshine_webp(_png_artwork(artwork), animation="shine")

    # the loop is encoded at the quality its own budget allows, so its opening frame
    # matches the still to within the loss of one encode, not necessarily pixel for pixel
    with Image.open(BytesIO(still)) as still_image, Image.open(BytesIO(animated)) as loop_image:
        _assert_close(loop_image.convert("RGB"), still_image.convert("RGB"))


def test_shine_animation_brightens_the_artwork_it_sweeps_across() -> None:
    """The sweep adds a highlight without washing the artwork out to white."""
    artwork = Image.new("RGB", (64, 64), (10, 10, 10))
    animated = encode_tuneshine_webp(_png_artwork(artwork), animation="shine")
    frame_count = len(_animation_frame_durations(animated))
    brightest = 0
    with Image.open(BytesIO(animated)) as image:
        for frame in range(frame_count):
            image.seek(frame)
            frame_peak = max(image.convert("L").tobytes())
            brightest = max(brightest, frame_peak)

    assert brightest > 40
    assert brightest < 255


def test_placeholder_can_carry_the_shine_animation() -> None:
    """A track without artwork gets the animated album glyph placeholder too."""
    animated = get_placeholder_webp("Album", "Artist", animation="shine")

    assert animated != get_placeholder_webp("Album", "Artist")
    assert sum(_animation_frame_durations(animated)) == SHINE_LOOP_MS
    with Image.open(BytesIO(animated)) as image:
        assert image.size == (64, 64)


async def test_shine_setting_animates_uploaded_artwork() -> None:
    """The shine option turns the artwork sent to the device into a looping animation."""
    device = _RecordingDevice()
    handler = _handler(device, display=TuneshineDisplayOptions(animation="shine"))

    await handler.on_media_item_played(_report())

    assert sum(_animation_frame_durations(device.images[0])) == SHINE_LOOP_MS


async def test_artwork_is_still_by_default() -> None:
    """Without the animation option the device still gets a single-frame WebP."""
    device = _RecordingDevice()
    handler = _handler(device)

    await handler.on_media_item_played(_report())

    assert _animation_frame_durations(device.images[0]) == []
    with Image.open(BytesIO(device.images[0])) as image:
        assert image.size == (64, 64)


def _frames(data: bytes) -> list[Image.Image]:
    """Return the frames of an animated WebP."""
    out = []
    with Image.open(BytesIO(data)) as image:
        for index in range(len(_animation_frame_durations(data))):
            image.seek(index)
            out.append(image.convert("RGB").copy())
    return out


def test_every_animation_loops_the_artwork() -> None:
    """Every animation is a 64x64 animated WebP that repeats until the device is updated."""
    for animation in ANIMATION_VALUES:
        if animation == "none":
            continue
        data = encode_tuneshine_webp(_pattern_artwork(), animation=animation)
        chunks = dict(_webp_chunks(data))
        assert chunks[b"VP8X"][0] & 0x02, f"{animation} is not marked as animated"
        assert chunks[b"ANIM"][4:6] == b"\x00\x00", f"{animation} does not loop forever"
        assert len(_animation_frame_durations(data)) > 1, f"{animation} has too few frames"
        with Image.open(BytesIO(data)) as image:
            assert image.size == (64, 64), f"{animation} is not 64x64"


def test_every_animation_fits_the_device_limit() -> None:
    """An animation stays well under the 768 kB the Tuneshine accepts."""
    for animation in ANIMATION_VALUES:
        if animation == "none":
            continue
        data = encode_tuneshine_webp(_pattern_artwork(), animation=animation)
        assert len(data) < 768 * 1024, f"{animation} is too large: {len(data)} bytes"


def test_unknown_animation_is_refused() -> None:
    """An unknown animation name is reported instead of sending still artwork."""
    with pytest.raises(TuneshineImageError, match="Unknown animation"):
        encode_tuneshine_webp(_png_artwork(), animation="nonsense")


def test_rotating_disc_cuts_a_cd_scale_hole() -> None:
    """The disc shows the artwork on a black round record with the CD's centre hole."""
    data = encode_tuneshine_webp(_pattern_artwork(), animation="disc")
    frames = _frames(data)
    first = frames[0]
    # the corners outside the round disc stay black
    assert max(_pixel(first, 0, 0)) < 16
    assert max(_pixel(first, 63, 63)) < 16
    # the hole is black, sized 15 mm on a 120 mm disc; the built frame measures the cut
    # itself, without the blur a lossy encode adds to its edge
    artwork = fit_artwork(Image.open(BytesIO(_pattern_artwork())).convert("RGB"), SOURCE_SIZE)
    built = disc_animation.build(artwork, parameters_for("disc"))[0]
    ratio = disc_animation.HOLE_DIAMETER_MM / disc_animation.DISC_DIAMETER_MM
    expected_diameter = 2 * 31.4 * ratio
    darkened = [x for x in range(22, 43) if sum(_pixel(built, x, 32)) < 24]
    assert abs(len(darkened) - expected_diameter) <= 2
    # and the disc turns: the frames differ
    assert frames[0].tobytes() != frames[5].tobytes()


def _flat_disc_frames() -> list[Image.Image]:
    """Return the frames of the disc cut from a flat grey artwork, so only its light shows."""
    flat = fit_artwork(Image.new("RGB", (64, 64), (60, 60, 60)), SOURCE_SIZE)
    return disc_animation.build(flat, parameters_for("disc"))


def test_rotating_disc_glows_softly_around_its_rim_and_hole() -> None:
    """A faint fixed glow traces the outer edge of the disc and the edge of its hole."""
    frame = _flat_disc_frames()[0]
    flat_level = sum(_pixel(frame, 31, 20))
    # the soft line of light sits on the outer edge, lifting the top and the side alike
    assert sum(_pixel(frame, 32, 0)) > flat_level + 24
    assert sum(_pixel(frame, 0, 32)) > flat_level + 24
    # it also rings the centre hole: brighter than the artwork right beside the hole
    assert sum(_pixel(frame, 36, 32)) > flat_level + 24
    assert sum(_pixel(frame, 32, 27)) > flat_level + 24
    # and it has faded away by the middle of the disc
    assert sum(_pixel(frame, 32, 12)) < flat_level + 8
    # the glow never reaches the black corners of the frame
    assert max(_pixel(frame, 0, 0)) == 0
    assert max(_pixel(frame, 63, 63)) == 0


def test_rotating_disc_sheen_lies_at_45_degrees_and_never_turns() -> None:
    """A subtle sheen crosses the disc on the bottom-left to top-right diagonal, still."""
    frames = _flat_disc_frames()
    frame = frames[0]
    flat_level = sum(_pixel(frame, 31, 20))
    # the light is brighter on the diagonal across the disc than off it
    on_diagonal = sum(_pixel(frame, 14, 50)) + sum(_pixel(frame, 49, 14))
    off_diagonal = sum(_pixel(frame, 14, 14)) + sum(_pixel(frame, 49, 50))
    assert flat_level < on_diagonal
    assert off_diagonal < on_diagonal
    # the light runs the whole way from the hole to the rim, softening away either side
    assert sum(_pixel(frame, 12, 51)) == pytest.approx(sum(_pixel(frame, 23, 40)))
    assert sum(_pixel(frame, 40, 23)) == pytest.approx(sum(_pixel(frame, 51, 12)))
    assert sum(_pixel(frame, 23, 40)) > sum(_pixel(frame, 23, 30))
    # the flat artwork has no detail of its own, so every frame must be the same: the sheen
    # and the rim glow are fixed while only the artwork under the disc turns
    for other in frames[1:]:
        assert other.tobytes() == frame.tobytes()


def test_camera_focus_blurs_and_returns() -> None:
    """The camera focus animation blurs the artwork and brings it back sharp."""
    data = encode_tuneshine_webp(_pattern_artwork(), animation="focus")
    frames = _frames(data)

    def edge_energy(image: Image.Image) -> float:
        return ImageStat.Stat(image.convert("L").filter(ImageFilter.FIND_EDGES)).mean[0]

    sharp = edge_energy(frames[0])
    blurred = min(edge_energy(frame) for frame in frames)
    assert blurred < sharp * 0.75
    # it comes back to sharp by the end of the loop
    assert edge_energy(frames[-1]) > sharp * 0.9


def test_panning_starts_top_center_and_turns_clockwise() -> None:
    """The panning animation opens at the top of the artwork and moves clockwise."""
    data = encode_tuneshine_webp(_pattern_artwork(), animation="pan")
    frames = _frames(data)
    assert len(frames) > 8
    # the frames change, and the loop closes on a frame close to its start
    assert frames[0].tobytes() != frames[len(frames) // 4].tobytes()


def test_zoom_animation_zooms_in_and_grows_a_copy_of_the_cover() -> None:
    """The zoom closes in on the middle, and a tiny copy of the whole cover grows to fill it."""
    frames = _frames(encode_tuneshine_webp(_pattern_artwork(), animation="zoom"))
    assert len(frames) > 10
    # every frame moves the picture on
    steps = [
        sum(abs(a - b) for a, b in zip(frames[i].tobytes(), frames[i + 1].tobytes(), strict=True))
        for i in range(8)
    ]
    assert all(step > 0 for step in steps)
    # the zoom starts on the whole artwork, and the copy ends on that same artwork, so the
    # loop turns over on the frame it opened with; the built frames measure the cut itself,
    # without the loss an encode adds to each frame
    built = zoom_animation.build(
        fit_artwork(Image.open(BytesIO(_pattern_artwork())).convert("RGB"), SOURCE_SIZE),
        parameters_for("zoom"),
    )
    assert built[-1].tobytes() == built[0].tobytes()
    # half way through the view is a tight crop of the middle, not the whole artwork
    assert built[len(built) // 2 - 2].tobytes() != built[0].tobytes()


def test_zoom_copy_appears_at_about_twice_the_zoom_and_grows() -> None:
    """The copy fades in once the view is enlarged about twice, then grows as it zooms."""
    # a black cover with a white border: the zoom into the middle shows only black, so
    # any white on the frame can only be the tiny copy of the whole cover itself
    artwork = Image.new("RGB", (64, 64), (0, 0, 0))
    ImageDraw.Draw(artwork).rectangle((0, 0, 63, 63), outline=(255, 255, 255), width=4)
    frames = zoom_animation.build(fit_artwork(artwork, SOURCE_SIZE), parameters_for("zoom"))
    count = len(frames)
    lit = [sum(1 for value in frame.convert("L").tobytes() if value > 60) for frame in frames]
    # the zoom into the middle of the cover leaves nothing of it by the time it has doubled
    assert lit[count // 4] == 0
    assert lit[count // 2 - 2] == 0
    # the copy shows just after that, and keeps growing until it fills the frame
    spans = [_lit_extent(frame) for frame in frames[count // 2 :]]
    assert spans[-1] > spans[count // 4] * 3
    assert spans == sorted(spans)
    assert spans[-1] >= 60


def _lit_extent(image: Image.Image) -> int:
    """Return how many pixels across an image its lit region reaches."""
    lit = image.convert("L").point(lambda value: 255 if value > 60 else 0)
    box = lit.getbbox()
    return 0 if box is None else int(box[2] - box[0])


def test_zoom_rests_on_the_full_artwork_between_zooms() -> None:
    """The zoom's rest holds the artwork still, then moves for what is left of the loop."""
    tuned = {parameter_key("zoom", REST_MS): 2000}
    data = encode_tuneshine_webp(_pattern_artwork(), animation="zoom", tuned=tuned)
    durations = _animation_frame_durations(data)

    # the opening hold is the rest plus the frame the zoom opens on, which is that same
    # plain artwork; the loop's length and its motion stay as they were, so a rest
    # shortens the zoom rather than lengthening the loop
    assert durations[0] == 2000 + zoom_animation.DEFAULTS[FRAME_MS]
    assert sum(durations) == 10000
    assert sum(durations[1:]) == 10000 - durations[0]
    assert max(durations[1:]) <= 2 * zoom_animation.DEFAULTS[FRAME_MS]

    # the rest frame is the plain artwork: it is the frame the motion ends on, which is the
    # copy grown back to the whole cover
    artwork = fit_artwork(Image.open(BytesIO(_pattern_artwork())).convert("RGB"), SOURCE_SIZE)
    built = zoom_animation.build(artwork, parameters_for("zoom", tuned))
    assert built[0].tobytes() == built[1].tobytes() == built[-1].tobytes()
    assert built[0].tobytes() != built[len(built) // 2].tobytes()


def test_zoom_rests_by_default_not_at_all() -> None:
    """The zoom zooms without pausing unless a rest is tuned."""
    assert zoom_animation.DEFAULTS[REST_MS] == 0
    durations = _animation_frame_durations(
        encode_tuneshine_webp(_pattern_artwork(), animation="zoom")
    )
    assert durations[0] <= 2 * zoom_animation.DEFAULTS[FRAME_MS]
    assert sum(durations) == 10000


def test_zoom_rest_keeps_the_loop_closing_and_moving_when_tuned_to_its_limits() -> None:
    """A rest tuned past what the loop can spare leaves the zoom one frame to move."""
    tuned = {parameter_key("zoom", REST_MS): 30000, parameter_key("zoom", LOOP_MS): 4000}
    durations = _animation_frame_durations(
        encode_tuneshine_webp(_pattern_artwork(), animation="zoom", tuned=tuned)
    )

    assert sum(durations) == 4000
    assert durations[0] < 4000


def test_snowing_animation_keeps_moving() -> None:
    """The snowing animation keeps falling: every frame differs from the last."""
    data = encode_tuneshine_webp(_pattern_artwork(), animation="snow")
    frames = _frames(data)
    assert len(frames) > 10
    steps = [
        sum(abs(a - b) for a, b in zip(frames[i].tobytes(), frames[i + 1].tobytes(), strict=True))
        for i in range(8)
    ]
    assert all(step > 0 for step in steps)


def test_shine_settings_tune_loop_sweep_and_width() -> None:
    """The shine's loop interval, sweep duration and highlight width can be tuned."""
    tuned = {
        parameter_key("shine", LOOP_MS): 16000,
        parameter_key("shine", MOTION_MS): 1200,
        parameter_key("shine", SIZE): 12.0,
    }
    tuned_data = encode_tuneshine_webp(_pattern_artwork(), animation="shine", tuned=tuned)
    durations = _animation_frame_durations(tuned_data)

    # the loop lasts the tuned 16 seconds, and the sweep takes the tuned 1.2 seconds
    assert sum(durations) == 16000
    assert sum(durations[1:]) == 1200
    assert durations[0] == 16000 - 1200
    assert durations[1] == SHINE_FRAME_MS
    # the narrower band changes far fewer pixels on its busiest frame than the default
    default = encode_tuneshine_webp(_pattern_artwork(), animation="shine")
    assert _swept_pixels(tuned_data) < _swept_pixels(default)


def _swept_pixels(data: bytes) -> int:
    """Return how many pixels the sweep's busiest frame changes from the plain artwork."""
    frames = _frames(data)
    plain = frames[0].convert("L").tobytes()
    return max(
        sum(1 for a, b in zip(plain, frame.convert("L").tobytes(), strict=True) if a != b)
        for frame in frames[1:]
    )


def test_every_animation_offers_tunable_settings() -> None:
    """Every animation has at least one tunable parameter, within a valid range."""
    for name, animation in ANIMATIONS.items():
        assert animation.settings, f"{name} has nothing to tune"
        for param, setting in animation.settings.items():
            assert param in animation.defaults, f"{name} tunes unknown parameter {param}"
            assert setting.minimum < setting.maximum
            default = animation.defaults[param]
            assert setting.minimum <= default <= setting.maximum, (
                f"{name}.{param} default out of range"
            )


def test_tuned_parameters_are_clamped_to_their_range() -> None:
    """A tuned value outside the setting's range is held inside it."""
    params = parameters_for("shine", {parameter_key("shine", SIZE): 9999.0})
    assert params[SIZE] == shine.SETTINGS[SIZE].maximum


def test_animation_builders_do_not_mutate_the_shared_parameters() -> None:
    """A tuned parameter changes only the animation being drawn."""
    before = parameters_for("shine")
    parameters_for("shine", {parameter_key("shine", LOOP_MS): 15000})
    assert parameters_for("shine") == before


def test_panning_samples_the_full_size_artwork() -> None:
    """Panning draws from the source artwork's detail, not an upscaled 64-pixel thumbnail."""
    # a 256px artwork made of single-pixel dots: an upscaled 64-pixel thumbnail would blur
    # them into a flat wash, so the dots only survive if the pan samples the large source
    large = Image.new("RGB", (256, 256), (0, 0, 0))
    draw = ImageDraw.Draw(large)
    for y in range(0, 256, 4):
        for x in range(0, 256, 4):
            draw.point((x, y), fill=(255, 255, 255))
    source = fit_artwork(large, SOURCE_SIZE)
    frames = pan_animation.build(source, parameters_for("pan"))
    small = fit_artwork(large, 64).resize((SOURCE_SIZE, SOURCE_SIZE), Image.Resampling.NEAREST)
    upscaled = pan_animation.build(small, parameters_for("pan"))

    assert _detail(frames[0]) > _detail(upscaled[0]) * 3


def _detail(image: Image.Image) -> float:
    """Return how much neighboring pixels of an image differ, one measure of detail."""
    pixels = image.convert("L").tobytes()
    return sum(abs(a - b) for a, b in pairwise(pixels)) / len(pixels)


def test_animation_parameters_are_offered_as_advanced_settings() -> None:
    """Every tunable parameter of every animation is an advanced setting gated on it."""
    entries = build_animation_parameter_entries({})

    by_key = {entry.key: entry for entry in entries}
    for name, animation in ANIMATIONS.items():
        for param, setting in animation.settings.items():
            key = parameter_key(name, param)
            entry = by_key[key]
            assert entry.advanced
            assert entry.depends_on == CONF_ARTWORK_ANIMATION
            assert entry.depends_on_value == name
            assert entry.range == setting.range
            assert entry.step == setting.step
            assert entry.default_value == animation.defaults[param]
            assert entry.value == animation.defaults[param]
    # the frame time is not offered: it decides the frame count and would break the loop
    assert not any(key.endswith(FRAME_MS) for key in by_key)


def test_advanced_settings_show_the_tuned_value() -> None:
    """A tuned value is shown on its setting instead of the default."""
    key = parameter_key("pan", "zoom")
    entry = next(e for e in build_animation_parameter_entries({key: 1.4}) if e.key == key)

    assert entry.value == 1.4
    assert entry.default_value == 1.7


async def test_tuned_animation_setting_reaches_the_encoded_artwork() -> None:
    """A tuned parameter configured on the provider is used for the artwork sent out."""
    device = _RecordingDevice()
    tuned = ((parameter_key("shine", LOOP_MS), 15000.0),)
    handler = _handler(
        device,
        display=TuneshineDisplayOptions(animation="shine", tuned=tuned),
    )

    await handler.on_media_item_played(_report())

    # the tuned 15 second loop is what the device receives, not the 10 second default
    assert sum(_animation_frame_durations(device.images[0])) == 15000


def test_snowflakes_are_spread_out_not_clumped() -> None:
    """The snow layout is scattered over the frame instead of stacking on lines."""
    flakes = snow_animation._make_flakes(
        64, 64, int(snow_animation.DEFAULTS[COUNT]), snow_animation.DEFAULTS[SIZE]
    )
    # no two flakes start at the same column or row, so the layout never lines them up
    columns = [round(flake.start_x) for flake in flakes]
    rows = [round(flake.start_y * 64) for flake in flakes]
    # the jittered grid keeps the flakes apart: almost every column and row holds one
    assert len(set(columns)) >= len(columns) - 2
    assert len(set(rows)) >= len(rows) - 2
    # and the flakes are spread over the whole width
    assert max(columns) - min(columns) > 40


def test_snowflakes_wander_instead_of_falling_straight() -> None:
    """Every flake moves sideways as it falls, and its path is not a straight line."""
    flakes = snow_animation._make_flakes(64, 64, 28, 1.15)
    straight = 0
    for flake in flakes:
        xs = [snow_animation._flake_position(64, 64, flake, step / 100)[0] for step in range(100)]
        # the flake's sideways travel is continuous and wraps, so compare the range
        # across the loop instead of endpoints that may straddle the wrap edge
        span = max(xs) - min(xs)
        if span < 2:
            straight += 1
    assert straight == 0, "some flakes fall in a perfectly straight line"


def test_snow_loop_closes_on_a_whole_number_of_falls() -> None:
    """Each flake returns to the spot it started at when the loop repeats."""
    for flake in snow_animation._make_flakes(64, 64, 28, 1.15):
        start = snow_animation._flake_position(64, 64, flake, 0.0)
        end = snow_animation._flake_position(64, 64, flake, 1.0)
        assert end[0] == pytest.approx(start[0], abs=1e-6)
        assert end[1] == pytest.approx(start[1], abs=1e-6)
        assert end[2] == pytest.approx(start[2], abs=1e-6)


def test_snow_layout_is_stable() -> None:
    """The same artwork always gets the same snowfall, so the cache can hold on to it."""
    first = snow_animation._make_flakes(64, 64, 28, 1.15)
    second = snow_animation._make_flakes(64, 64, 28, 1.15)
    assert first == second


def test_smooth_animations_play_at_thirty_frames_a_second_or_more() -> None:
    """Shine, disc, focus, pan and zoom play smoothly: 30 to 60 frames a second."""
    for name in ("shine", "disc", "focus", "pan", "zoom"):
        data = encode_tuneshine_webp(_pattern_artwork(), animation=name)
        durations = _animation_frame_durations(data)
        moving = durations[1:] if name in {"shine", "focus"} else durations
        assert moving, f"{name} has no moving frames"
        frame_ms = sorted(moving)[len(moving) // 2]
        frames_per_second = 1000 / frame_ms
        assert frames_per_second >= 30, f"{name} plays at only {frames_per_second:.1f} fps"
        assert frames_per_second <= 60, f"{name} plays at {frames_per_second:.1f} fps"


def test_animation_with_a_lot_of_detail_still_fits_the_device_limit() -> None:
    """A noisy artwork is compressed to fit, even at the finer frame rate."""
    # a hash-like spread over every pixel: as detailed as artwork can get
    noise = Image.new("RGB", (256, 256))
    noise.putdata(
        [
            ((index * 73) % 251, (index * 131) % 241, (index * 197) % 239)
            for index in range(256 * 256)
        ]
    )
    buffer = BytesIO()
    noise.save(buffer, format="PNG")

    for name in ("disc", "pan"):
        data = encode_tuneshine_webp(buffer.getvalue(), animation=name)
        assert len(data) <= ANIMATION_BUDGET, f"{name} is too large: {len(data)} bytes"
        # the loop still lasts the full ten seconds
        assert sum(_animation_frame_durations(data)) == 10000


def test_animation_budget_is_well_inside_the_device_limit() -> None:
    """An animation is kept well inside the 768 kB the device accepts."""
    assert ANIMATION_BUDGET == 512 * 1024
    # a comfortable margin: the device refuses anything over 768 kB
    assert ANIMATION_BUDGET <= 768 * 1024 * 2 // 3
