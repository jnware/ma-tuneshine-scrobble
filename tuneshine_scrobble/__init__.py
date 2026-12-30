"""Send Music Assistant now-playing updates to Tuneshine devices."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, override

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType, MediaType, ProviderFeature
from music_assistant_models.errors import MediaNotFoundError
from zeroconf import ServiceStateChange

from music_assistant.helpers.scrobbler import ScrobblerConfig
from music_assistant.helpers.util import format_ip_for_url, get_ip_addresses_from_zeroconf
from music_assistant.models.plugin import PluginProvider

from .animations import (
    ANIMATION_NONE,
    ANIMATION_VALUES,
    ANIMATIONS,
    parameter_key,
    settings_of,
)
from .api import TuneshineApiError, TuneshineDevice
from .images import TuneshineImageError, encode_tuneshine_webp, get_placeholder_webp

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigValueType, ProviderConfig
    from music_assistant_models.playback_progress_report import MediaItemPlaybackProgressReport
    from music_assistant_models.provider import ProviderManifest
    from zeroconf.asyncio import AsyncServiceInfo

    from music_assistant import MusicAssistant
    from music_assistant.models import ProviderInstanceType

SUPPORTED_FEATURES: Final[set[ProviderFeature]] = {ProviderFeature.SCROBBLE}
SUPPORTED_MEDIA_TYPES: Final[frozenset[MediaType]] = frozenset({MediaType.TRACK})
CONF_TARGET_DEVICE: Final[str] = "target_device"
CONF_ARTWORK_ANIMATION: Final[str] = "artwork_animation"
ALL_TUNESHINES: Final[str] = "all"

# Seconds to wait before clearing a stopped display, so a quick track change
# transitions smoothly instead of flashing blank between artwork updates.
CLEAR_BUFFER_SECONDS: Final[float] = 2.0

# The most time an unload may spend clearing displays: the server waits for every provider
# to unload, and a device that no longer answers must not hold the shutdown up.
CLEAR_ON_UNLOAD_TIMEOUT: Final[float] = 5.0


def _as_number(value: ConfigValueType) -> float | None:
    """
    Return a configured value as a number, or None when it is not one.

    A boolean is a config flag rather than a number, despite being an int in Python.

    :param value: The configured value to read.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _clear_task_id(hardware_id: str) -> str:
    """Return the debounce id for a device's pending display clear."""
    return f"tuneshine_clear_{hardware_id}"


