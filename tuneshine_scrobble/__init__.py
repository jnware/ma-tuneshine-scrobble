"""Send Music Assistant now-playing updates to Tuneshine devices."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from ipaddress import IPv6Address
from typing import TYPE_CHECKING, Final, cast, override
from urllib.parse import urlsplit

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType, MediaType, ProviderFeature
from music_assistant_models.errors import (
    InvalidProviderID,
    MediaNotFoundError,
    MusicAssistantError,
)
from music_assistant_models.media_items import Album
from music_assistant_models.playback_progress_report import MediaItemPlaybackProgressReport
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
from .errors import ArtworkCancelledError
from .images import TuneshineImageError, encode_tuneshine_webp, get_placeholder_webp
from .text import (
    METADATA_ALBUM,
    METADATA_ALBUM_ARTIST,
    METADATA_ARTIST,
    METADATA_DURATION,
    METADATA_TITLE,
    METADATA_TRACK_NUMBER,
    METADATA_VERSION,
    METADATA_YEAR,
    TextOverlay,
    TrackText,
)
from .text_settings import (
    SettingValue,
    build_text_config_entries,
    text_overlay,
    text_setting_defaults,
)

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigValueType, ProviderConfig
    from music_assistant_models.media_items import MediaItemImage
    from music_assistant_models.provider import ProviderManifest
    from music_assistant_models.queue_item import QueueItem
    from zeroconf.asyncio import AsyncServiceInfo

    from music_assistant import MusicAssistant
    from music_assistant.models import ProviderInstanceType

SUPPORTED_FEATURES: Final[set[ProviderFeature]] = {ProviderFeature.SCROBBLE}
SUPPORTED_MEDIA_TYPES: Final[frozenset[MediaType]] = frozenset({MediaType.TRACK})
CONF_TARGET_DEVICE: Final[str] = "target_device"
CONF_ARTWORK_ANIMATION: Final[str] = "artwork_animation"
CONF_MANUAL_ADDRESSES: Final[str] = "manual_addresses"
ALL_TUNESHINES: Final[str] = "all"
MDNS_SERVICE_TYPE: Final[str] = "_tuneshine._tcp.local."

# How long one look at a known mDNS service may take while looking for missing devices.
MDNS_FIND_TIMEOUT: Final[float] = 2.0

# Tuneshine devices listen on the standard HTTP port, so an address given without a port
# uses this one.
DEFAULT_DEVICE_PORT: Final[int] = 80

# Seconds to wait before clearing a stopped display, so a quick track change
# transitions smoothly instead of flashing blank between artwork updates. The server reports
# playback progress every 30 seconds, so a few seconds of slack costs nothing.
CLEAR_BUFFER_SECONDS: Final[float] = 5.0

# How many recently generated track images are kept in memory, so a track played again or
# prefetched before its playback starts needs no new download, rendering or upload encode.
ARTWORK_CACHE_SIZE: Final[int] = 10

# The share of a track that has played, or the time left to play, when the artwork of the next
# queued track is prepared in the background so starting it only has to upload the image. The
# server reports playback progress every 30 seconds, so a threshold of 90 % alone misses the
# last report of many tracks; the lead time makes sure the last reports of a track trigger it.
PREFETCH_THRESHOLD: Final[float] = 0.9
PREFETCH_LEAD_SECONDS: Final[float] = 60.0

# The most time an unload may spend clearing displays: the server waits for every provider
# to unload, and a device that no longer answers must not hold the shutdown up.
CLEAR_ON_UNLOAD_TIMEOUT: Final[float] = 5.0

# How long a device that is configured or on the network but not added yet waits before it is
# tried again: a device that was switched off or is on another subnet may answer later, and a
# configured address never announces itself through mDNS.
REFRESH_SECONDS: Final[float] = 20.0


def _as_number(value: ConfigValueType) -> float | None:
    """
    Return a configured value as a number, or None when it is not one.

    A boolean is a config flag rather than a number, despite being an int in Python.

    :param value: The configured value to read.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _format_duration(seconds: float) -> str:
    """
    Return a track duration as the minutes and seconds a line of text shows.

    A duration that is unknown or out of range names no length, so it is left out of the
    text rather than written down wrong.

    :param seconds: The length of the track, in seconds.
    """
    if not isinstance(seconds, int | float) or isinstance(seconds, bool):
        return ""
    if seconds <= 0 or seconds > 24 * 60 * 60:
        return ""
    minutes, rest = divmod(round(seconds), 60)
    return f"{minutes}:{rest:02d}"


def _clear_task_id(hardware_id: str) -> str:
    """Return the debounce id for a device's pending display clear."""
    return f"tuneshine_clear_{hardware_id}"


def _service_key(name: str) -> str:
    """
    Return the key of an mDNS service instance name.

    zeroconf hands out the lowercased cache name, while a name a user or a log line carries
    can hold capitals: both have to end up at the same device.

    :param name: The mDNS service instance name.
    """
    return name.lower().rstrip(".")


def _service_instance_name(key: str) -> str:
    """
    Return the instance name of an mDNS service key, without the service type.

    :param key: The lowercased cache name of the service, as returned by the discovery
        controller.
    """
    return _service_key(key).removesuffix(f".{MDNS_SERVICE_TYPE.rstrip('.')}")


