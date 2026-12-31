"""Tests for finding, reaching and keeping a Tuneshine device."""

from __future__ import annotations

import asyncio
import importlib
import logging
import socket
from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock
from urllib.parse import urlsplit

import aiohttp
import pytest
from music_assistant_models.config_entries import ConfigEntry, ProviderConfig
from music_assistant_models.enums import ConfigEntryType, ProviderType
from music_assistant_models.provider import ProviderManifest
from zeroconf import ServiceStateChange
from zeroconf.asyncio import AsyncServiceInfo

from tests import DOMAIN
from tests.fake_device import FakeTuneshine, service_info
from tuneshine_scrobble import (
    ALL_TUNESHINES,
    CONF_MANUAL_ADDRESSES,
    CONF_TARGET_DEVICE,
    MDNS_FIND_TIMEOUT,
    MDNS_SERVICE_TYPE,
    TuneshineScrobbleProvider,
    _base_url_from_service,
    _parse_manual_address,
    _service_key,
    _validate_manual_addresses,
    build_manual_addresses_config_entry,
)
from tuneshine_scrobble.api import TuneshineApiError, TuneshineDevice

if TYPE_CHECKING:
    from music_assistant import MusicAssistant


class _FakeDiscovery:
    """Stand in for the server's discovery controller."""

    def __init__(self, services: dict[str, AsyncServiceInfo] | None = None) -> None:
        self.services = services or {}
        self.confirm_calls: list[tuple[str, str, str]] = []
        self.found_calls: list[tuple[str, str | None, float]] = []
        self.confirms = True

    def get_mdns_service_names(self, service_type: str) -> set[str]:
        """Return the services of a type that the network is known to offer."""
        del service_type
        # the discovery controller keys its cache on the lowercased name with its trailing dot
        return {name if name.endswith(".") else f"{name}." for name in self.services}

    async def async_find_mdns_service(
        self, service_type: str, name_filter: str | None = None, timeout: float = 3.0
    ) -> AsyncServiceInfo | None:
        """
        Return the service of a name, if it is known.

        The filter is the device part of the service name, as the discovery controller
        takes it, so it is matched against the start of the cache name.
        """
        self.found_calls.append((service_type, name_filter, timeout))
        for name, info in self.services.items():
            if name_filter is None or name.startswith(name_filter.lower()):
                return info
        return None

    async def async_confirm_mdns_service(self, service_type: str, name: str, address: str) -> bool:
        """Return whether a device still answers on mDNS."""
        self.confirm_calls.append((service_type, name, address))
        return self.confirms


