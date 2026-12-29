"""Send Music Assistant now-playing updates to Tuneshine devices."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Final

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType, MediaType, ProviderFeature
from music_assistant_models.errors import MediaNotFoundError
from zeroconf import ServiceStateChange

from music_assistant.helpers.scrobbler import ScrobblerConfig
from music_assistant.models.plugin import PluginProvider

from .api import TuneshineApiError, TuneshineDevice
from .images import TuneshineImageError, encode_tuneshine_webp, get_placeholder_webp

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.playback_progress_report import MediaItemPlaybackProgressReport
    from music_assistant_models.provider import ProviderManifest
    from zeroconf.asyncio import AsyncServiceInfo

    from music_assistant import MusicAssistant
    from music_assistant.models import ProviderInstanceType

SUPPORTED_FEATURES = {ProviderFeature.SCROBBLE}
SUPPORTED_MEDIA_TYPES = frozenset({MediaType.TRACK})
CONF_TARGET_DEVICE: Final = "target_device"
ALL_TUNESHINES: Final = "all"

# Seconds to wait before clearing a stopped display, so a quick track change
# transitions smoothly instead of flashing blank between artwork updates.
CLEAR_BUFFER_SECONDS: Final = 2.0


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


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize the provider."""
    return TuneshineScrobbleProvider(mass, manifest, config, SUPPORTED_FEATURES)