def _base_url_from_service(info: AsyncServiceInfo) -> str:
    """
    Build the local HTTP URL from a resolved Tuneshine mDNS service.

    An IPv4 address answers sooner than the hostname, whose resolution goes over mDNS and can
    be done twice over when the resolver is in a hurry.

    :param info: The resolved mDNS service of a device.
    """
    addresses = get_ip_addresses_from_zeroconf(info)
    if addresses:
        return _device_base_url(addresses[0], info.port or DEFAULT_DEVICE_PORT)
    if not (host := info.server.rstrip(".") if info.server else ""):
        raise TuneshineApiError("mDNS service has no hostname or IP address")
    return _device_base_url(host, info.port or DEFAULT_DEVICE_PORT)


def _device_base_url(host: str, port: int) -> str:
    """
    Build the device URL of a host or address and a port.

    :param host: The hostname or IP address of the device.
    :param port: The port the device serves its API on.
    """
    if ":" in host and not host.startswith("["):
        # an IPv6 address needs its brackets in a URL, and zone ids never reach one
        try:
            host = IPv6Address(host.split("%", 1)[0]).compressed
        except ValueError:
            host = host.split("%", 1)[0]
    return f"http://{format_ip_for_url(host)}:{port}"


def _parse_manual_address(value: str) -> str:
    """
    Return the base URL of a configured address or explain why it cannot be used.

    Accepts what a user copies from the Tuneshine app or a browser: an IP address, an mDNS
    hostname such as ``tuneshine-abcd.local`` or a full ``http://`` URL, with an optional port.

    :param value: One configured address.
    :raises TuneshineApiError: The address cannot name a device.
    """
    address = value.strip()
    if not address:
        raise TuneshineApiError("empty address")
    if "://" in address:
        parts = urlsplit(address)
        if parts.scheme != "http" or parts.path not in ("", "/"):
            raise TuneshineApiError(
                f"invalid address {value!r}: use an IP address, a hostname or an http:// URL"
            )
        address = parts.netloc
    host, port = _split_host_and_port(address, value)
    return _device_base_url(host, port)


def _split_host_and_port(address: str, original: str) -> tuple[str, int]:
    """
    Split a host or IP address with an optional port into its parts.

    :param address: The address, without its scheme or path.
    :param original: The address as the user wrote it, for the error message.
    :raises TuneshineApiError: The address names no host, or has an unusable port.
    """
    if not address.startswith("["):
        try:
            # an IPv6 address carries colons of its own, which are no host:port separator
            IPv6Address(address.split("%", 1)[0])
        except ValueError:
            pass
        else:
            return address, DEFAULT_DEVICE_PORT
    parts = urlsplit(f"http://{address}")
    try:
        port = parts.port or DEFAULT_DEVICE_PORT
    except ValueError as err:
        raise TuneshineApiError(f"invalid port in {original!r}") from err
    if not parts.hostname:
        raise TuneshineApiError(
            f"invalid address {original!r}: use an IP address, a hostname or an http:// URL"
        )
    return parts.hostname, port