class _FakeMass:
    """Supply the server facilities the provider uses to find and connect devices."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        services: dict[str, AsyncServiceInfo] | None = None,
    ) -> None:
        self.http_session = session
        self.discovery = _FakeDiscovery(services)
        self.cache = MagicMock()
        self.config = MagicMock()
        self.config.get_raw_provider_config_value.return_value = None
        self.timers: dict[str, Any] = {}
        self.tasks: dict[str, Any] = {}

    def call_later(
        self,
        delay: float,
        target: Any,
        *args: Any,
        task_id: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """Schedule a call, replacing a pending call under the same id."""
        if task_id is not None:
            self.cancel_timer(task_id)
        handle = asyncio.get_running_loop().call_later(delay, target, *args, **kwargs)
        if task_id is not None:
            self.timers[task_id] = handle
        return handle

    def cancel_timer(self, task_id: str) -> None:
        """Cancel a scheduled call."""
        if (handle := self.timers.pop(task_id, None)) is not None:
            handle.cancel()

    def cancel_task(self, task_id: str) -> None:
        """Forget a task."""
        self.tasks.pop(task_id, None)


class _TestProvider(TuneshineScrobbleProvider):
    """A provider that runs on a server stand-in, for the discovery tests."""

    def __init__(self, mass: _FakeMass, manual_addresses: list[str] | None = None) -> None:
        super().__init__(
            cast("MusicAssistant", mass),
            ProviderManifest(
                type=ProviderType.PLUGIN,
                domain=DOMAIN,
                name="Tuneshine Scrobbler",
                description="Sends tracks to Tuneshine devices.",
                codeowners=["@test"],
            ),
            _config(manual_addresses or []),
        )


def _config(manual_addresses: list[str]) -> ProviderConfig:
    """Return a provider config holding the given manual addresses."""
    return cast(
        "ProviderConfig",
        ProviderConfig.parse(
            [
                ConfigEntry(
                    key=CONF_MANUAL_ADDRESSES,
                    type=ConfigEntryType.STRING,
                    default_value=[],
                    multi_value=True,
                    required=False,
                ),
                ConfigEntry(
                    key=CONF_TARGET_DEVICE,
                    type=ConfigEntryType.STRING,
                    default_value=ALL_TUNESHINES,
                    required=False,
                ),
            ],
            {
                "domain": DOMAIN,
                "instance_id": f"{DOMAIN}_test",
                "enabled": True,
                "type": ProviderType.PLUGIN.value,
                "values": {CONF_MANUAL_ADDRESSES: manual_addresses},
            },
        ),
    )


def _provider(mass: _FakeMass, manual_addresses: list[str] | None = None) -> _TestProvider:
    """Build a provider around the server facilities of a test."""
    provider = _TestProvider(mass, manual_addresses)
    provider.logger = logging.getLogger(DOMAIN)
    return provider


def _service_for(device: FakeTuneshine, name: str = "tuneshine-abcd") -> AsyncServiceInfo:
    """Return the mDNS service that points at a Tuneshine stand-in."""
    url = urlsplit(device.base_url)
    assert url.hostname is not None
    assert url.port is not None
    return AsyncServiceInfo(
        MDNS_SERVICE_TYPE,
        f"{name}.{MDNS_SERVICE_TYPE}",
        addresses=[socket.inet_aton(url.hostname)],
        port=url.port,
        server=f"{name}.local.",
    )


@pytest.fixture(autouse=True)
def _device_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the loopback address of a stand-in pass as the address of a device on the network."""
    # the server leaves loopback addresses out of what mDNS announces, so the stand-in that
    # answers on it has to be let through for the discovery tests
    module = importlib.import_module("tuneshine_scrobble")
    monkeypatch.setattr(
        module,
        "get_ip_addresses_from_zeroconf",
        lambda info, prefer_ipv6=False: info.parsed_addresses(),  # noqa: ARG005
    )


@pytest.fixture
async def session() -> AsyncGenerator[aiohttp.ClientSession]:
    """Return an HTTP session for the test."""
    async with aiohttp.ClientSession() as session:
        yield session


@pytest.fixture
async def device() -> AsyncGenerator[FakeTuneshine]:
    """Return a Tuneshine stand-in that answers on loopback."""
    fake = await FakeTuneshine().start()
    try:
        yield fake
    finally:
        await fake.stop()


async def test_manual_address_connects_without_mdns(
    device: FakeTuneshine, session: aiohttp.ClientSession
) -> None:
    """A configured address adds a device even when mDNS knows nothing about it."""
    provider = _provider(_FakeMass(session), [device.base_url])

    await provider._refresh_devices()

    assert list(provider._devices) == [device.hardware_id]
    assert provider._devices[device.hardware_id].base_url == device.base_url


async def test_manual_address_replaces_mdns_discovery(
    device: FakeTuneshine, session: aiohttp.ClientSession
) -> None:
    """MDNS announcements do not add devices when addresses are configured by hand."""
    mass = _FakeMass(
        session, {_service_key(f"tuneshine-abcd.{MDNS_SERVICE_TYPE}"): _service_for(device)}
    )
    provider = _provider(mass, [device.base_url])

    await provider.on_mdns_service_state_change(
        f"tuneshine-abcd.{MDNS_SERVICE_TYPE}",
        ServiceStateChange.Added,
        _service_for(device),
    )

    assert provider._devices == {}


async def test_manual_address_is_retried_when_the_device_is_off(
    device: FakeTuneshine, session: aiohttp.ClientSession
) -> None:
    """A device that is switched off when the plugin loads joins when it comes back."""
    provider = _provider(_FakeMass(session), [device.base_url])
    await device.stop()

    await provider._refresh_devices()
    assert provider._devices == {}

    await device.start()
    await provider._refresh_devices()

    assert list(provider._devices) == [device.hardware_id]