def _base_url_from_service(info: AsyncServiceInfo) -> str:
    """Build the local HTTP URL from a resolved Tuneshine mDNS service."""
    host = info.server.rstrip(".") if info.server else ""
    if not host:
        if not (addresses := get_ip_addresses_from_zeroconf(info)):
            raise TuneshineApiError("mDNS service has no hostname or IP address")
        host = addresses[0]
    return f"http://{format_ip_for_url(host)}:{info.port or 80}"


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
        selected_animation = self.get_config_value(
            CONF_ARTWORK_ANIMATION, ANIMATION_NONE, return_type=str
        )
        return (
            *(await ScrobblerConfig.get_shared_config_entries(self.mass, None)),
            build_target_device_config_entry(self._devices, selected_device_id),
            build_animation_config_entry(selected_animation),
            *build_animation_parameter_entries(self._tuned_parameters()),
        )

    def _tuned_parameters(self) -> dict[str, float]:
        """Return the tuned animation parameters configured for every animation."""
        tuned: dict[str, float] = {}
        for animation, known in ANIMATIONS.items():
            for param, setting in known.settings.items():
                key = parameter_key(animation, param)
                if (value := _as_number(self.get_config_value(key, None))) is not None:
                    tuned[key] = setting.clamp(value)
        return tuned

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
            display=TuneshineDisplayOptions(
                device_id=(None if selected_device_id == ALL_TUNESHINES else selected_device_id),
                animation=self.get_config_value(
                    CONF_ARTWORK_ANIMATION, ANIMATION_NONE, return_type=str
                ),
                tuned=tuple(sorted(self._tuned_parameters().items())),
            ),
        )

    @override
    async def unload(self, is_removed: bool = False) -> None:
        """
        Clear every display that still shows a track, then unload the provider.

        A device that keeps its last image would otherwise show it forever: the plugin is gone
        and will not update it again.

        :param is_removed: True when the provider is removed from the configuration.
        """
        if self._handler is not None:
            await self._handler.clear_displays()
            self._handler = None
        await super().unload(is_removed)

    async def on_media_item_played(self, report: MediaItemPlaybackProgressReport) -> None:
        """Forward a playback report to discovered Tuneshine devices."""
        if self._handler is not None:
            await self._handler.on_media_item_played(report)

    async def on_mdns_service_state_change(
        self, name: str, state_change: ServiceStateChange, info: AsyncServiceInfo | None
    ) -> None:
        """Add, refresh, or remove a Tuneshine discovered through mDNS."""
        if state_change == ServiceStateChange.Removed or info is None:
            # a device went away: drop it and any pending clear for it
            hardware_id = self._service_device_ids.pop(name, None)
            if hardware_id is not None:
                if self._handler is not None:
                    self._handler.cancel_clear(hardware_id)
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
        if existing_device := self._devices.get(hardware_id):
            # a re-announcement of a device we know: keep what its display shows
            device.last_uri = existing_device.last_uri

        self._devices[hardware_id] = device
        self._service_device_ids[name] = hardware_id
        if (
            previous_hardware_id
            and previous_hardware_id != hardware_id
            and previous_hardware_id not in self._service_device_ids.values()
        ):
            # the name now belongs to another device: the old one is gone
            if self._handler is not None:
                self._handler.cancel_clear(previous_hardware_id)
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
        display: TuneshineDisplayOptions | None = None,
    ) -> None:
        """Initialize."""
        self.logger = logger
        self.config = config
        self.devices = devices
        self.mass = mass
        self.display = display or TuneshineDisplayOptions()
        self._in_flight: set[tuple[str, str]] = set()
        self._missing_target_logged = False

    async def on_media_item_played(self, report: MediaItemPlaybackProgressReport) -> None:
        """Update selected devices when an eligible track starts playing."""
        if not self._is_eligible_report(report):
            return

        devices = self._resolve_target_devices()
        if not devices:
            return

        if not report.is_playing:
            # Playback stopped: only clear once the buffer expires, so the next track
            # takes over the display instead of it flashing blank between tracks.
            for device in devices:
                if device.last_uri == report.uri:
                    self._schedule_clear(device, report.uri)
            return

        # A track is playing again: drop any pending clear, so the artwork of the next
        # track replaces the current one without the display ever going idle.
        for device in devices:
            self._cancel_clear(device)

        if all(device.last_uri == report.uri for device in devices):
            return

        image_data, has_artwork = await self._load_artwork(report)
        metadata = self._track_metadata(report, include_image_url=has_artwork)
        await asyncio.gather(
            *(self._update_device(device, report.uri, metadata, image_data) for device in devices)
        )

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
        if self.display.device_id is None:
            return list(self.devices.values())
        if (device := self.devices.get(self.display.device_id)) is not None:
            self._missing_target_logged = False
            return [device]
        if not self._missing_target_logged:
            self.logger.warning(
                "Selected Tuneshine %s is not discovered; not updating other devices",
                self.display.device_id,
            )
            self._missing_target_logged = True
        return []

    def cancel_clear(self, hardware_id: str) -> None:
        """Cancel a pending display clear for one device."""
        task_id = _clear_task_id(hardware_id)
        # a timer that already fired lives on as a task under the same id,
        # so both are needed to cover the pending and the running case
        self.mass.cancel_timer(task_id)
        self.mass.cancel_task(task_id)

    async def clear_displays(self) -> None:
        """
        Clear every display that still shows a track, and drop pending clears.

        Called when the provider unloads: nothing will update the devices afterwards, so a
        display left showing its last track stays that way. A device that cannot be reached is
        logged and skipped, and the whole attempt is bounded, so a silent device never delays
        the shutdown of the server.
        """
        for hardware_id in self.devices:
            self.cancel_clear(hardware_id)
        try:
            async with asyncio.timeout(CLEAR_ON_UNLOAD_TIMEOUT):
                await asyncio.gather(
                    *(
                        self._clear_on_unload(device)
                        for device in self.devices.values()
                        if device.last_uri is not None
                    )
                )
        except TimeoutError:
            self.logger.warning(
                "Clearing Tuneshine displays on unload took longer than %s seconds",
                CLEAR_ON_UNLOAD_TIMEOUT,
            )

    async def _clear_on_unload(self, device: TuneshineDevice) -> None:
        """Clear the display of one device while unloading, never raising."""
        try:
            await device.clear_track()
        except TuneshineApiError as err:
            self.logger.warning("Unable to clear Tuneshine %s on unload: %s", device.name, err)
        except Exception as err:  # noqa: BLE001 - a failing device must not fail the unload
            self.logger.warning(
                "Unexpected error clearing Tuneshine %s on unload: %s", device.name, err
            )
        else:
            device.last_uri = None
            self.logger.debug("Cleared Tuneshine %s on unload", device.name)

    def _schedule_clear(self, device: TuneshineDevice, uri: str) -> None:
        """Schedule a clear after the buffer, replacing any pending one."""
        assert device.hardware_id is not None
        self.mass.call_later(
            CLEAR_BUFFER_SECONDS,
            self._clear_device,
            device,
            uri,
            task_id=_clear_task_id(device.hardware_id),
        )

    def _cancel_clear(self, device: TuneshineDevice) -> None:
        """Cancel a pending clear for one device."""
        assert device.hardware_id is not None
        self.cancel_clear(device.hardware_id)

    async def _clear_device(self, device: TuneshineDevice, uri: str) -> None:
        """Clear a device's display, unless another track took it over meanwhile."""
        if device.last_uri != uri:
            return
        try:
            await device.clear_track()
        except TuneshineApiError as err:
            self.logger.warning("Unable to clear Tuneshine %s: %s", device.name, err)
        else:
            device.last_uri = None
            self.logger.debug("Cleared Tuneshine %s after track %s stopped", device.name, uri)

    async def _load_artwork(self, report: MediaItemPlaybackProgressReport) -> tuple[bytes, bool]:
        """
        Fetch and encode the artwork of a track, falling back to a generated placeholder.

        :param report: The playback report of the track.
        :returns: The WebP image data and whether it is the track's artwork (False when the
            placeholder was drawn).
        """
        if report.image_url:
            try:
                thumbnail = await self.mass.metadata.get_thumbnail(
                    report.image_url,
                    provider="builtin",
                    size=64,
                    image_format="PNG",
                )
                if isinstance(thumbnail, bytes):
                    return (
                        await asyncio.to_thread(
                            encode_tuneshine_webp,
                            thumbnail,
                            animation=self.display.animation,
                            tuned=self.display.tuned_parameters,
                        ),
                        True,
                    )
                self.logger.warning(
                    "Unable to process artwork for %s: Music Assistant returned non-binary artwork",
                    report.uri,
                )
            except (MediaNotFoundError, TuneshineImageError) as err:
                self.logger.warning("Unable to process artwork for %s: %s", report.uri, err)
        placeholder = await asyncio.to_thread(
            get_placeholder_webp,
            report.album,
            report.artist,
            animation=self.display.animation,
            tuned=self.display.tuned,
        )
        return placeholder, False

    def _track_metadata(
        self, report: MediaItemPlaybackProgressReport, *, include_image_url: bool
    ) -> dict[str, str]:
        """
        Build the metadata accepted by the Tuneshine image endpoint.

        :param report: The playback report of the track.
        :param include_image_url: Whether the track's own artwork was uploaded. The URL is only
            passed on then; a placeholder is shown instead of asking the device to fetch an image
            Music Assistant could not process.
        """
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
        if include_image_url and report.image_url:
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
        image_data: bytes,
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


