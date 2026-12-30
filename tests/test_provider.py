"""Tests of the provider, loaded by a real server."""

import asyncio

from music_assistant_models.enums import ProviderTier

from music_assistant.mass import MusicAssistant
from music_assistant.models.plugin import PluginProvider
from tests import DOMAIN
from tests.fake_device import FakeTuneshine
from tuneshine_scrobble import (
    ALL_TUNESHINES,
    CONF_MANUAL_ADDRESSES,
    build_target_device_config_entry,
)


def test_target_device_config_defaults_to_all() -> None:
    """The device selector defaults to every discovered Tuneshine."""
    entry = build_target_device_config_entry({}, ALL_TUNESHINES)

    assert entry.default_value == ALL_TUNESHINES
    assert [option.value for option in entry.options] == [ALL_TUNESHINES]


async def test_provider_loads(mass: MusicAssistant) -> None:
    """The server loads the provider from this repository as a community plugin."""
    assert mass.get_provider_manifest(DOMAIN).tier == ProviderTier.COMMUNITY


async def test_plugin_setup(mass: MusicAssistant) -> None:
    """The provider can be added without an available device."""
    step = await mass.config.setup_provider(DOMAIN)
    assert step.result is not None
    provider = mass.get_provider(step.result["instance_id"])
    assert isinstance(provider, PluginProvider)


async def test_plugin_allows_multiple_instances(mass: MusicAssistant) -> None:
    """Separate plugin instances can be configured independently."""
    first = await mass.config.setup_provider(DOMAIN)
    second = await mass.config.setup_provider(DOMAIN)

    assert first.result is not None
    assert second.result is not None
    assert first.result["instance_id"] != second.result["instance_id"]


async def test_manual_address_is_picked_up_by_a_loaded_plugin(mass: MusicAssistant) -> None:
    """A device configured by hand joins a plugin that a real server has loaded."""
    device = await FakeTuneshine().start()
    try:
        step = await mass.config.setup_provider(DOMAIN)
        assert step.result is not None
        instance_id = step.result["instance_id"]
        await mass.config.save_provider_config(
            DOMAIN, {CONF_MANUAL_ADDRESSES: [device.base_url]}, instance_id=instance_id
        )
        # a changed value reloads the provider, so look at whatever is loaded at the time
        devices: dict[str, object] = {}
        for _ in range(200):
            loaded = mass.get_provider(instance_id)
            devices = getattr(loaded, "_devices", None) or {}
            if devices:
                break
            await asyncio.sleep(0.1)
        assert list(devices) == [device.hardware_id]
    finally:
        await device.stop()