def _validate_manual_addresses(value: ConfigValueType) -> bool:
    """
    Return whether every configured address can name a device.

    :param value: The configured list of addresses.
    """
    if not isinstance(value, list):
        return False
    for address in value:
        if not isinstance(address, str):
            return False
        try:
            _parse_manual_address(address)
        except TuneshineApiError:
            return False
    return True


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
        self._connected_addresses: set[str] = set()
        self._failed_addresses: set[str] = set()
        self._handler: TuneshineScrobbleHandler | None = None

    @property
    def _refresh_task_id(self) -> str:
        """Return the task id of the periodic device refresh."""
        return f"tuneshine_refresh_{self.instance_id}"

    @property
    def _manual_addresses(self) -> list[str]:
        """Return the base URLs of the addresses configured by hand, in configured order."""
        configured = cast(
            "list[str] | None",
            self.get_config_value(CONF_MANUAL_ADDRESSES, [], return_type=list),
        )
        addresses: list[str] = []
        for value in configured or []:
            try:
                base_url = _parse_manual_address(value)
            except TuneshineApiError as err:
                self.logger.warning("Ignoring configured Tuneshine address: %s", err)
                continue
            if base_url not in addresses:
                addresses.append(base_url)
        return addresses

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return the target device choice and shared scrobbler filters."""
        selected_device_id = self.get_config_value(
            CONF_TARGET_DEVICE, ALL_TUNESHINES, return_type=str
        )
        selected_animation = self.get_config_value(
            CONF_ARTWORK_ANIMATION, ANIMATION_NONE, return_type=str
        )
        selected_addresses = cast(
            "list[str] | None",
            self.get_config_value(CONF_MANUAL_ADDRESSES, [], return_type=list),
        )
        return (
            *(await ScrobblerConfig.get_shared_config_entries(self.mass, None)),
            build_target_device_config_entry(self._devices, selected_device_id),
            build_animation_config_entry(selected_animation),
            *build_animation_parameter_entries(self._tuned_parameters()),
            *build_text_config_entries(self._text_settings()),
            build_manual_addresses_config_entry(selected_addresses or []),
        )

    def _text_settings(self) -> dict[str, SettingValue]:
        """Return the configured text settings, by config key."""
        settings = text_setting_defaults()
        for key in settings:
            value = self.get_config_value(key)
            if isinstance(value, bool | float | int | str):
                settings[key] = value
        return settings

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
                text=text_overlay(self._text_settings()),
            ),
        )
        # The server replays the mDNS services it already knows when a provider loads, but a
        # device that did not answer that one replay is not offered again until its mDNS record
        # expires, which can take the better part of an hour. Check back on our own, so a
        # device is there again within seconds of a reload even when that first attempt fails.
        self.mass.call_later(0, self._refresh_devices, task_id=self._refresh_task_id)

    @override
    async def unload(self, is_removed: bool = False) -> None:
        """
        Clear every display that still shows a track, then unload the provider.

        A device that keeps its last image would otherwise show it forever: the plugin is gone
        and will not update it again.

        :param is_removed: True when the provider is removed from the configuration.
        """
        self.mass.cancel_timer(self._refresh_task_id)
        self.mass.cancel_task(self._refresh_task_id)
        if self._handler is not None:
            await self._handler.clear_displays()
            self._handler = None
        await super().unload(is_removed)

    async def on_media_item_played(self, report: MediaItemPlaybackProgressReport) -> None:
        """Forward a playback report to discovered Tuneshine devices."""
        if self._handler is not None:
            await self._handler.on_media_item_played(report)

    async def confirm_mdns_service_removed(self, name: str) -> bool:
        """
        Return whether a Tuneshine that mDNS reported gone is really gone.

        A device whose records ran out without a refresh still answers when asked directly,
        which happens when multicast is lost or the device restarted its network. Dropping it
        then stops the display from updating long after the device is back.

        :param name: The service instance name.
        """
        device = self._device_for_service(name)
        if device is None or not (address := urlsplit(device.base_url).hostname):
            return True
        if not await self.mass.discovery.async_confirm_mdns_service(
            MDNS_SERVICE_TYPE, name, address
        ):
            return True
        self.logger.debug("Tuneshine %s still answers on mDNS, keeping it", device.name)
        return False

    async def on_mdns_service_state_change(
        self, name: str, state_change: ServiceStateChange, info: AsyncServiceInfo | None
    ) -> None:
        """Add, refresh, or remove a Tuneshine discovered through mDNS."""
        if self._manual_addresses:
            # configured addresses replace mDNS: a device configured by hand is not added,
            # moved or dropped by what the network announces
            return
        key = _service_key(name)
        if state_change == ServiceStateChange.Removed or info is None:
            # a device went away: drop it and any pending clear for it
            if (hardware_id := self._service_device_ids.pop(key, None)) is not None:
                self._drop_device(hardware_id)
            return

        try:
            base_url = _base_url_from_service(info)
        except TuneshineApiError as err:
            self.logger.warning("Unable to use Tuneshine at %s: %s", name, err)
            return
        if (known := self._device_for_service(name)) is not None and known.base_url == base_url:
            # a re-announcement of the device we already talk to: asking it to identify itself
            # again would only take the one connection it can serve away from an update
            return
        await self._add_device(base_url, name, key)

    async def _refresh_devices(self) -> None:
        """Connect the devices that are configured or known on the network but not added yet."""
        try:
            if self._manual_addresses:
                await self._refresh_configured_devices()
            else:
                await self._refresh_discovered_devices()
        finally:
            if not self.unloading:
                self.mass.call_later(
                    REFRESH_SECONDS, self._refresh_devices, task_id=self._refresh_task_id
                )

    async def _refresh_configured_devices(self) -> None:
        """Connect the addresses configured by hand that have no device yet."""
        pending = [
            base_url
            for base_url in self._manual_addresses
            if base_url not in self._connected_addresses
        ]
        await asyncio.gather(*(self._add_device(base_url, base_url, None) for base_url in pending))

    async def _refresh_discovered_devices(self) -> None:
        """Connect the Tuneshine mDNS knows about that the provider has no device for."""
        names = self.mass.discovery.get_mdns_service_names(MDNS_SERVICE_TYPE)
        for name in sorted(names):
            if (key := _service_key(name)) in self._service_device_ids:
                continue
            info = await self.mass.discovery.async_find_mdns_service(
                MDNS_SERVICE_TYPE, _service_instance_name(key), timeout=MDNS_FIND_TIMEOUT
            )
            if info is None:
                continue
            try:
                base_url = _base_url_from_service(info)
            except TuneshineApiError as err:
                self.logger.debug("Unable to use Tuneshine %s: %s", key, err)
                continue
            await self._add_device(base_url, key, key)

    async def _add_device(self, base_url: str, name: str, service_key: str | None) -> None:
        """
        Validate the device at an address and add it to the known devices.

        :param base_url: The device URL to connect to.
        :param name: The name of the device or its mDNS service, for logs and bookkeeping.
        :param service_key: The mDNS service name the device came from, if any.
        """
        device = TuneshineDevice(self.mass.http_session, base_url)
        try:
            await device.connect()
        except TuneshineApiError as err:
            # a device that is switched off or still booting is asked again on the next
            # refresh, so the warning is only worth repeating when the reason changes
            level = logging.DEBUG if base_url in self._failed_addresses else logging.WARNING
            self._failed_addresses.add(base_url)
            self.logger.log(level, "Unable to connect Tuneshine at %s: %s", name, err)
            return
        self._failed_addresses.discard(base_url)
        self._connected_addresses.add(base_url)

        hardware_id = device.hardware_id
        assert hardware_id is not None
        if existing_device := self._devices.get(hardware_id):
            # a device we already know: keep what its display shows
            device.last_uri = existing_device.last_uri
        self._devices[hardware_id] = device
        if service_key is not None:
            previous_hardware_id = self._service_device_ids.get(service_key)
            self._service_device_ids[service_key] = hardware_id
            if (
                previous_hardware_id is not None
                and previous_hardware_id != hardware_id
                and previous_hardware_id not in self._service_device_ids.values()
            ):
                # the name now belongs to another device: the old one is gone
                self._drop_device(previous_hardware_id)
        self.logger.info("Discovered Tuneshine %s at %s", device.name, device.base_url)

    def _drop_device(self, hardware_id: str) -> None:
        """Forget a device and any pending clear for it."""
        if self._handler is not None:
            self._handler.cancel_clear(hardware_id)
        if (device := self._devices.pop(hardware_id, None)) is not None:
            self._connected_addresses.discard(device.base_url)
            self.logger.info("Forgot Tuneshine %s at %s", device.name, device.base_url)

    def _device_for_service(self, name: str) -> TuneshineDevice | None:
        """Return the device a Tuneshine mDNS service name belongs to, if it is known."""
        hardware_id = self._service_device_ids.get(_service_key(name))
        return self._devices.get(hardware_id) if hardware_id is not None else None


def _first_name(items: object) -> str | None:
    """Return the name of the first item of an artist list, if there is one."""
    if not isinstance(items, list) or not items:
        return None
    name = getattr(items[0], "name", None)
    return name if isinstance(name, str) else None


def _album_artist(album: object) -> str | None:
    """Return the album artist of an album item, as a playback report carries it."""
    if not isinstance(album, Album):
        return None
    return album.artist_str or None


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
        self._in_flight: dict[tuple[str, str], _InFlightTrack] = {}
        self._artwork_cache: OrderedDict[tuple[object, ...], tuple[bytes, bool]] = OrderedDict()
        self._prefetch_tasks: dict[tuple[object, ...], asyncio.Task[None]] = {}
        self._prefetch_tracks: dict[tuple[object, ...], _InFlightTrack] = {}
        self._last_playing_uri: str | None = None
        self._missing_target_logged = False

    async def on_media_item_played(self, report: MediaItemPlaybackProgressReport) -> None:
        """Update selected devices when an eligible track starts playing."""
        started = time.monotonic()
        if not self._is_eligible_report(report):
            return

        track_changed = self._last_playing_uri != report.uri
        self._last_playing_uri = report.uri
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

        await self._handle_playing(report, devices, started=started, track_changed=track_changed)

    async def _handle_playing(
        self,
        report: MediaItemPlaybackProgressReport,
        devices: list[TuneshineDevice],
        *,
        started: float,
        track_changed: bool,
    ) -> None:
        """
        Update the devices with a track that is playing.

        :param report: The playback report of the track.
        :param devices: The devices the track could be sent to.
        :param started: The monotonic time the playback report was received at.
        :param track_changed: Whether this report names another track than the previous one.
        """
        # A newer track supersedes any artwork still being generated for an older one: the
        # stale task stops at its next checkpoint instead of uploading artwork that is
        # already out of date.
        self._cancel_stale_updates(report.uri, track_changed=track_changed)

        # A track is playing again: drop any pending clear, so the artwork of the next
        # track replaces the current one without the display ever going idle.
        for device in devices:
            self._cancel_clear(device)

        # Only a device that has not been sent the track needs the artwork. Each is claimed
        # before anything is generated, so a second report of the same track, which the
        # server sends every so often, neither generates nor uploads it again.
        waiting, claimed = self._claim_track_updates(devices, report.uri)
        if waiting:
            track = _InFlightTrack(uri=report.uri)
            for key in claimed:
                self._in_flight[key] = track
            try:
                await self._send_track(
                    report, waiting, started=started, is_cancelled=lambda: track.cancelled
                )
            finally:
                for key in claimed:
                    if self._in_flight.get(key) is track:
                        del self._in_flight[key]

        # Near the end of a track, prepare the next queued track's artwork in the
        # background, so the next report only has to upload the ready image.
        self._maybe_prefetch_next(report)

    def _cancel_stale_updates(self, uri: str, *, track_changed: bool) -> None:
        """
        Abandon artwork generation of tracks other than the one now playing.

        :param uri: The track that is now playing.
        :param track_changed: Whether this report names another track than the previous one.
            A periodic report of the same track keeps the prefetch of the next track alive.
        """
        for key, track in list(self._in_flight.items()):
            if track.uri == uri:
                continue
            track.cancelled = True
            del self._in_flight[key]
        if not track_changed:
            return
        for prefetch_key, track in list(self._prefetch_tracks.items()):
            if track.uri == uri:
                continue
            track.cancelled = True
            task = self._prefetch_tasks.pop(prefetch_key, None)
            if task is not None and not task.done():
                task.cancel()
            del self._prefetch_tracks[prefetch_key]

    def _claim_track_updates(
        self, devices: list[TuneshineDevice], uri: str
    ) -> tuple[list[TuneshineDevice], set[tuple[str, str]]]:
        """
        Return the devices that need the track, and the (device, track) pairs claimed for it.

        A device that was already sent the track, or whose update is still on its way, is left
        out; the pairs of the rest are claimed so a second report of the same track neither
        generates the artwork again nor sends it twice.

        :param devices: The devices the track could be sent to.
        :param uri: The track that is playing.
        """
        waiting: list[TuneshineDevice] = []
        claimed: set[tuple[str, str]] = set()
        for device in devices:
            if (hardware_id := device.hardware_id) is None:
                self.logger.error("Skipping uninitialized Tuneshine %s", device.name)
                continue
            key = (hardware_id, uri)
            if device.last_uri != uri and key not in self._in_flight:
                waiting.append(device)
                claimed.add(key)
        return waiting, claimed

    async def _send_track(
        self,
        report: MediaItemPlaybackProgressReport,
        devices: list[TuneshineDevice],
        *,
        started: float,
        is_cancelled: Callable[[], bool],
    ) -> None:
        """
        Generate the artwork of a track once and hand it to the devices that need it.

        :param report: The playback report of the track.
        :param devices: The devices that will be sent the track.
        :param started: The monotonic time the playback report was received at.
        :param is_cancelled: A check for whether a newer track has superseded this one.
        """
        pending = await self._devices_not_showing(devices, report.uri)
        if not pending or is_cancelled():
            return

        artwork_started = time.monotonic()
        try:
            image_data, has_artwork = await self._load_artwork(report, is_cancelled=is_cancelled)
        except ArtworkCancelledError:
            self.logger.debug("Abandoned stale artwork for track %s", report.uri)
            return
        if is_cancelled():
            return
        metrics = _UpdateMetrics(
            image_bytes=len(image_data),
            generated_ms=(time.monotonic() - artwork_started) * 1000,
            received=started,
        )
        metadata = self._track_metadata(report, include_image_url=has_artwork)

        async def _update_if_current(device: TuneshineDevice) -> None:
            if is_cancelled():
                return
            await self._update_device(device, report.uri, metadata, image_data, metrics)

        await asyncio.gather(*(_update_if_current(device) for device in pending))
        if not is_cancelled():
            self._log_round_trip(len(pending), metrics)

    async def _devices_not_showing(
        self, devices: list[TuneshineDevice], uri: str
    ) -> list[TuneshineDevice]:
        """
        Return the devices whose current state does not already show the track.

        A device whose state is already known from a connection or an earlier update is
        trusted without asking it again: only a device whose display is still unknown is
        checked against its ``/state``. A device that reports the track itself needs neither
        the artwork nor the upload: sending it again would only take the one connection it
        serves away from its own work and start the animation over. A device that cannot be
        asked counts as not showing the track, so a status that cannot be read never leaves
        a display behind.

        :param devices: The devices the track could be sent to.
        :param uri: The track that is playing.
        """
        unknown = [device for device in devices if device.last_uri is None]
        shown = await asyncio.gather(*(device.playing_uri() for device in unknown))
        current_for = {id(device): current for device, current in zip(unknown, shown, strict=True)}
        pending: list[TuneshineDevice] = []
        for device in devices:
            if device.last_uri is not None:
                pending.append(device)
                continue
            if current_for[id(device)] == uri:
                device.last_uri = uri
                self.logger.debug(
                    "Tuneshine %s already plays track %s: not sending it again",
                    device.name,
                    uri,
                )
                continue
            pending.append(device)
        return pending

    def _log_round_trip(self, devices: int, metrics: _UpdateMetrics) -> None:
        """
        Log the end-to-end cost of one track, when debug logging is on.

        :param devices: How many devices were sent the track.
        :param metrics: What the track cost to generate and deliver.
        """
        if not self.logger.isEnabledFor(logging.DEBUG):
            return
        self.logger.debug(
            "Tuneshine metrics: %.1f kB image generated in %.0f ms, uploaded to %d device(s) "
            "%.0f ms after the report",
            metrics.image_bytes / 1024,
            metrics.generated_ms,
            devices,
            metrics.since_report_ms,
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
        prefetch_tasks = self.clear_caches()
        if prefetch_tasks:
            await asyncio.gather(*prefetch_tasks, return_exceptions=True)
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

    def clear_caches(self) -> list[asyncio.Task[None]]:
        """Drop cached artwork and stop any background prefetch, returning cancelled tasks."""
        self._artwork_cache.clear()
        for track in self._in_flight.values():
            track.cancelled = True
        for track in self._prefetch_tracks.values():
            track.cancelled = True
        prefetch_tasks = list(self._prefetch_tasks.values())
        for task in prefetch_tasks:
            task.cancel()
        self._in_flight.clear()
        self._prefetch_tasks.clear()
        self._prefetch_tracks.clear()
        self._last_playing_uri = None
        return prefetch_tasks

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

    def _artwork_cache_key(self, report: MediaItemPlaybackProgressReport) -> tuple[object, ...]:
        """
        Return the cache key of one track's artwork under the current display settings.

        :param report: The playback report of the track.
        """
        overlay = self.display.text
        metadata = overlay.metadata
        return (
            report.uri,
            report.image_url,
            report.album,
            report.artist,
            report.name if METADATA_TITLE in metadata else None,
            report.version if METADATA_VERSION in metadata else None,
            report.album_artist if METADATA_ALBUM_ARTIST in metadata else None,
            report.duration if METADATA_DURATION in metadata else None,
            self.display.animation,
            self.display.tuned,
            overlay,
        )

    def _cached_artwork(self, key: tuple[object, ...]) -> tuple[bytes, bool] | None:
        """
        Return cached artwork for a key, marking it as recently used.

        :param key: The cache key of the artwork.
        """
        cached = self._artwork_cache.get(key)
        if cached is not None:
            self._artwork_cache.move_to_end(key)
        return cached

    def _remember_artwork(self, key: tuple[object, ...], value: tuple[bytes, bool]) -> None:
        """
        Keep a track's artwork in the small LRU cache, dropping the oldest beyond its size.

        :param key: The cache key of the artwork.
        :param value: The WebP image data and whether it is the track's own artwork.
        """
        self._artwork_cache[key] = value
        self._artwork_cache.move_to_end(key)
        while len(self._artwork_cache) > ARTWORK_CACHE_SIZE:
            self._artwork_cache.popitem(last=False)

    async def _load_artwork(
        self,
        report: MediaItemPlaybackProgressReport,
        *,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> tuple[bytes, bool]:
        """
        Fetch and encode the artwork of a track, falling back to a generated placeholder.

        Recently generated artwork is reused, and a background prefetch for the track is
        awaited rather than generated a second time.

        :param report: The playback report of the track.
        :param is_cancelled: A check for whether the artwork is no longer wanted.
        :returns: The WebP image data and whether it is the track's artwork (False when the
            placeholder was drawn).
        :raises ArtworkCancelledError: The check reported the artwork is no longer wanted.
        """
        key = self._artwork_cache_key(report)
        if (cached := self._cached_artwork(key)) is not None:
            return cached
        task = self._prefetch_tasks.get(key)
        if task is not None and task is not asyncio.current_task():
            while not task.done():
                if is_cancelled is not None and is_cancelled():
                    raise ArtworkCancelledError
                await asyncio.wait({task}, timeout=0.05)
            if (cached := self._cached_artwork(key)) is not None:
                return cached
        if is_cancelled is not None and is_cancelled():
            raise ArtworkCancelledError
        result = await self._generate_artwork(report, is_cancelled=is_cancelled)
        if is_cancelled is not None and is_cancelled():
            raise ArtworkCancelledError
        self._remember_artwork(key, result)
        return result

    async def _generate_artwork(
        self,
        report: MediaItemPlaybackProgressReport,
        *,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> tuple[bytes, bool]:
        """
        Download and encode the artwork of a track, or draw its placeholder.

        :param report: The playback report of the track.
        :param is_cancelled: A check for whether the artwork is no longer wanted.
        """
        text: TrackText | None = None
        if self.display.text.metadata:
            text = await self._track_text(report)
        if is_cancelled is not None and is_cancelled():
            raise ArtworkCancelledError
        if report.image_url:
            artwork = await self._remote_artwork(report, text, is_cancelled)
            if artwork is not None:
                return artwork
        if is_cancelled is not None and is_cancelled():
            raise ArtworkCancelledError
        placeholder = await asyncio.to_thread(
            get_placeholder_webp,
            report.album,
            report.artist,
            animation=self.display.animation,
            tuned=self.display.tuned,
            text=text,
            is_cancelled=is_cancelled,
        )
        if is_cancelled is not None and is_cancelled():
            raise ArtworkCancelledError
        return placeholder, False

    async def _remote_artwork(
        self,
        report: MediaItemPlaybackProgressReport,
        text: TrackText | None,
        is_cancelled: Callable[[], bool] | None,
    ) -> tuple[bytes, bool] | None:
        """
        Fetch and encode the artwork URL of a track, if it can be read.

        :param report: The playback report of the track.
        :param text: The text drawn over the artwork, if any.
        :param is_cancelled: A check for whether the artwork is no longer wanted.
        :returns: The encoded artwork, or None when its URL could not be used.
        """
        thumbnail: object = None
        try:
            thumbnail = await self.mass.metadata.get_thumbnail(
                report.image_url or "",
                provider="builtin",
                size=64,
                image_format="PNG",
            )
        except (MediaNotFoundError, TuneshineImageError) as err:
            self.logger.warning("Unable to process artwork for %s: %s", report.uri, err)
        if is_cancelled is not None and is_cancelled():
            raise ArtworkCancelledError
        if not isinstance(thumbnail, bytes):
            if thumbnail is not None:
                self.logger.warning(
                    "Unable to process artwork for %s: Music Assistant returned non-binary artwork",
                    report.uri,
                )
            return None
        try:
            encoded = await asyncio.to_thread(
                encode_tuneshine_webp,
                thumbnail,
                animation=self.display.animation,
                tuned=self.display.tuned_parameters,
                text=text,
                is_cancelled=is_cancelled,
            )
        except TuneshineImageError as err:
            self.logger.warning("Unable to process artwork for %s: %s", report.uri, err)
            return None
        return encoded, True

    def _maybe_prefetch_next(self, report: MediaItemPlaybackProgressReport) -> None:
        """
        Start preparing the next queued track's artwork near the end of the current track.

        :param report: The playback report of the track that is playing.
        """
        if not report.is_playing or report.duration <= 0:
            return
        if not report.fully_played and (
            report.seconds_played == 0
            or (
                report.seconds_played < report.duration * PREFETCH_THRESHOLD
                and report.duration - report.seconds_played > PREFETCH_LEAD_SECONDS
            )
        ):
            return
        next_report = self._next_track_report(report)
        if next_report is None:
            return
        key = self._artwork_cache_key(next_report)
        if key in self._artwork_cache or key in self._prefetch_tracks:
            return
        track = _InFlightTrack(uri=next_report.uri)

        async def _prefetch() -> None:
            try:
                await self._load_artwork(next_report, is_cancelled=lambda: track.cancelled)
            except ArtworkCancelledError:
                pass
            except Exception as err:  # noqa: BLE001 - a prefetch must never fail a report
                self.logger.debug("Unable to prefetch artwork for %s: %s", next_report.uri, err)
            finally:
                if self._prefetch_tracks.get(key) is track:
                    self._prefetch_tasks.pop(key, None)
                    self._prefetch_tracks.pop(key, None)

        self._prefetch_tracks[key] = track
        task = asyncio.create_task(_prefetch())
        task.add_done_callback(self._log_prefetch_failure)
        self._prefetch_tasks[key] = task

    def _log_prefetch_failure(self, task: asyncio.Task[None]) -> None:
        """
        Retrieve a prefetch task's unexpected failure so asyncio does not report it as lost.

        :param task: The finished prefetch task.
        """
        if task.cancelled() or (err := task.exception()) is None:
            return
        self.logger.debug("Prefetch artwork task failed: %s", err)

    def _next_track_report(
        self, report: MediaItemPlaybackProgressReport
    ) -> MediaItemPlaybackProgressReport | None:
        """
        Build a playback report for the next track in the playing queue, if there is one.

        :param report: The playback report of the current track.
        """
        next_item = self._next_queue_item(report)
        if next_item is None or not getattr(next_item, "available", True):
            return None
        media_item = getattr(next_item, "media_item", None)
        if media_item is None:
            return None
        media_type = getattr(media_item, "media_type", None) or getattr(
            next_item, "media_type", MediaType.UNKNOWN
        )
        if media_type not in SUPPORTED_MEDIA_TYPES:
            return None
        uri = getattr(media_item, "uri", None) or getattr(next_item, "uri", None)
        if not uri or uri == report.uri:
            return None
        image = getattr(media_item, "image", None)
        artists = getattr(media_item, "artists", None) or []
        album_item = getattr(media_item, "album", None)
        streamdetails = getattr(next_item, "streamdetails", None)
        stream_duration = getattr(streamdetails, "duration", None)
        duration = stream_duration or getattr(next_item, "duration", None) or 3 * 3600
        return MediaItemPlaybackProgressReport(
            uri=uri,
            media_type=media_type,
            name=getattr(media_item, "name", None) or getattr(next_item, "name", None) or uri,
            version=getattr(media_item, "version", None),
            artist=getattr(media_item, "artist_str", None) or _first_name(artists),
            album=getattr(album_item, "name", None) if album_item is not None else None,
            album_artist=_album_artist(album_item),
            image_url=self._prefetch_image_url(image, uri),
            duration=float(duration),
            seconds_played=0,
            fully_played=False,
            is_playing=False,
            userid=report.userid,
            player_id=report.player_id,
        )

    def _next_queue_item(self, report: MediaItemPlaybackProgressReport) -> QueueItem | None:
        """
        Return the next queue item after the playing track, if the queue names one.

        :param report: The playback report of the current track.
        """
        queues = getattr(self.mass, "player_queues", None)
        if report.player_id is None or queues is None:
            return None
        try:
            queue = queues.get_active_queue(report.player_id)
            if queue is None:
                return None
            current = getattr(queue, "current_item", None)
            if current is None:
                current = queues.get_item(queue.queue_id, getattr(queue, "current_index", None))
            if current is None or getattr(current, "uri", None) != report.uri:
                return None
            next_item: QueueItem | None = queues.get_next_item(
                queue.queue_id, current.queue_item_id
            )
        except Exception as err:  # noqa: BLE001 - a missing queue must not fail a report
            self.logger.debug("Unable to find the next track to prefetch: %s", err)
            return None
        return next_item

    def _prefetch_image_url(self, image: MediaItemImage | None, uri: str) -> str | None:
        """
        Return the image URL of a prefetched track, or None when it has no image.

        :param image: The track's image, as the music controller holds it.
        :param uri: The uri of the track, for the debug log.
        """
        if image is None:
            return None
        try:
            url: str = self.mass.metadata.get_image_url(image, prefer_proxy=False)
        except Exception as err:  # noqa: BLE001 - prefetch falls back to placeholder
            self.logger.debug("Unable to get prefetch artwork URL for %s: %s", uri, err)
            return None
        return url

    async def _track_text(self, report: MediaItemPlaybackProgressReport) -> TrackText:
        """
        Return the text the artwork of a track carries.

        The metadata the playback report carries is used as it is. The little it does not
        carry, the year and number of the track, is looked up on the track itself, which the
        lines only ask for when they show it. A track that cannot be looked up, or a value it
        does not have, leaves the line that asked for it out.

        :param report: The playback report of the track.
        """
        overlay = self.display.text
        metadata = overlay.metadata
        if not metadata:
            return TrackText(overlay=overlay)
        values: dict[str, str] = {}
        if METADATA_TITLE in metadata:
            values[METADATA_TITLE] = report.name
        if METADATA_ARTIST in metadata:
            values[METADATA_ARTIST] = report.artist or ""
        if METADATA_ALBUM in metadata:
            values[METADATA_ALBUM] = report.album or ""
        if METADATA_ALBUM_ARTIST in metadata:
            values[METADATA_ALBUM_ARTIST] = report.album_artist or ""
        if METADATA_VERSION in metadata:
            values[METADATA_VERSION] = report.version or ""
        if METADATA_DURATION in metadata:
            values[METADATA_DURATION] = _format_duration(report.duration)
        if wanted := overlay.looked_up_metadata:
            values.update(await self._looked_up_metadata(report, wanted))
        return TrackText(
            overlay=overlay,
            values=tuple(sorted(values.items())),
        )

    async def _looked_up_metadata(
        self, report: MediaItemPlaybackProgressReport, wanted: frozenset[str]
    ) -> dict[str, str]:
        """
        Return the metadata of a track that the playback report does not carry.

        :param report: The playback report of the track.
        :param wanted: The metadata asked for, by the name a line selects.
        """
        try:
            item = await self.mass.music.get_item_by_uri(report.uri)
        except MediaNotFoundError, InvalidProviderID:
            # the track is not a library item the server can look up, which is no reason to
            # hold the rest of its text back
            return {}
        except MusicAssistantError as err:
            # a track that cannot be looked up is drawn without the lines that asked for
            # it, rather than leaving the display on the track before
            self.logger.debug("Unable to look up track %s for its text: %s", report.uri, err)
            return {}
        values: dict[str, str] = {}
        if METADATA_YEAR in wanted:
            album = getattr(item, "album", None)
            year = getattr(album, "year", None) or getattr(item, "year", None)
            if isinstance(year, int):
                values[METADATA_YEAR] = str(year)
        if METADATA_TRACK_NUMBER in wanted:
            number = getattr(item, "track_number", 0)
            if isinstance(number, int) and number > 0:
                values[METADATA_TRACK_NUMBER] = str(number)
        return values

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
        metrics: _UpdateMetrics,
    ) -> None:
        """Update one device without resending successful updates to other devices."""
        # the caller claimed this (device, track) pair before generating the artwork, so a
        # report of the same track that came in meanwhile neither generated nor sent again
        upload_started = time.monotonic()
        try:
            await device.update_track(metadata, image_data)
        except TuneshineApiError as err:
            self.logger.warning("Unable to update Tuneshine %s: %s", device.name, err)
        else:
            device.last_uri = uri
            self._log_device_update(
                device, uri, metrics, upload_ms=(time.monotonic() - upload_started) * 1000
            )

    def _log_device_update(
        self, device: TuneshineDevice, uri: str, metrics: _UpdateMetrics, *, upload_ms: float
    ) -> None:
        """
        Log how a track reached one device, and how much the image cost, when in debug.

        :param device: The device that was updated.
        :param uri: The track the device now shows.
        :param metrics: What the track cost to generate and deliver.
        :param upload_ms: How long the upload took, in milliseconds.
        """
        if not self.logger.isEnabledFor(logging.DEBUG):
            return
        self.logger.debug("Updated Tuneshine %s with track %s", device.name, uri)
        self.logger.debug(
            "Tuneshine %s metrics: %.1f kB image, generated in %.0f ms, uploaded in %.0f ms, "
            "%.0f ms end to end",
            device.name,
            metrics.image_bytes / 1024,
            metrics.generated_ms,
            upload_ms,
            metrics.since_report_ms,
        )


@dataclass(eq=False, slots=True)
class _InFlightTrack:
    """One track's artwork being generated, which a newer track can abandon."""

    uri: str
    cancelled: bool = False