async def test_manual_address_defaults_to_the_device_port() -> None:
    """An address without a port uses the port a Tuneshine serves its API on."""
    assert _parse_manual_address("192.168.1.50") == "http://192.168.1.50:80"
    assert _parse_manual_address("tuneshine-abcd.local") == "http://tuneshine-abcd.local:80"
    assert _parse_manual_address("192.168.1.50:8080") == "http://192.168.1.50:8080"
    assert _parse_manual_address("http://192.168.1.50") == "http://192.168.1.50:80"
    assert _parse_manual_address(" http://192.168.1.50:8080/ ") == "http://192.168.1.50:8080"
    assert _parse_manual_address("fe80::1%eth0") == "http://[fe80::1]:80"


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "ftp://192.168.1.50",
        "192.168.1.50:notaport",
        "http://192.168.1.50/image",
        "http://",
        "https://192.168.1.50",
    ],
)
def test_manual_address_refuses_what_cannot_name_a_device(value: str) -> None:
    """An address that cannot name a device is refused rather than tried."""
    with pytest.raises(TuneshineApiError):
        _parse_manual_address(value)


def test_manual_address_entry_validates_every_address() -> None:
    """The advanced setting keeps out addresses that cannot name a device."""
    entry = build_manual_addresses_config_entry(["192.168.1.50"])

    assert entry.advanced is True
    assert entry.multi_value is True
    assert entry.default_value == []
    assert entry.value == ["192.168.1.50"]
    assert _validate_manual_addresses(["192.168.1.50", "tuneshine-abcd.local:8080"])
    assert not _validate_manual_addresses(["192.168.1.50", "ftp://192.168.1.50"])
    assert not _validate_manual_addresses("192.168.1.50")


async def test_busy_device_is_retried_until_it_answers(
    device: FakeTuneshine, session: aiohttp.ClientSession
) -> None:
    """A device that answers HTTP 408 is asked again after a pause, and taken up."""
    device.fail_next = 1
    client = TuneshineDevice(session, device.base_url)

    await client.connect()

    assert client.hardware_id == device.hardware_id
    assert device.requests.count(("GET", "/openapi.json")) == 2


async def test_retries_stop_when_the_device_keeps_failing(
    device: FakeTuneshine, session: aiohttp.ClientSession
) -> None:
    """A device that never gets any faster is given up on, and says how often it was tried."""
    device.fail_next = 10
    client = TuneshineDevice(session, device.base_url)

    with pytest.raises(TuneshineApiError, match="3 attempts"):
        await client.connect()

    assert device.requests.count(("GET", "/openapi.json")) == 3


async def test_compatibility_refusal_is_not_retried(
    device: FakeTuneshine, session: aiohttp.ClientSession
) -> None:
    """A device that answers with an unusable API is refused at once."""
    device.spec = {"paths": {}}
    client = TuneshineDevice(session, device.base_url)

    with pytest.raises(TuneshineApiError, match="GET /state"):
        await client.connect()

    assert device.requests.count(("GET", "/openapi.json")) == 1