class TuneshineScrobbleProvider(PluginProvider):
    """Scrobble current tracks to all or one selected Tuneshine device."""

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
        """Return the target device choice and shared scrobbler filters."""
        selected_device_id = self.get_config_value(
            CONF_TARGET_DEVICE, ALL_TUNESHINES, return_type=str
        )
        return (
            *(await ScrobblerConfig.get_shared_config_entries(self.mass, None)),
            build_target_device_config_entry(self._devices, selected_device_id),
        )

    async def loaded_in_mass(self) -> None:
        """Create the report handler after provider registration."""
        await super().loaded_in_mass()
        selected_device_id = self.get_config_value(
            CONF_TARGET_DEVICE, ALL_TUNESHINES, return_type=str
        )
        self._handler = TuneshineScrobbleHandler(
            self.logger,
            ScrobblerConfig.create_from_config(self.config),
            self._devices,
            mass=self.mass,
            target_device_id=(None if selected_device_id == ALL_TUNESHINES else selected_device_id),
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
            if hardware_id is not None:
                device = self._devices.pop(hardware_id, None)
                if device is not None:
                    self.logger.info("Tuneshine %s left the network", device.name)
            return

        await self.service_update(info, name)

    async def service_update(self, info: AsyncServiceInfo | None, name: str) -> None:
        """React to mDNS discovery announcements for Tuneshine devices."""
        if info is None:
            # a device went away: drop it and any pending clear for it
            hardware_id = self._service_device_ids.pop(name, None)
            if hardware_id is not None:
                device = self._devices.pop(hardware_id, None)
                if device is not None:
                    self.logger.info("Tuneshine %s left the network", device.name)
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
    """Apply scrobbler filters and update selected devices once per active track."""

    def __init__(
        self,
        logger: logging.Logger,
        config: ScrobblerConfig,
        devices: dict[str, TuneshineDevice],
        *,
        mass: MusicAssistant,
        target_device_id: str | None = None,
    ) -> None:
        """Initialize."""
        self.logger = logger
        self.config = config
        self.devices = devices
        self.mass = mass
        self.target_device_id = target_device_id
        self._in_flight: set[tuple[str, str]] = set()
        self._clear_timers: dict[str, asyncio.Task[None]] = {}
        self._missing_target_logged = False

    async def on_media_item_played(self, report: MediaItemPlaybackProgressReport) -> None:
        """Update selected devices when an eligible track starts playing."""
        if not self._is_eligible_report(report):
            return

        devices = self._resolve_target_devices()
        if not devices:
            return

        if not report.is_playing:
            # Playback stopped: schedule a clear after the buffer so a quick
            # track change transitions smoothly instead of flashing blank.
            for device in devices:
                if device.last_uri == report.uri:
                    self._schedule_clear(device, report.uri)
            return

        # A new track is starting: cancel any pending clear for these devices
        # so the display transitions smoothly from artwork to artwork.
        clear_cancelled = False
        for device in devices:
            if device.hardware_id in self._clear_timers:
                clear_cancelled = True
                # Resuming the same track: clear the last_uri so the update
                # below actually re-announces it instead of being skipped.
                device.last_uri = None
            self._cancel_clear(device)

        # If no clear was cancelled and every device already shows this URI,
        # there is nothing new to send.
        if not clear_cancelled and all(device.last_uri == report.uri for device in devices):
            return

        metadata = self._track_metadata(report)
        image_data = await self._load_artwork(report, metadata)
        await asyncio.gather(
            *(self._update_device(device, report.uri, metadata, image_data) for device in devices)
        )

    async def unload(self) -> None:
        """Cancel any pending display clears when the provider is unloaded."""
        for task in self._clear_timers.values():
            task.cancel()
        self._clear_timers.clear()

    def _is_eligible_report(self, report: MediaItemPlaybackProgressReport) -> bool:
        """Return whether the playback report matches configured filters."""
        if report.media_type not in SUPPORTED_MEDIA_TYPES:
            return False
        if self.config.mass_userids and report.userid not in self.config.mass_userids:
            return False
        return not (
            self.config.mass_playerids and report.player_id not in self.config.mass_playerids
        )

    def _resolve_target_devices(self) -> list[TuneshineDevice]:
        """Return the devices that should receive updates."""
        if self.target_device_id is None:
            return list(self.devices.values())
        if (device := self.devices.get(self.target_device_id)) is not None:
            self._missing_target_logged = False
            return [device]
        if not self._missing_target_logged:
            self.logger.warning(
                "Selected Tuneshine %s is not discovered; not updating other devices",
                self.target_device_id,
            )
            self._missing_target_logged = True
        return []

    def _schedule_clear(self, device: TuneshineDevice, uri: str) -> None:
        """Schedule a clear after the buffer, cancelling any previous one."""
        self._cancel_clear(device)
        assert device.hardware_id is not None
        task = asyncio.create_task(self._clear_after_buffer(device, uri))
        self._clear_timers[device.hardware_id] = task

    def _cancel_clear(self, device: TuneshineDevice) -> None:
        """Cancel a pending clear for this device."""
        assert device.hardware_id is not None
        task = self._clear_timers.pop(device.hardware_id, None)
        if task is not None:
            task.cancel()

    async def _clear_after_buffer(
        self, device: TuneshineDevice, uri: str, buffer_seconds: float = CLEAR_BUFFER_SECONDS
    ) -> None:
        """Wait for the buffer then clear if still showing the same URI."""
        try:
            await asyncio.sleep(buffer_seconds)
        except asyncio.CancelledError:
            # A new track started before the buffer expired; clear was cancelled.
            return
        if device.last_uri != uri:
            # A new track started before the buffer expired; no clear needed.
            return
        try:
            await device.clear_track()
        except TuneshineApiError as err:
            self.logger.warning("Unable to clear Tuneshine %s: %s", device.name, err)
        else:
            device.last_uri = None
            self.logger.debug("Cleared Tuneshine %s after track %s stopped", device.name, uri)
        finally:
            assert device.hardware_id is not None
            if self._clear_timers.get(device.hardware_id) is asyncio.current_task():
                self._clear_timers.pop(device.hardware_id, None)

    async def _load_artwork(
        self, report: MediaItemPlaybackProgressReport, metadata: dict[str, str]
    ) -> bytes:
        """Fetch and encode track artwork, falling back to a generated placeholder."""
        if report.image_url:
            try:
                thumbnail = await self.mass.metadata.get_thumbnail(
                    report.image_url,
                    provider="builtin",
                    size=64,
                    image_format="PNG",
                )
                if isinstance(thumbnail, bytes):
                    return await asyncio.to_thread(encode_tuneshine_webp, thumbnail)
                self.logger.warning(
                    "Unable to process artwork for %s: Music Assistant returned non-binary artwork",
                    report.uri,
                )
            except (MediaNotFoundError, TuneshineImageError) as err:
                self.logger.warning("Unable to process artwork for %s: %s", report.uri, err)
        metadata.pop("imageUrl", None)
        return await asyncio.to_thread(get_placeholder_webp, report.album, report.artist)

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
        self,
        device: TuneshineDevice,
        uri: str,
        metadata: dict[str, str],
        image_data: bytes | None,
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
            await device.update_track(metadata, image_data)
        except TuneshineApiError as err:
            self.logger.warning("Unable to update Tuneshine %s: %s", device.name, err)
        else:
            device.last_uri = uri
            self.logger.debug("Updated Tuneshine %s with track %s", device.name, uri)
        finally:
            self._in_flight.discard(request_key)


def build_target_device_config_entry(
    devices: Mapping[str, TuneshineDevice], selected_device_id: str
) -> ConfigEntry:
    """Build the single-device selector, retaining a selected device while it is offline."""
    options = [
        ConfigValueOption(value=ALL_TUNESHINES, title="All discovered Tuneshines"),
        *(
            ConfigValueOption(
                value=hardware_id,
                title=f"{device.name} ({hardware_id})",
            )
            for hardware_id, device in sorted(
                devices.items(), key=lambda item: (item[1].name.casefold(), item[0])
            )
        ),
    ]
    if selected_device_id != ALL_TUNESHINES and selected_device_id not in devices:
        options.append(
            ConfigValueOption(
                value=selected_device_id,
                title=f"{selected_device_id} (offline)",
            )
        )
    return ConfigEntry(
        key=CONF_TARGET_DEVICE,
        type=ConfigEntryType.STRING,
        default_value=ALL_TUNESHINES,
        value=selected_device_id,
        options=options,
        label="Target device",
        description="Send now-playing updates to all discovered Tuneshines or a single device.",
        required=False,
    )