@dataclass(frozen=True, slots=True)
class _UpdateMetrics:
    """What one track cost to deliver, for the debug log."""

    image_bytes: int
    generated_ms: float
    # the monotonic time the playback report was received at
    received: float

    @property
    def since_report_ms(self) -> float:
        """Return how long has passed since the report was received, in milliseconds."""
        return (time.monotonic() - self.received) * 1000


@dataclass(frozen=True, slots=True)
class TuneshineDisplayOptions:
    """How now-playing updates reach Tuneshine devices."""

    device_id: str | None = None
    animation: str = ANIMATION_NONE
    # the tuned animation parameters as hashable key/value pairs, so the placeholder cache
    # tells placeholders of different tuning apart
    tuned: tuple[tuple[str, float], ...] = ()
    # the text drawn over the artwork, or an overlay without lines for none
    text: TextOverlay = field(default_factory=TextOverlay)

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


def build_manual_addresses_config_entry(selected_addresses: list[str]) -> ConfigEntry:
    """
    Build the advanced setting that addresses devices without mDNS.

    :param selected_addresses: The addresses configured so far.
    """
    return ConfigEntry(
        key=CONF_MANUAL_ADDRESSES,
        type=ConfigEntryType.STRING,
        advanced=True,
        default_value=[],
        value=list(selected_addresses),
        multi_value=True,
        required=False,
        validate=_validate_manual_addresses,
    )