async def test_a_timeout_names_the_timeout(
    device: FakeTuneshine,
    session: aiohttp.ClientSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request that gets no answer names the timeout, not an empty reason."""
    device.hang = 10
    device.hang_seconds = 5.0
    monkeypatch.setattr("tuneshine_scrobble.api.REQUEST_TIMEOUT", aiohttp.ClientTimeout(total=0.1))
    monkeypatch.setattr("tuneshine_scrobble.api.RETRY_DELAYS", (0.0,))
    client = TuneshineDevice(session, device.base_url)

    with pytest.raises(TuneshineApiError, match="TimeoutError"):
        await client.connect()


async def test_upload_uses_a_fresh_connection(
    device: FakeTuneshine, session: aiohttp.ClientSession
) -> None:
    """Each upload opens its own connection, so a stale pooled one cannot break it."""
    client = TuneshineDevice(session, device.base_url)

    await client.update_track({"itemId": "one"}, b"webp")
    await client.update_track({"itemId": "two"}, b"webp")

    assert len(device.uploads) == 2
    connector = session.connector
    assert connector is not None
    # no connection is kept around for the next upload: the device closes it after answering
    assert not connector._conns


async def test_mdns_service_uses_its_address_not_its_hostname() -> None:
    """A discovered device is reached by its address, which skips an mDNS lookup per request."""
    info = service_info(name="tuneshine-abcd", address="192.168.1.50", port=8080)

    assert _base_url_from_service(info) == "http://192.168.1.50:8080"


async def test_mdns_service_without_an_address_falls_back_to_its_hostname() -> None:
    """A service that announced no address is reached through its hostname."""
    info = AsyncServiceInfo(
        MDNS_SERVICE_TYPE,
        f"tuneshine-abcd.{MDNS_SERVICE_TYPE}",
        addresses=[],
        port=80,
        server="tuneshine-abcd.local.",
    )

    assert _base_url_from_service(info) == "http://tuneshine-abcd.local:80"


async def test_reannouncement_of_a_known_device_is_not_reconnected(
    device: FakeTuneshine, session: aiohttp.ClientSession
) -> None:
    """A repeated mDNS announcement does not take the device's one connection from an update."""
    info = _service_for(device)
    provider = _provider(_FakeMass(session))
    name = f"tuneshine-abcd.{MDNS_SERVICE_TYPE}"

    await provider.on_mdns_service_state_change(name, ServiceStateChange.Added, info)
    requests_before = len(device.requests)
    await provider.on_mdns_service_state_change(name, ServiceStateChange.Updated, info)

    assert len(device.requests) == requests_before
    assert list(provider._devices) == [device.hardware_id]


async def test_a_device_that_still_answers_keeps_its_place(
    device: FakeTuneshine, session: aiohttp.ClientSession
) -> None:
    """A device whose mDNS record ran out but that still answers is not dropped."""
    mass = _FakeMass(session)
    provider = _provider(mass)
    provider._devices[device.hardware_id] = TuneshineDevice(session, device.base_url)
    provider._service_device_ids[_service_key(f"tuneshine-abcd.{MDNS_SERVICE_TYPE}")] = (
        device.hardware_id
    )
    mass.discovery.confirms = True

    still_there = await provider.confirm_mdns_service_removed(f"tuneshine-abcd.{MDNS_SERVICE_TYPE}")

    assert still_there is False
    assert mass.discovery.confirm_calls == [
        (MDNS_SERVICE_TYPE, f"tuneshine-abcd.{MDNS_SERVICE_TYPE}", "127.0.0.1")
    ]


async def test_a_device_that_no_longer_answers_is_dropped(
    device: FakeTuneshine, session: aiohttp.ClientSession
) -> None:
    """A device that does not answer at its address is accepted as gone."""
    mass = _FakeMass(session)
    provider = _provider(mass)
    provider._devices[device.hardware_id] = TuneshineDevice(session, device.base_url)
    provider._service_device_ids[_service_key(f"tuneshine-abcd.{MDNS_SERVICE_TYPE}")] = (
        device.hardware_id
    )
    mass.discovery.confirms = False

    gone = await provider.confirm_mdns_service_removed(f"tuneshine-abcd.{MDNS_SERVICE_TYPE}")

    assert gone is True


async def test_device_from_mdns_is_connected_on_refresh(
    device: FakeTuneshine, session: aiohttp.ClientSession
) -> None:
    """A device the browser already knew is taken up on the provider's own refresh."""
    key = _service_key(f"tuneshine-abcd.{MDNS_SERVICE_TYPE}")
    mass = _FakeMass(session, {key: _service_for(device)})
    provider = _provider(mass)

    await provider._refresh_devices()

    assert list(provider._devices) == [device.hardware_id]
    assert mass.discovery.found_calls[0][1] == "tuneshine-abcd"


async def test_refresh_leaves_out_a_device_it_already_has(
    device: FakeTuneshine, session: aiohttp.ClientSession
) -> None:
    """A connected device is not validated again by the periodic refresh."""
    key = _service_key(f"tuneshine-abcd.{MDNS_SERVICE_TYPE}")
    provider = _provider(_FakeMass(session, {key: _service_for(device)}))

    await provider._refresh_devices()
    requests_before = len(device.requests)
    await provider._refresh_devices()

    assert len(device.requests) == requests_before


async def test_refresh_is_scheduled_again_and_stops_on_unload(
    device: FakeTuneshine, session: aiohttp.ClientSession
) -> None:
    """The refresh keeps looking for a missing device, and stops when the plugin unloads."""
    mass = _FakeMass(session)
    provider = _provider(mass, [device.base_url])

    await provider._refresh_devices()
    assert provider._refresh_task_id in mass.timers

    await provider.unload()
    assert provider._refresh_task_id not in mass.timers


async def test_an_unreachable_device_is_warned_about_once(
    device: FakeTuneshine, session: aiohttp.ClientSession, caplog: pytest.LogCaptureFixture
) -> None:
    """A device that stays off is warned about once, not on every refresh."""
    provider = _provider(_FakeMass(session), [device.base_url])
    await device.stop()

    with caplog.at_level(logging.WARNING, logger=DOMAIN):
        await provider._add_device(device.base_url, device.base_url, None)
        await provider._add_device(device.base_url, device.base_url, None)

    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1


async def test_mdns_lookups_are_bounded(
    device: FakeTuneshine, session: aiohttp.ClientSession
) -> None:
    """The refresh looks at a known mDNS service for a bounded time only."""
    key = _service_key(f"tuneshine-abcd.{MDNS_SERVICE_TYPE}")
    mass = _FakeMass(session, {key: _service_for(device)})
    provider = _provider(mass)

    await provider._refresh_discovered_devices()

    assert mass.discovery.found_calls == [(MDNS_SERVICE_TYPE, "tuneshine-abcd", MDNS_FIND_TIMEOUT)]
    assert 0 < MDNS_FIND_TIMEOUT <= 5


async def test_a_device_that_leaves_and_returns_is_added_again(
    device: FakeTuneshine, session: aiohttp.ClientSession
) -> None:
    """A device that leaves the network and comes back is taken up on its next announcement."""
    info = _service_for(device)
    name = f"tuneshine-abcd.{MDNS_SERVICE_TYPE}"
    provider = _provider(_FakeMass(session))

    await provider.on_mdns_service_state_change(name, ServiceStateChange.Added, info)
    assert list(provider._devices) == [device.hardware_id]

    await provider.on_mdns_service_state_change(name, ServiceStateChange.Removed, None)
    assert provider._devices == {}
    assert provider._service_device_ids == {}

    await provider.on_mdns_service_state_change(name, ServiceStateChange.Added, info)
    assert list(provider._devices) == [device.hardware_id]
    assert provider._service_device_ids == {_service_key(name): device.hardware_id}


async def test_a_name_that_moves_to_another_device_drops_the_old_one(
    device: FakeTuneshine, session: aiohttp.ClientSession
) -> None:
    """When a service name now belongs to another device, the old one is forgotten."""
    other = await FakeTuneshine(hardware_id="11:22:33:44:55:66", name="Bedroom").start()
    try:
        name = f"tuneshine-abcd.{MDNS_SERVICE_TYPE}"
        provider = _provider(_FakeMass(session))
        await provider.on_mdns_service_state_change(
            name, ServiceStateChange.Added, _service_for(device)
        )
        assert list(provider._devices) == [device.hardware_id]

        await provider.on_mdns_service_state_change(
            name, ServiceStateChange.Added, _service_for(other)
        )

        assert list(provider._devices) == [other.hardware_id]
        assert provider._connected_addresses == {other.base_url}
    finally:
        await other.stop()


async def test_dropping_a_device_also_clears_its_address(
    device: FakeTuneshine, session: aiohttp.ClientSession
) -> None:
    """A forgotten device no longer counts as a connected address."""
    provider = _provider(_FakeMass(session), [device.base_url])
    await provider._refresh_devices()

    provider._drop_device(device.hardware_id)

    assert provider._devices == {}
    assert provider._connected_addresses == set()


async def test_a_device_showing_the_track_is_not_uploaded_to_again(
    device: FakeTuneshine, session: aiohttp.ClientSession
) -> None:
    """The device's own status names the track it shows, and nothing else does."""
    device.state_extra = {
        "imageSource": "local",
        "localMetadata": {"itemId": "library://track/1"},
    }
    provider = _provider(_FakeMass(session), [device.base_url])
    await provider._refresh_devices()
    known = provider._devices[device.hardware_id]

    assert await known.playing_uri() == "library://track/1"

    child = {"itemId": "library://track/2"}
    device.state_extra = {"imageSource": "local", "localMetadata": child}
    assert await known.playing_uri() == "library://track/2"

    # a display showing an image the local API did not set is not one of its tracks
    device.state_extra = {"imageSource": "remote", "localMetadata": child}
    assert await known.playing_uri() is None

    # a device that stopped answering has an unknown display, not the track it last had
    await device.stop()
    assert await known.playing_uri() is None


async def test_connecting_remembers_the_track_already_on_the_display(
    device: FakeTuneshine, session: aiohttp.ClientSession
) -> None:
    """A device that is connected while showing a track is not sent it again."""
    device.state_extra = {
        "imageSource": "local",
        "localMetadata": {"itemId": "library://track/1"},
    }
    client = TuneshineDevice(session, device.base_url)

    await client.connect()

    assert client.last_uri == "library://track/1"


async def test_connecting_to_an_idle_device_shows_no_track(
    device: FakeTuneshine, session: aiohttp.ClientSession
) -> None:
    """A device with no track on its display has none to hold back."""
    client = TuneshineDevice(session, device.base_url)

    await client.connect()

    assert client.last_uri is None
