"""Tests for now-playing reports sent to Tuneshine devices."""

import asyncio
import colorsys
import logging
from collections.abc import Callable
from io import BytesIO
from typing import TYPE_CHECKING, Any, cast

from music_assistant_models.enums import MediaType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.playback_progress_report import MediaItemPlaybackProgressReport
from PIL import Image

from music_assistant.helpers.scrobbler import ScrobblerConfig
from tests import DOMAIN
from tuneshine_scrobble import (
    ALL_TUNESHINES,
    TuneshineScrobbleHandler,
    build_target_device_config_entry,
)
from tuneshine_scrobble.api import TuneshineApiError, TuneshineDevice
from tuneshine_scrobble.images import get_album_colors, get_placeholder_webp

if TYPE_CHECKING:
    from music_assistant import MusicAssistant


class _RecordingDevice:
    """Record updates in place of a local Tuneshine."""

    def __init__(self) -> None:
        """Initialize."""
        self.hardware_id = "device-1"
        self.name = "Tuneshine test"
        self.last_uri: str | None = None
        self.payloads: list[dict[str, str]] = []
        self.images: list[bytes] = []
        self.clears = 0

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


def _report(
    *,
    is_playing: bool = True,
    userid: str = "user-1",
    player_id: str = "player-1",
    image_url: str | None = "https://images.example/cover.webp",
    uri: str = "library://track/1",
) -> MediaItemPlaybackProgressReport:
    """Build a track report for the handler."""
    return MediaItemPlaybackProgressReport(
        uri=uri,
        media_type=MediaType.TRACK,
        name="Track",
        version="Live",
        artist="Artist",
        album="Album",
        image_url=image_url,
        duration=200,
        seconds_played=0,
        fully_played=False,
        is_playing=is_playing,
        userid=userid,
        player_id=player_id,
    )


def _handler(
    device: _RecordingDevice,
    config: ScrobblerConfig | None = None,
    target_device_id: str | None = None,
    mass: _FakeMass | None = None,
) -> TuneshineScrobbleHandler:
    """Create a handler with one in-memory device."""
    return TuneshineScrobbleHandler(
        logging.getLogger(DOMAIN),
        config or ScrobblerConfig(suffix_version=True),
        {"device-1": cast("TuneshineDevice", device)},
        mass=cast("MusicAssistant", mass or _FakeMass()),
        target_device_id=target_device_id,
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
        target_device_id="device-2",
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
