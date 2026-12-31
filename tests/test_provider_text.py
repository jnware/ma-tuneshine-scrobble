"""The text settings as a real server serves them."""

import asyncio
from typing import Any

from music_assistant_models.enums import ConfigEntryType

from music_assistant.controllers.webserver.helpers.api_output import api_output_context
from music_assistant.mass import MusicAssistant
from tests import DOMAIN
from tuneshine_scrobble.text import TOP_BLOCK
from tuneshine_scrobble.text_settings import (
    CATEGORY_BOTTOM_BLOCK,
    CATEGORY_TOP_BLOCK,
    CONF_TEXT_ENABLED,
    line_key,
)


async def test_provider_offers_the_text_settings(mass: MusicAssistant) -> None:
    """The plugin offers the text switch and every advanced setting behind it."""
    step = await mass.config.setup_provider(DOMAIN)
    assert step.result is not None
    provider = mass.get_provider(step.result["instance_id"])
    assert provider is not None

    entries = {entry.key: entry for entry in await provider.get_config_entries()}

    assert entries[CONF_TEXT_ENABLED].type == ConfigEntryType.BOOLEAN
    assert entries[CONF_TEXT_ENABLED].default_value is False
    metadata = entries[line_key(TOP_BLOCK, 1, "metadata")]
    assert metadata.advanced
    assert metadata.depends_on == CONF_TEXT_ENABLED
    assert "title" in [option.value for option in metadata.options]


async def test_text_settings_reach_the_handler(mass: MusicAssistant) -> None:
    """Saving the text settings configures the text the handler draws."""
    step = await mass.config.setup_provider(DOMAIN)
    assert step.result is not None
    instance_id = step.result["instance_id"]
    await mass.config.save_provider_config(
        DOMAIN,
        {
            CONF_TEXT_ENABLED: True,
            line_key(TOP_BLOCK, 1, "metadata"): "year",
            line_key(TOP_BLOCK, 1, "align"): "right",
            line_key(TOP_BLOCK, 1, "font_color"): "ff0000",
        },
        instance_id=instance_id,
    )
    # a changed value reloads the plugin, so look at whatever is loaded at the time
    overlay: Any = None
    for _ in range(200):
        handler = getattr(mass.get_provider(instance_id), "_handler", None)
        text = handler.display.text if handler is not None else None
        if text is not None and text.top.lines:
            overlay = text
            break
        await asyncio.sleep(0.1)
    assert overlay is not None

    line = overlay.top.lines[0]
    assert line.metadata == "year"
    assert line.align == "right"
    assert line.font_color == (255, 0, 0)


async def test_the_block_sections_are_named_for_the_settings_screen(
    mass: MusicAssistant,
) -> None:
    """The settings screen receives a name for the top and the bottom text block."""
    step = await mass.config.setup_provider(DOMAIN)
    assert step.result is not None
    entries = await mass.config.get_provider_config_entries(step.result["instance_id"])

    with api_output_context(mass, None):
        seen = {
            entry.category: entry.to_dict().get("category_label")
            for entry in entries
            if entry.category in (CATEGORY_TOP_BLOCK, CATEGORY_BOTTOM_BLOCK)
        }

    assert seen == {
        CATEGORY_TOP_BLOCK: "Text at the top of the artwork",
        CATEGORY_BOTTOM_BLOCK: "Text at the bottom of the artwork",
    }
