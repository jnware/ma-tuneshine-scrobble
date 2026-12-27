"""Tests for now-playing reports sent to Tuneshine devices."""

import logging
from typing import cast

from music_assistant_models.enums import MediaType
from music_assistant_models.playback_progress_report import MediaItemPlaybackProgressReport

from music_assistant.helpers.scrobbler import ScrobblerConfig
from tests import DOMAIN
from tuneshine_scrobble import TuneshineScrobbleHandler
from tuneshine_scrobble.api import TuneshineApiError, TuneshineDevice


class _RecordingDevice:
    """Record updates in place of a local Tuneshine."""

    def __init__(self) -> None:
        """Initialize."""
        self.hardware_id = "device-1"
        self.name = "Tuneshine test"
        self.last_uri: str | None = None
        self.payloads: list[dict[str, str]] = []

    async def update_track(self, metadata: dict[str, str]) -> None:
        """Record one update."""
        self.payloads.append(metadata)


def _report(
    *,
    is_playing: bool = True,
    userid: str = "user-1",
    player_id: str = "player-1",
) -> MediaItemPlaybackProgressReport:
    """Build a track report for the handler."""
    return MediaItemPlaybackProgressReport(
        uri="library://track/1",
        media_type=MediaType.TRACK,
        name="Track",
        version="Live",
        artist="Artist",
        album="Album",
        image_url="https://images.example/cover.webp",
        duration=200,
        seconds_played=0,
        fully_played=False,
        is_playing=is_playing,
        userid=userid,
        player_id=player_id,
    )


def _handler(
    device: _RecordingDevice, config: ScrobblerConfig | None = None
) -> TuneshineScrobbleHandler:
    """Create a handler with one in-memory device."""
    return TuneshineScrobbleHandler(
        logging.getLogger(DOMAIN),
        config or ScrobblerConfig(suffix_version=True),
        {"device-1": cast("TuneshineDevice", device)},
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


async def test_resume_reannounces_the_current_track() -> None:
    """A pause report permits a resumed track to be sent again."""
    device = _RecordingDevice()
    handler = _handler(device)

    await handler.on_media_item_played(_report())
    await handler.on_media_item_played(_report(is_playing=False))
    await handler.on_media_item_played(_report())

    assert len(device.payloads) == 2


async def test_multiple_devices_receive_the_track_independently() -> None:
    """A failed device does not prevent another discovered device from updating."""

    class _FailingDevice(_RecordingDevice):
        async def update_track(self, metadata: dict[str, str]) -> None:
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
    )

    await handler.on_media_item_played(_report())

    assert len(first.payloads) == 1
    assert len(second.payloads) == 1
    assert failing.payloads == []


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