@dataclass(frozen=True, slots=True)
class TuneshineDisplayOptions:
    """How now-playing updates reach Tuneshine devices."""

    device_id: str | None = None
    animation: str = ANIMATION_NONE
    # the tuned animation parameters as hashable key/value pairs, so the placeholder cache
    # tells placeholders of different tuning apart
    tuned: tuple[tuple[str, float], ...] = ()

    @property
    def tuned_parameters(self) -> dict[str, float]:
        """Return the tuned animation parameters of the selected animation, by config key."""
        tuned = dict(self.tuned)
        return {
            parameter_key(self.animation, param): tuned[parameter_key(self.animation, param)]
            for param in settings_of(self.animation)
            if parameter_key(self.animation, param) in tuned
        }


def build_target_device_config_entry(
    devices: Mapping[str, TuneshineDevice], selected_device_id: str
) -> ConfigEntry:
    """Build the single-device selector, retaining a selected device while it is offline."""
    options = [
        # the label of this fixed option resolves from strings.json
        ConfigValueOption(ALL_TUNESHINES),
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
        required=False,
    )


def build_animation_config_entry(selected_animation: str) -> ConfigEntry:
    """Build the artwork animation selector."""
    return ConfigEntry(
        key=CONF_ARTWORK_ANIMATION,
        type=ConfigEntryType.STRING,
        default_value=ANIMATION_NONE,
        value=selected_animation,
        # the labels of these fixed options resolve from strings.json
        options=[ConfigValueOption(value) for value in ANIMATION_VALUES],
        required=False,
    )


def build_animation_parameter_entries(tuned: Mapping[str, float]) -> list[ConfigEntry]:
    """
    Build the advanced settings that tune the parameters of every animation.

    Each setting is shown only while its animation is the selected one. Parameters that
    the animation needs to behave, such as how its frames are cut, are not offered.

    :param tuned: The tuned values configured so far, by config key.
    """
    entries: list[ConfigEntry] = []
    for animation, known in ANIMATIONS.items():
        for param, setting in known.settings.items():
            key = parameter_key(animation, param)
            default = known.defaults[param]
            entries.append(
                ConfigEntry(
                    key=key,
                    type=ConfigEntryType.INTEGER if setting.integer else ConfigEntryType.FLOAT,
                    default_value=default,
                    value=tuned.get(key, default),
                    range=setting.range,
                    step=setting.step,
                    advanced=True,
                    depends_on=CONF_ARTWORK_ANIMATION,
                    depends_on_value=animation,
                )
            )
    return entries
