"""Send Music Assistant now-playing updates to Tuneshine devices."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from music_assistant_models.enums import MediaType, ProviderFeature
from zeroconf import ServiceStateChange

from music_assistant.helpers.scrobbler import ScrobblerConfig
from music_assistant.models.plugin import PluginProvider

from .api import TuneshineApiError, TuneshineDevice

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry, ProviderConfig
    from music_assistant_models.playback_progress_report import MediaItemPlaybackProgressReport
    from music_assistant_models.provider import ProviderManifest
    from zeroconf.asyncio import AsyncServiceInfo

    from music_assistant import MusicAssistant
    from music_assistant.models import ProviderInstanceType

SUPPORTED_FEATURES = {ProviderFeature.SCROBBLE}
SUPPORTED_MEDIA_TYPES = frozenset({MediaType.TRACK})


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize the provider."""
    return TuneshineScrobbleProvider(mass, manifest, config, SUPPORTED_FEATURES)


class TuneshineScrobbleProvider(PluginProvider):
    """Scrobble current tracks to every discovered Tuneshine device."""

    def __init__(
        self,
        mass: MusicAssistant,
        manifest: ProviderManifest,
        config: ProviderConfig,
        supported_features: set[ProviderFeature] | None = None,
    ) -> None:
        """Initialize device discovery and playback state."""
        super().__init__(mass, manifest, config, supported_features)
        self._devices: dict[str, TuneshineDevice] = {}
        self._service_device_ids: dict[str, str] = {}
        self._handler: TuneshineScrobbleHandler | None = None

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return the shared scrobbler filters."""
        return tuple(await ScrobblerConfig.get_shared_config_entries(self.mass, None))

    async def loaded_in_mass(self) -> None:
        """Create the report handler after provider registration."""
        await super().loaded_in_mass()
        self._handler = TuneshineScrobbleHandler(
            self.logger,
            ScrobblerConfig.create_from_config(self.config),
            self._devices,
        )

    async def on_media_item_played(self, report: MediaItemPlaybackProgressReport) -> None:
        """Forward a playback report to discovered Tuneshine devices."""
        if self._handler is not None:
            await self._handler.on_media_item_played(report)

    async def on_mdns_service_state_change(
        self, name: str, state_change: ServiceStateChange, info: AsyncServiceInfo | None
    ) -> None:
        """Add, refresh, or remove a Tuneshine discovered through mDNS."""
        if state_change == ServiceStateChange.Removed:
            hardware_id = self._service_device_ids.pop(name, None)
            if hardware_id and hardware_id not in self._service_device_ids.values():
                device = self._devices.pop(hardware_id, None)
                if device:
                    self.logger.info("Tuneshine %s left the network", device.name)
            return

        if info is None:
            self.logger.warning("mDNS reported Tuneshine %s without service information", name)
            return

        try:
            device = TuneshineDevice(self.mass.http_session, _base_url_from_service(info))
            await device.connect()
        except TuneshineApiError as err:
            self.logger.warning("Unable to validate Tuneshine at %s: %s", name, err)
            return

        hardware_id = device.hardware_id
        assert hardware_id is not None
        previous_hardware_id = self._service_device_ids.get(name)
        existing_device = self._devices.get(hardware_id)
        if existing_device:
            device.last_uri = existing_device.last_uri

        self._devices[hardware_id] = device
        self._service_device_ids[name] = hardware_id
        if (
            previous_hardware_id
            and previous_hardware_id != hardware_id
            and previous_hardware_id not in self._service_device_ids.values()
        ):
            self._devices.pop(previous_hardware_id, None)
        self.logger.info("Discovered Tuneshine %s at %s", device.name, device.base_url)


class TuneshineScrobbleHandler:
    """Apply scrobbler filters and update each device once per active track."""

    def __init__(
        self,
        logger: logging.Logger,
        config: ScrobblerConfig,
        devices: dict[str, TuneshineDevice],
    ) -> None:
        """Initialize."""
        self.logger = logger
        self.config = config
        self.devices = devices
        self._in_flight: set[tuple[str, str]] = set()

    async def on_media_item_played(self, report: MediaItemPlaybackProgressReport) -> None:
        """Update selected devices when an eligible track starts playing."""
        if report.media_type not in SUPPORTED_MEDIA_TYPES:
            return
        if self.config.mass_userids and report.userid not in self.config.mass_userids:
            return
        if self.config.mass_playerids and report.player_id not in self.config.mass_playerids:
            return

        devices = list(self.devices.values())
        if not report.is_playing:
            for device in devices:
                if device.last_uri == report.uri:
                    device.last_uri = None
            return

        metadata = self._track_metadata(report)
        await asyncio.gather(
            *(self._update_device(device, report.uri, metadata) for device in devices)
        )

    def _track_metadata(self, report: MediaItemPlaybackProgressReport) -> dict[str, str]:
        """Build the metadata accepted by the Tuneshine image endpoint."""
        track_name = report.name
        if self.config.suffix_version and report.version:
            track_name = f"{track_name} ({report.version})"

        metadata = {
            "trackName": track_name,
            "artistName": report.artist or "Unknown artist",
            "serviceName": "Music Assistant",
            "itemId": report.uri,
            "contentType": "track",
        }
        if report.album:
            metadata["albumName"] = report.album
        if report.image_url:
            if report.image_url.lower().startswith(("http://", "https://")):
                metadata["imageUrl"] = report.image_url
            else:
                self.logger.warning("Skipping unsupported Tuneshine artwork URL scheme")
        return metadata

    async def _update_device(
        self, device: TuneshineDevice, uri: str, metadata: dict[str, str]
    ) -> None:
        """Update one device without resending successful updates to other devices."""
        hardware_id = device.hardware_id
        if hardware_id is None:
            self.logger.error("Skipping uninitialized Tuneshine %s", device.name)
            return
        request_key = (hardware_id, uri)
        if device.last_uri == uri or request_key in self._in_flight:
            return

        self._in_flight.add(request_key)
        try:
            await device.update_track(metadata)
        except TuneshineApiError as err:
            self.logger.warning("Unable to update Tuneshine %s: %s", device.name, err)
        else:
            device.last_uri = uri
            self.logger.debug("Updated Tuneshine %s with track %s", device.name, uri)
        finally:
            self._in_flight.discard(request_key)


def _base_url_from_service(info: AsyncServiceInfo) -> str:
    """Build the local HTTP URL from a resolved Tuneshine mDNS service."""
    host = info.server.rstrip(".") if info.server else ""
    if not host:
        addresses = info.parsed_addresses()
        if not addresses:
            raise TuneshineApiError("mDNS service has no hostname or IP address")
        host = addresses[0]
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{info.port or 80}"
