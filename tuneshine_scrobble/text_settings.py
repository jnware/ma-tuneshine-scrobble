"""
The settings that shape the text drawn over the artwork.

One switch turns the text on. The settings behind it then decide what the two lines of the
top block and the two lines of the bottom block show, how they are aligned, in which color
they are drawn and with which outline, and how strongly each block stands out from the
artwork it is drawn over.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType

from .text import (
    ALIGN_LEFT,
    ALIGN_RIGHT,
    ALIGN_VALUES,
    BLOCK_VALUES,
    BOTTOM_BLOCK,
    LINES_PER_BLOCK,
    METADATA_ALBUM,
    METADATA_ARTIST,
    METADATA_TITLE,
    METADATA_VALUES,
    METADATA_YEAR,
    TOP_BLOCK,
    RGBColor,
    TextBlock,
    TextLine,
    TextOverlay,
    is_color,
    parse_color,
)

# a value the settings store: a switch, a choice, a color or a number
SettingValue = bool | float | int | str

# the switch that turns every line of text on or off
CONF_TEXT_ENABLED: Final[str] = "text_enabled"
CONF_TEXT_PADDING: Final[str] = "text_padding"
CONF_TEXT_LINE_SPACING: Final[str] = "text_line_spacing"
CONF_TEXT_UPPERCASE: Final[str] = "text_uppercase"

# the options of one line, in the order they are offered
OPTION_METADATA: Final[str] = "metadata"
OPTION_ALIGN: Final[str] = "align"
OPTION_FONT_COLOR: Final[str] = "font_color"
OPTION_OUTLINE_COLOR: Final[str] = "outline_color"
OPTION_OUTLINE_WIDTH: Final[str] = "outline_width"
LINE_OPTIONS: Final[tuple[str, ...]] = (
    OPTION_METADATA,
    OPTION_ALIGN,
    OPTION_FONT_COLOR,
    OPTION_OUTLINE_COLOR,
    OPTION_OUTLINE_WIDTH,
)

# the option of a whole block: how strongly its text and outline stand out from the artwork
OPTION_OPACITY: Final[str] = "opacity"
BLOCK_OPTIONS: Final[tuple[str, ...]] = (OPTION_OPACITY,)

# the config category each block of text groups its settings under
CATEGORY_TOP_BLOCK: Final[str] = "text_top_block"
CATEGORY_BOTTOM_BLOCK: Final[str] = "text_bottom_block"

# how far the text stays from the edge of the artwork, and how much blank artwork sits
# between the two lines of a block, both in pixels
PADDING_RANGE: Final[tuple[int, int]] = (0, 8)
LINE_SPACING_RANGE: Final[tuple[int, int]] = (0, 8)
# how thick the outline around the letters may be, in pixels
OUTLINE_WIDTH_RANGE: Final[tuple[int, int]] = (0, 3)
# how much of the artwork may show through a block's text and its outline
OPACITY_RANGE: Final[tuple[int, int]] = (0, 1)
OPACITY_STEP: Final[float] = 0.05

# The metadata the two lines of each block show unless the user picks another, and the edge
# each line is set against: the block at the top is set left, the one at the bottom right.
LINE_DEFAULTS: Final[dict[str, tuple[dict[str, SettingValue], ...]]] = {
    TOP_BLOCK: (
        {
            OPTION_METADATA: METADATA_TITLE,
            OPTION_ALIGN: ALIGN_LEFT,
            OPTION_FONT_COLOR: "ffffff",
            OPTION_OUTLINE_COLOR: "000000",
            OPTION_OUTLINE_WIDTH: 1,
        },
        {
            OPTION_METADATA: METADATA_ARTIST,
            OPTION_ALIGN: ALIGN_LEFT,
            OPTION_FONT_COLOR: "ffffff",
            OPTION_OUTLINE_COLOR: "000000",
            OPTION_OUTLINE_WIDTH: 1,
        },
    ),
    BOTTOM_BLOCK: (
        {
            OPTION_METADATA: METADATA_YEAR,
            OPTION_ALIGN: ALIGN_RIGHT,
            OPTION_FONT_COLOR: "ffffff",
            OPTION_OUTLINE_COLOR: "000000",
            OPTION_OUTLINE_WIDTH: 1,
        },
        {
            OPTION_METADATA: METADATA_ALBUM,
            OPTION_ALIGN: ALIGN_RIGHT,
            OPTION_FONT_COLOR: "ffffff",
            OPTION_OUTLINE_COLOR: "000000",
            OPTION_OUTLINE_WIDTH: 1,
        },
    ),
}

# How strongly each block stands out from the artwork unless the user picks another: the
# block at the top is drawn the strongest, the one at the bottom fades into the artwork.
BLOCK_DEFAULTS: Final[dict[str, dict[str, SettingValue]]] = {
    TOP_BLOCK: {OPTION_OPACITY: 0.7},
    BOTTOM_BLOCK: {OPTION_OPACITY: 0.5},
}


def line_key(block: str, line: int, option: str) -> str:
    """
    Return the config key the setting of one line of a block is stored under.

    :param block: The block the line belongs to, by its BLOCK_VALUES name.
    :param line: Which line of the block, counted from 1.
    :param option: The setting of the line, by its OPTION_ name.
    """
    return f"text_{block}_line_{line}_{option}"


def block_key(block: str, option: str) -> str:
    """
    Return the config key the setting of a whole block is stored under.

    :param block: The block, by its BLOCK_VALUES name.
    :param option: The setting of the block, by its OPTION_ name.
    """
    return f"text_{block}_{option}"


def text_setting_defaults() -> dict[str, SettingValue]:
    """Return the default of every text setting, by its config key."""
    defaults: dict[str, SettingValue] = {
        CONF_TEXT_ENABLED: False,
        CONF_TEXT_PADDING: 1,
        CONF_TEXT_LINE_SPACING: 1,
        CONF_TEXT_UPPERCASE: True,
    }
    defaults |= {
        line_key(block, number, option): LINE_DEFAULTS[block][number - 1][option]
        for block in BLOCK_VALUES
        for number in range(1, LINES_PER_BLOCK + 1)
        for option in LINE_OPTIONS
    }
    defaults |= {
        block_key(block, option): BLOCK_DEFAULTS[block][option]
        for block in BLOCK_VALUES
        for option in BLOCK_OPTIONS
    }
    return defaults


def build_text_config_entries(
    current: Mapping[str, SettingValue],
) -> tuple[ConfigEntry, ...]:
    """
    Build the switch that turns text on and the advanced settings behind it.

    Every setting behind the switch depends on it, so they are offered only while text is
    drawn at all. The settings of the two lines of a block sit together under the block's
    category, so the top and the bottom block each read as one section.

    :param current: The text settings configured so far, by config key.
    """
    entries: list[ConfigEntry] = [
        ConfigEntry(
            key=CONF_TEXT_ENABLED,
            type=ConfigEntryType.BOOLEAN,
            default_value=False,
            value=bool(current.get(CONF_TEXT_ENABLED, False)),
            required=False,
        ),
        ConfigEntry(
            key=CONF_TEXT_PADDING,
            type=ConfigEntryType.INTEGER,
            default_value=1,
            value=_whole(current, CONF_TEXT_PADDING, PADDING_RANGE),
            range=PADDING_RANGE,
            step=1,
            advanced=True,
            depends_on=CONF_TEXT_ENABLED,
            required=False,
        ),
        ConfigEntry(
            key=CONF_TEXT_LINE_SPACING,
            type=ConfigEntryType.INTEGER,
            default_value=1,
            value=_whole(current, CONF_TEXT_LINE_SPACING, LINE_SPACING_RANGE),
            range=LINE_SPACING_RANGE,
            step=1,
            advanced=True,
            depends_on=CONF_TEXT_ENABLED,
            required=False,
        ),
        ConfigEntry(
            key=CONF_TEXT_UPPERCASE,
            type=ConfigEntryType.BOOLEAN,
            default_value=True,
            value=bool(current.get(CONF_TEXT_UPPERCASE, True)),
            advanced=True,
            depends_on=CONF_TEXT_ENABLED,
            required=False,
        ),
    ]
    entries += [
        _line_entry(block, number, option, current)
        for block in BLOCK_VALUES
        for number in range(1, LINES_PER_BLOCK + 1)
        for option in LINE_OPTIONS
    ]
    entries += [
        _block_entry(block, option, current) for block in BLOCK_VALUES for option in BLOCK_OPTIONS
    ]
    return tuple(entries)


def _block_entry(block: str, option: str, current: Mapping[str, SettingValue]) -> ConfigEntry:
    """
    Build one setting of a whole block of text.

    :param block: The block, by its BLOCK_VALUES name.
    :param option: The setting of the block, by its OPTION_ name.
    :param current: The text settings configured so far, by config key.
    """
    key = block_key(block, option)
    default = text_setting_defaults()[key]
    return ConfigEntry(
        key=key,
        type=ConfigEntryType.FLOAT,
        default_value=default,
        value=_fraction(current, key, OPACITY_RANGE),
        range=OPACITY_RANGE,
        step=OPACITY_STEP,
        category=CATEGORY_TOP_BLOCK if block == TOP_BLOCK else CATEGORY_BOTTOM_BLOCK,
        advanced=True,
        depends_on=CONF_TEXT_ENABLED,
        required=False,
    )


def _line_entry(
    block: str, number: int, option: str, current: Mapping[str, SettingValue]
) -> ConfigEntry:
    """
    Build one setting of one line of a block.

    :param block: The block the line belongs to, by its BLOCK_VALUES name.
    :param number: Which line of the block, counted from 1.
    :param option: The setting of the line, by its OPTION_ name.
    :param current: The text settings configured so far, by config key.
    """
    key = line_key(block, number, option)
    default = text_setting_defaults()[key]
    value = current.get(key, default)
    category = CATEGORY_TOP_BLOCK if block == TOP_BLOCK else CATEGORY_BOTTOM_BLOCK
    if option == OPTION_METADATA:
        return _choice_entry(key, default, current, METADATA_VALUES, category)
    if option == OPTION_ALIGN:
        return _choice_entry(key, default, current, ALIGN_VALUES, category)
    if option in (OPTION_FONT_COLOR, OPTION_OUTLINE_COLOR):
        return ConfigEntry(
            key=key,
            type=ConfigEntryType.STRING,
            default_value=default,
            value=value if is_color(value) else default,
            validate=is_color,
            category=category,
            advanced=True,
            depends_on=CONF_TEXT_ENABLED,
            required=False,
        )
    return ConfigEntry(
        key=key,
        type=ConfigEntryType.INTEGER,
        default_value=default,
        value=_whole(current, key, OUTLINE_WIDTH_RANGE),
        range=OUTLINE_WIDTH_RANGE,
        step=1,
        category=category,
        advanced=True,
        depends_on=CONF_TEXT_ENABLED,
        required=False,
    )


def _choice_entry(
    key: str,
    default: SettingValue,
    current: Mapping[str, SettingValue],
    choices: tuple[str, ...],
    category: str,
) -> ConfigEntry:
    """
    Build a setting that offers a fixed set of choices.

    :param key: The setting to build, by its config key.
    :param default: The value the setting starts at.
    :param current: The text settings configured so far, by config key.
    :param choices: The choices the setting offers, in the order they are shown.
    :param category: The block whose settings this one belongs to.
    """
    value = current.get(key, default)
    return ConfigEntry(
        key=key,
        type=ConfigEntryType.STRING,
        default_value=default,
        value=value if isinstance(value, str) and value in choices else default,
        # the labels of these fixed options resolve from strings.json
        options=[ConfigValueOption(choice) for choice in choices],
        category=category,
        advanced=True,
        depends_on=CONF_TEXT_ENABLED,
        required=False,
    )


def text_overlay(current: Mapping[str, SettingValue]) -> TextOverlay:
    """
    Return the text the configured settings draw.

    A display whose text is switched off, or that draws no line at all, gets an overlay of
    two empty blocks: nothing is drawn and no metadata has to be looked up for it.

    :param current: The text settings configured so far, by config key.
    """
    if not current.get(CONF_TEXT_ENABLED, False):
        return TextOverlay()
    return TextOverlay(
        top=_block(current, TOP_BLOCK),
        bottom=_block(current, BOTTOM_BLOCK),
        padding=_whole(current, CONF_TEXT_PADDING, PADDING_RANGE),
        line_spacing=_whole(current, CONF_TEXT_LINE_SPACING, LINE_SPACING_RANGE),
        uppercase=bool(current.get(CONF_TEXT_UPPERCASE, True)),
    )


def _block(current: Mapping[str, SettingValue], block: str) -> TextBlock:
    """
    Return the lines the settings draw for one block of text.

    :param current: The text settings configured so far, by config key.
    :param block: The block to read, by its BLOCK_VALUES name.
    """
    return TextBlock(
        lines=tuple(
            TextLine(
                metadata=_choice(
                    current, line_key(block, number, OPTION_METADATA), METADATA_VALUES
                ),
                align=_choice(current, line_key(block, number, OPTION_ALIGN), ALIGN_VALUES),
                font_color=_color(current, line_key(block, number, OPTION_FONT_COLOR)),
                outline_color=_color(current, line_key(block, number, OPTION_OUTLINE_COLOR)),
                outline_width=_whole(
                    current, line_key(block, number, OPTION_OUTLINE_WIDTH), OUTLINE_WIDTH_RANGE
                ),
            )
            for number in range(1, LINES_PER_BLOCK + 1)
        ),
        opacity=_fraction(current, block_key(block, OPTION_OPACITY), OPACITY_RANGE),
    )


def _choice(current: Mapping[str, SettingValue], key: str, choices: tuple[str, ...]) -> str:
    """
    Return a configured choice, falling back to its default when it is not one.

    :param current: The text settings configured so far, by config key.
    :param key: The setting to read.
    :param choices: The choices the setting offers.
    """
    value = current.get(key)
    if isinstance(value, str) and value in choices:
        return value
    default = text_setting_defaults()[key]
    assert isinstance(default, str)
    return default


def _color(current: Mapping[str, SettingValue], key: str) -> RGBColor:
    """
    Return a configured color.

    :param current: The text settings configured so far, by config key.
    :param key: The color setting to read.
    """
    default = text_setting_defaults()[key]
    assert isinstance(default, str)
    return parse_color(current.get(key), parse_color(default))


def _fraction(current: Mapping[str, SettingValue], key: str, bounds: tuple[int, int]) -> float:
    """
    Return a configured fraction held within the range its setting allows.

    :param current: The text settings configured so far, by config key.
    :param key: The setting to read.
    :param bounds: The lowest and highest value the setting allows.
    """
    default = text_setting_defaults()[key]
    assert isinstance(default, float)
    value = current.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    return min(max(float(value), bounds[0]), bounds[1])


def _whole(current: Mapping[str, SettingValue], key: str, bounds: tuple[int, int]) -> int:
    """
    Return a configured whole number held within the range its setting allows.

    :param current: The text settings configured so far, by config key.
    :param key: The setting to read.
    :param bounds: The lowest and highest value the setting allows.
    """
    default = text_setting_defaults()[key]
    assert isinstance(default, int)
    value = current.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    return round(min(max(float(value), bounds[0]), bounds[1]))
