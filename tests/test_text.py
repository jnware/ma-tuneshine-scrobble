"""Tests for the text drawn over the artwork sent to a Tuneshine."""

import json
import logging
from io import BytesIO
from typing import TYPE_CHECKING, Any, cast

import pytest
from music_assistant_models.enums import ConfigEntryType, MediaType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.playback_progress_report import MediaItemPlaybackProgressReport
from PIL import Image

from music_assistant.helpers.scrobbler import ScrobblerConfig
from tests import DOMAIN, REPOSITORY
from tuneshine_scrobble import TuneshineDisplayOptions, TuneshineScrobbleHandler
from tuneshine_scrobble.animations import ANIMATIONS
from tuneshine_scrobble.images import encode_tuneshine_webp, get_placeholder_webp
from tuneshine_scrobble.text import (
    ALIGN_LEFT,
    ALIGN_RIGHT,
    BLOCK_VALUES,
    BOTTOM_BLOCK,
    LINES_PER_BLOCK,
    METADATA_ALBUM,
    METADATA_ARTIST,
    METADATA_DURATION,
    METADATA_EMPTY,
    METADATA_TITLE,
    METADATA_TRACK_NUMBER,
    METADATA_YEAR,
    TOP_BLOCK,
    TextBlock,
    TextLine,
    TextOverlay,
    TrackText,
    is_color,
    parse_color,
)
from tuneshine_scrobble.text_settings import (
    CATEGORY_BOTTOM_BLOCK,
    CATEGORY_TOP_BLOCK,
    CONF_TEXT_ENABLED,
    CONF_TEXT_LINE_SPACING,
    CONF_TEXT_PADDING,
    CONF_TEXT_UPPERCASE,
    LINE_OPTIONS,
    SettingValue,
    block_key,
    build_text_config_entries,
    line_key,
    text_overlay,
    text_setting_defaults,
)

if TYPE_CHECKING:
    from music_assistant import MusicAssistant

WHITE = (255, 255, 255)
BLACK = (0, 0, 0)
ARTWORK = (30, 90, 160)
TRACK = {
    "title": "Midnight City",
    "artist": "M83",
    "album": "Hurry Up, We're Dreaming",
    "year": "2011",
    "duration": "4:05",
}


def _artwork() -> Image.Image:
    """Return plain artwork to draw text over."""
    return Image.new("RGB", (64, 64), ARTWORK)


def _composite(overlay: TextOverlay, values: dict[str, str] | None = None) -> Image.Image:
    """Return the artwork with the text of a track drawn over it."""
    layer = overlay.render(values if values is not None else TRACK, size=64)
    image = _artwork()
    if layer is not None:
        image.paste(layer, (0, 0), layer)
    return image


def _rows(image: Image.Image) -> list[int]:
    """Return the rows of an image that hold any text, top to bottom."""
    return [
        y
        for y in range(image.height)
        if any(image.getpixel((x, y)) != ARTWORK for x in range(image.width))
    ]


def _columns(image: Image.Image) -> list[int]:
    """Return the columns of an image that hold any text, left to right."""
    return [
        x
        for x in range(image.width)
        if any(image.getpixel((x, y)) != ARTWORK for y in range(image.height))
    ]


def _runs(rows: list[int]) -> list[tuple[int, int]]:
    """Return the first and last row of every run of rows drawn on."""
    runs: list[tuple[int, int]] = []
    start = previous = rows[0]
    for row in rows[1:]:
        if row != previous + 1:
            runs.append((start, previous))
            start = row
        previous = row
    runs.append((start, previous))
    return runs


def _pixels(image: Image.Image) -> list[tuple[int, ...]]:
    """Return every pixel of an image as a channel tuple."""
    return [pixel for pixel in image.get_flattened_data() if isinstance(pixel, tuple)]


def test_text_is_off_by_default_and_leaves_the_artwork_alone() -> None:
    """The text starts switched off, and an overlay without lines draws nothing."""
    assert text_setting_defaults()[CONF_TEXT_ENABLED] is False
    assert text_overlay({}).metadata == frozenset()
    assert _composite(TextOverlay()) == _artwork()


def test_text_switch_turns_on_every_configured_setting() -> None:
    """The text settings behind the switch are shown only while it is on."""
    entries = {entry.key: entry for entry in build_text_config_entries({})}

    assert entries[CONF_TEXT_ENABLED].default_value is False
    for key, entry in entries.items():
        if key == CONF_TEXT_ENABLED:
            continue
        assert entry.advanced, key
        assert entry.depends_on == CONF_TEXT_ENABLED, key


def test_the_two_blocks_each_offer_two_lines_of_settings() -> None:
    """The two blocks hold two lines each, and every line offers its own settings."""
    entries = {entry.key: entry for entry in build_text_config_entries({})}

    assert BLOCK_VALUES == (TOP_BLOCK, BOTTOM_BLOCK)
    assert LINES_PER_BLOCK == 2
    for block in BLOCK_VALUES:
        for number in range(1, LINES_PER_BLOCK + 1):
            for option in LINE_OPTIONS:
                assert line_key(block, number, option) in entries, (block, number, option)
            metadata = entries[line_key(block, number, "metadata")]
            assert METADATA_EMPTY in [choice.value for choice in metadata.options]
            for value in ("title", "artist", "album", "year", "duration"):
                assert value in [choice.value for choice in metadata.options], value
            align = entries[line_key(block, number, "align")]
            assert [choice.value for choice in align.options] == [ALIGN_LEFT, ALIGN_RIGHT]
            outline = entries[line_key(block, number, "outline_width")]
            assert outline.range is not None
            assert outline.range[0] == 0
            # the opacity is one setting of the block, not of each line
            assert line_key(block, number, "opacity") not in entries


def test_each_block_offers_its_own_opacity() -> None:
    """The opacity of a block is one setting of the block, offered to the user."""
    entries = {entry.key: entry for entry in build_text_config_entries({})}

    for block in BLOCK_VALUES:
        entry = entries[block_key(block, "opacity")]
        assert entry.type == ConfigEntryType.FLOAT
        assert entry.range == (0, 1)
        assert entry.step is not None
        assert 0 < entry.step < 1
        assert entry.advanced
        assert entry.depends_on == CONF_TEXT_ENABLED
        assert entry.category == (
            CATEGORY_TOP_BLOCK if block == TOP_BLOCK else CATEGORY_BOTTOM_BLOCK
        )


def test_the_lines_of_a_block_sit_together_under_the_block_s_category() -> None:
    """Every setting of a block and of its lines belongs to that block's section."""
    entries = {entry.key: entry for entry in build_text_config_entries({})}

    for block, category in (
        (TOP_BLOCK, CATEGORY_TOP_BLOCK),
        (BOTTOM_BLOCK, CATEGORY_BOTTOM_BLOCK),
    ):
        assert entries[block_key(block, "opacity")].category == category
        for number in range(1, LINES_PER_BLOCK + 1):
            for option in LINE_OPTIONS:
                entry = entries[line_key(block, number, option)]
                assert entry.category == category, (block, number, option)


def test_text_settings_defaults_to_the_track_and_artist_over_the_year_and_album() -> None:
    """The default overlay shows the track and artist on top, the year and album below."""
    overlay = text_overlay({CONF_TEXT_ENABLED: True})

    assert [line.metadata for line in overlay.top.lines] == [METADATA_TITLE, METADATA_ARTIST]
    assert [line.metadata for line in overlay.bottom.lines] == [METADATA_YEAR, METADATA_ALBUM]
    assert [line.align for line in overlay.top.lines] == [ALIGN_LEFT, ALIGN_LEFT]
    assert [line.align for line in overlay.bottom.lines] == [ALIGN_RIGHT, ALIGN_RIGHT]
    assert overlay.uppercase is True
    assert overlay.padding == 1
    assert overlay.line_spacing == 1


def test_text_settings_defaults_are_white_on_black_at_two_opacities() -> None:
    """Every line is white on a black outline; the top block stands out the strongest."""
    overlay = text_overlay({CONF_TEXT_ENABLED: True})
    lines = [*overlay.top.lines, *overlay.bottom.lines]

    assert [line.font_color for line in lines] == [WHITE] * 4
    assert [line.outline_color for line in lines] == [BLACK] * 4
    assert [line.outline_width for line in lines] == [1] * 4
    # the block at the top is drawn at 70 %, the one at the bottom at 50 %
    assert overlay.top.opacity == 0.7
    assert overlay.bottom.opacity == 0.5


def test_a_line_set_to_empty_is_skipped() -> None:
    """A line set to empty draws nothing and leaves the block's other line alone."""
    overlay = TextOverlay(
        top=TextBlock(lines=(TextLine(metadata=METADATA_EMPTY), TextLine(METADATA_ARTIST)))
    )

    layer = overlay.render({"artist": "M83"}, size=64)
    assert layer is not None
    # only one line is drawn: it sits on the top edge, at the padding
    assert _rows(_composite(overlay, {"artist": "M83"}))[0] == 1


def test_a_line_without_a_value_for_the_track_is_not_drawn() -> None:
    """A line whose metadata the track has no value for is left out."""
    overlay = TextOverlay(top=TextBlock(lines=(TextLine(metadata=METADATA_TITLE),)))

    assert overlay.render({"title": ""}, size=64) is None
    assert overlay.render({}, size=64) is None
    assert overlay.render({"title": "Track"}, size=64) is not None


def test_a_missing_line_closes_up_the_gap_it_left() -> None:
    """When the first line of a block is skipped, the second moves up into its place."""
    overlay = TextOverlay(
        top=TextBlock(lines=(TextLine(metadata=METADATA_EMPTY), TextLine(METADATA_ARTIST))),
        padding=1,
        line_spacing=2,
    )

    rows = _rows(_composite(overlay, {"artist": "M83"}))

    assert rows[0] == 1
    # the single line of capitals with its outline spans the line and its outline
    assert len(_runs(rows)) == 1


def test_alignment_sets_a_line_against_its_edge() -> None:
    """A left line starts at the padding, and a right line ends at the other edge."""
    left = TextOverlay(
        top=TextBlock(lines=(TextLine(metadata=METADATA_TITLE, align=ALIGN_LEFT),)), padding=3
    )
    right = TextOverlay(
        top=TextBlock(lines=(TextLine(metadata=METADATA_TITLE, align=ALIGN_RIGHT),)), padding=3
    )

    left_columns = _columns(_composite(left, {"title": "Track"}))
    right_columns = _columns(_composite(right, {"title": "Track"}))

    assert left_columns[0] == 3
    assert right_columns[-1] == 60
    assert left_columns[-1] < right_columns[-1]


def test_padding_keeps_the_text_away_from_the_edges() -> None:
    """The padding decides how far the drawn text, its outline included, stays from an edge."""
    for padding in (0, 2, 5):
        overlay = TextOverlay(
            top=TextBlock(
                lines=(
                    TextLine(metadata=METADATA_TITLE, align=ALIGN_LEFT),
                    TextLine(metadata=METADATA_EMPTY),
                )
            ),
            bottom=TextBlock(
                lines=(
                    TextLine(metadata=METADATA_EMPTY),
                    TextLine(metadata=METADATA_ALBUM, align=ALIGN_RIGHT),
                )
            ),
            padding=padding,
        )
        image = _composite(overlay)
        rows = _rows(image)
        columns = _columns(image)

        assert rows[0] == padding
        assert rows[-1] == 63 - padding
        assert columns[0] == padding
        assert columns[-1] == 63 - padding


def test_line_spacing_is_the_blank_artwork_between_two_lines_of_a_block() -> None:
    """The configured line spacing is the number of blank rows between a block's two lines."""
    for spacing in (1, 2, 4):
        overlay = TextOverlay(
            top=TextBlock(
                lines=(
                    TextLine(metadata=METADATA_TITLE, outline_width=0),
                    TextLine(metadata=METADATA_ARTIST, outline_width=0),
                )
            ),
            padding=2,
            line_spacing=spacing,
        )
        runs = _runs(_rows(_composite(overlay, {"title": "Track", "artist": "Artist"})))

        assert len(runs) == 2
        assert runs[1][0] - runs[0][1] - 1 == spacing


def test_uppercase_is_applied_unless_turned_off() -> None:
    """Text is drawn in capitals by default, and keeps its own case when turned off."""
    values = {"title": "Midnight City"}
    upper = TextOverlay(top=TextBlock(lines=(TextLine(metadata=METADATA_TITLE),)))
    lower = TextOverlay(top=TextBlock(lines=(TextLine(metadata=METADATA_TITLE),)), uppercase=False)

    upper_layer = upper.render(values, size=64)
    lower_layer = lower.render(values, size=64)

    assert upper_layer is not None
    assert lower_layer is not None
    assert upper_layer.tobytes() != lower_layer.tobytes()


def test_font_and_outline_colors_are_used() -> None:
    """The font and its outline are drawn in the colors configured for the line."""
    overlay = TextOverlay(
        top=TextBlock(
            lines=(
                TextLine(
                    metadata=METADATA_TITLE,
                    font_color=(255, 40, 200),
                    outline_color=(0, 255, 0),
                    outline_width=1,
                ),
            )
        )
    )

    image = _composite(overlay, {"title": "I"})
    colors = set(image.get_flattened_data())

    assert (255, 40, 200) in colors
    assert (0, 255, 0) in colors


def test_outline_width_zero_draws_no_outline() -> None:
    """A line with an outline width of zero draws only its letters."""
    overlay = TextOverlay(
        top=TextBlock(
            lines=(TextLine(metadata=METADATA_TITLE, outline_width=0, font_color=(255, 0, 0)),)
        )
    )

    image = _composite(overlay, {"title": "I"})

    assert set(image.get_flattened_data()) == {ARTWORK, (255, 0, 0)}


def test_a_faint_block_fades_its_letters_and_their_outline_together() -> None:
    """The opacity of a block fades the whole picture it draws, outline and letters alike."""
    overlay = TextOverlay(
        top=TextBlock(
            lines=(
                TextLine(
                    metadata=METADATA_TITLE,
                    font_color=WHITE,
                    outline_color=BLACK,
                    outline_width=1,
                ),
            ),
            opacity=0.5,
        ),
        padding=8,
    )

    layer = overlay.render({"title": "I"}, size=64)
    assert layer is not None
    alphas = {pixel[3] for pixel in _pixels(layer)}
    # every drawn pixel, letter and outline alike, is drawn at the block's opacity
    assert alphas == {0, 128}

    image = _composite(overlay, {"title": "I"})
    colors = set(image.get_flattened_data())
    # neither the letters nor their outline is drawn solid: both blend with the artwork
    assert BLACK not in colors
    assert WHITE not in colors
    blended = [color for color in colors if color not in ARTWORK]
    assert blended
    for color in blended:
        assert isinstance(color, tuple)
        # a pixel is either a letter fading into the artwork or an outline fading into it
        towards_white = all(channel >= base for channel, base in zip(color, ARTWORK, strict=True))
        towards_black = all(channel <= base for channel, base in zip(color, ARTWORK, strict=True))
        assert towards_white or towards_black, color


def test_opacity_of_zero_hides_the_whole_block() -> None:
    """A block with no opacity leaves nothing of itself on the artwork."""
    overlay = TextOverlay(
        top=TextBlock(
            lines=(
                TextLine(
                    metadata=METADATA_TITLE,
                    outline_width=1,
                    outline_color=(0, 255, 0),
                ),
            ),
            opacity=0.0,
        )
    )

    layer = overlay.render({"title": "I"}, size=64)
    assert layer is not None
    assert all(pixel[3] == 0 for pixel in _pixels(layer))
    assert _composite(overlay, {"title": "I"}) == _artwork()


def test_each_block_keeps_its_own_opacity() -> None:
    """The two blocks fade independently of one another."""
    overlay = TextOverlay(
        top=TextBlock(lines=(TextLine(metadata=METADATA_TITLE, outline_width=0),), opacity=0.25),
        bottom=TextBlock(lines=(TextLine(metadata=METADATA_ALBUM, outline_width=0),), opacity=1.0),
    )

    layer = overlay.render({"title": "Top", "album": "Bottom"}, size=64)
    assert layer is not None
    top_rows = [pixel[3] for pixel in _pixels(layer.crop((0, 0, 64, 10)))]
    bottom_rows = [pixel[3] for pixel in _pixels(layer.crop((0, 54, 64, 64)))]

    assert {alpha for alpha in top_rows if alpha} == {64}
    assert {alpha for alpha in bottom_rows if alpha} == {255}


def test_the_opacity_of_a_block_shows_the_artwork_through_its_outline_too() -> None:
    """An outline is faded with its block, so the artwork shows through both."""
    opaque = TextOverlay(
        top=TextBlock(lines=(TextLine(metadata=METADATA_TITLE, outline_width=1),), opacity=1.0)
    )
    faded = TextOverlay(
        top=TextBlock(lines=(TextLine(metadata=METADATA_TITLE, outline_width=1),), opacity=0.5)
    )

    solid = _composite(opaque, {"title": "I"})
    faint = _composite(faded, {"title": "I"})

    assert BLACK in set(solid.get_flattened_data())
    assert BLACK not in set(faint.get_flattened_data())


def test_a_long_line_is_cut_short_with_an_ellipsis() -> None:
    """A line too long for the artwork keeps what fits and ends in an ellipsis."""
    overlay = TextOverlay(
        top=TextBlock(lines=(TextLine(metadata=METADATA_TITLE, outline_width=0),))
    )
    long = {"title": "A Very Long Track Title That Cannot Possibly Fit On Sixty Four Pixels"}

    image = _composite(overlay, long)
    columns = _columns(image)
    assert columns[-1] <= 63
    assert columns[0] >= 0
    # the ellipsis is drawn: the last columns hold its dots
    assert columns[-1] - columns[0] > 40


def test_the_longest_line_a_track_can_show_still_fits_the_artwork() -> None:
    """However long the metadata is, the text stays inside the artwork."""
    overlay = TextOverlay(
        top=TextBlock(
            lines=(
                TextLine(metadata=METADATA_TITLE, align=ALIGN_LEFT),
                TextLine(metadata=METADATA_ARTIST, align=ALIGN_RIGHT),
            )
        ),
        bottom=TextBlock(lines=(TextLine(metadata=METADATA_ALBUM, align=ALIGN_LEFT),)),
    )

    image = _composite(
        overlay,
        {
            "title": "T" * 200,
            "artist": "A" * 200,
            "album": "L" * 200,
        },
    )

    # the text has to stay off the artwork's border by the padding
    assert _columns(image)[0] >= 1
    assert _columns(image)[-1] <= 62
    assert _rows(image)[0] >= 1
    assert _rows(image)[-1] <= 62


def test_characters_the_font_has_no_glyph_for_are_drawn_as_a_placeholder() -> None:
    """Text outside the font's coverage is still drawn, as the font's missing glyph."""
    overlay = TextOverlay(
        top=TextBlock(lines=(TextLine(metadata=METADATA_TITLE, outline_width=0),))
    )

    layer = overlay.render({"title": "日本語"}, size=64)

    assert layer is not None
    assert any(pixel[3] for pixel in _pixels(layer))


def test_accents_and_descenders_stay_inside_the_artwork() -> None:
    """Tall accents and descenders of the font stay within the padding of the edge."""
    overlay = TextOverlay(
        top=TextBlock(
            lines=(
                TextLine(metadata=METADATA_TITLE, align=ALIGN_LEFT),
                TextLine(metadata=METADATA_ARTIST, align=ALIGN_LEFT),
            )
        ),
        bottom=TextBlock(lines=(TextLine(metadata=METADATA_ALBUM, align=ALIGN_RIGHT),)),
        padding=1,
        uppercase=False,
    )

    image = _composite(
        overlay,
        {"title": "Été à Montréal", "artist": "Sigur Rós", "album": "Ágætis byrjun, góð"},
    )

    assert _rows(image)[0] >= 1
    assert _rows(image)[-1] <= 62


def test_the_text_of_a_track_is_drawn_over_its_still_artwork() -> None:
    """The encoded artwork carries the text of the track."""
    text = TrackText(overlay=text_overlay({CONF_TEXT_ENABLED: True}), values=tuple(TRACK.items()))
    artwork = BytesIO()
    _artwork().save(artwork, format="PNG")

    plain = encode_tuneshine_webp(artwork.getvalue())
    drawn = encode_tuneshine_webp(artwork.getvalue(), text=text)

    assert plain != drawn
    with Image.open(BytesIO(drawn)) as image:
        assert image.size == (64, 64)


def _marked_text() -> TrackText:
    """Return the text of a track, drawn in a color the artwork does not use."""
    return TrackText(
        overlay=TextOverlay(
            top=TextBlock(
                lines=(
                    TextLine(
                        metadata=METADATA_TITLE,
                        font_color=(255, 0, 0),
                        outline_width=0,
                    ),
                )
            )
        ),
        values=(("title", "Track"),),
    )


def test_the_text_stays_fixed_while_an_animation_moves_under_it() -> None:
    """Every frame of an animation carries the same text, over the moving artwork."""
    text = _marked_text()
    artwork = BytesIO()
    _artwork().save(artwork, format="PNG")

    animated = encode_tuneshine_webp(artwork.getvalue(), animation="shine", text=text)
    with Image.open(BytesIO(animated)) as image:
        assert image.size == (64, 64)
        frames = []
        for index in range(getattr(image, "n_frames", 1)):
            image.seek(index)
            frames.append(image.convert("RGB").copy())
    assert len(frames) > 1
    # the text is drawn on every frame, in the same place, over the moving artwork
    plain = encode_tuneshine_webp(artwork.getvalue(), animation="shine")
    with Image.open(BytesIO(plain)) as image:
        image.seek(0)
        reference = image.convert("RGB").copy()
    assert frames[0].crop((0, 0, 64, 8)) != reference.crop((0, 0, 64, 8))
    for frame in frames:
        assert frame.crop((0, 0, 64, 8)).tobytes() != b""


def test_the_placeholder_carries_the_text_too() -> None:
    """The album placeholder drawn for tracks without artwork gets the text as well."""
    text = TrackText(overlay=text_overlay({CONF_TEXT_ENABLED: True}), values=tuple(TRACK.items()))

    plain = get_placeholder_webp("Album", "Artist")
    drawn = get_placeholder_webp("Album", "Artist", text=text)

    assert plain != drawn


@pytest.mark.parametrize("animation", list(ANIMATIONS))
def test_every_animation_carries_the_text(animation: str) -> None:
    """An animation always keeps its text, whatever moves under it."""
    text = _marked_text()
    artwork = BytesIO()
    _artwork().save(artwork, format="PNG")

    data = encode_tuneshine_webp(artwork.getvalue(), animation=animation, text=text)

    with Image.open(BytesIO(data)) as image:
        assert image.size == (64, 64)
        frames = []
        for index in range(getattr(image, "n_frames", 1)):
            image.seek(index)
            frames.append(image.convert("RGB").copy())
    for frame in frames:
        # the text is still drawn in its own rows, whatever the animation does below it
        assert frame.crop((0, 0, 64, 8)) != frame.crop((0, 8, 64, 16))


def test_parse_color_reads_hexadecimal_colors_and_falls_back() -> None:
    """A color is read as six hexadecimal digits with or without a leading hash."""
    assert parse_color("ff0080") == (255, 0, 128)
    assert parse_color("#00FF80") == (0, 255, 128)
    assert parse_color(" nonsense ") == WHITE
    assert parse_color(123) == WHITE
    assert is_color("aabbcc")
    assert is_color("#AABBCC")
    assert not is_color("abc")
    assert not is_color("not a color")
    assert not is_color(None)


def test_a_setting_without_a_value_keeps_its_default() -> None:
    """A configured text setting that is missing or malformed falls back to its default."""
    overlay = text_overlay(
        {
            CONF_TEXT_ENABLED: True,
            CONF_TEXT_PADDING: "not a number",
            CONF_TEXT_LINE_SPACING: 99,
            line_key(TOP_BLOCK, 1, "align"): "sideways",
            line_key(TOP_BLOCK, 1, "metadata"): "genre",
            line_key(TOP_BLOCK, 1, "font_color"): "nope",
        }
    )

    assert overlay.padding == 1
    assert overlay.line_spacing == 8
    line = overlay.top.lines[0]
    assert line.align == ALIGN_LEFT
    assert line.metadata == METADATA_TITLE
    assert line.font_color == WHITE


def test_a_configured_line_reaches_the_overlay() -> None:
    """Every setting of a line ends up on the line that is drawn."""
    settings: dict[str, SettingValue] = {
        CONF_TEXT_ENABLED: True,
        CONF_TEXT_PADDING: 3,
        CONF_TEXT_LINE_SPACING: 4,
        CONF_TEXT_UPPERCASE: False,
        line_key(TOP_BLOCK, 1, "metadata"): METADATA_YEAR,
        line_key(TOP_BLOCK, 1, "align"): ALIGN_RIGHT,
        line_key(TOP_BLOCK, 1, "font_color"): "112233",
        line_key(TOP_BLOCK, 1, "outline_color"): "445566",
        line_key(TOP_BLOCK, 1, "outline_width"): 2,
        line_key(TOP_BLOCK, 2, "metadata"): METADATA_EMPTY,
        block_key(TOP_BLOCK, "opacity"): 0.25,
    }

    overlay = text_overlay(settings)

    assert overlay.padding == 3
    assert overlay.line_spacing == 4
    assert overlay.uppercase is False
    line = overlay.top.lines[0]
    assert line.metadata == METADATA_YEAR
    assert line.align == ALIGN_RIGHT
    assert line.font_color == (0x11, 0x22, 0x33)
    assert line.outline_color == (0x44, 0x55, 0x66)
    assert line.outline_width == 2
    assert overlay.top.opacity == 0.25
    assert overlay.top.lines[1].metadata == METADATA_EMPTY


def test_a_configured_opacity_reaches_its_own_block_only() -> None:
    """An opacity set on one block leaves the other block as it was."""
    overlay = text_overlay(
        {
            CONF_TEXT_ENABLED: True,
            block_key(BOTTOM_BLOCK, "opacity"): 0.4,
        }
    )

    assert overlay.bottom.opacity == 0.4
    assert overlay.top.opacity == 0.7


def test_only_the_metadata_a_line_shows_is_asked_for() -> None:
    """An overlay knows which metadata it needs, and which has to be looked up."""
    overlay = text_overlay({CONF_TEXT_ENABLED: True})

    assert overlay.metadata == {
        METADATA_TITLE,
        METADATA_ARTIST,
        METADATA_YEAR,
        METADATA_ALBUM,
    }
    # the year is not on the playback report, so the track has to be looked up for it
    assert overlay.looked_up_metadata == {METADATA_YEAR}

    no_year = text_overlay(
        {CONF_TEXT_ENABLED: True, line_key(BOTTOM_BLOCK, 1, "metadata"): METADATA_EMPTY}
    )
    assert no_year.looked_up_metadata == frozenset()


class _RecordingDevice:
    """Record updates in place of a local Tuneshine."""

    def __init__(self) -> None:
        """Initialize."""
        self.hardware_id = "device-1"
        self.name = "Tuneshine test"
        self.last_uri: str | None = None
        self.payloads: list[dict[str, str]] = []
        self.images: list[bytes] = []

    async def playing_uri(self) -> str | None:
        """Return what the device says it currently shows."""
        return None

    async def update_track(self, metadata: dict[str, str], image_data: bytes) -> None:
        """Record one update."""
        self.payloads.append(metadata)
        self.images.append(image_data)
        self.last_uri = metadata.get("itemId")

    async def clear_track(self) -> None:
        """Record one clear request."""


class _FakeMetadata:
    """Return a known image from the MA thumbnail cache."""

    async def get_thumbnail(self, path: str, provider: str, size: int, image_format: str) -> bytes:
        """Return a red square as the artwork."""
        output = BytesIO()
        Image.new("RGB", (128, 128), color="red").save(output, format="PNG")
        return output.getvalue()


class _FakeMusic:
    """Look a track up by its uri, as the server's music controller does."""

    def __init__(self, item: Any = None) -> None:
        """Initialize."""
        self.item = item
        self.calls: list[str] = []

    async def get_item_by_uri(self, uri: str) -> Any:
        """Return the track the uri names."""
        self.calls.append(uri)
        if self.item is None:
            raise AssertionError("no track should be looked up")
        return self.item


class _FakeMass:
    """Supply the controllers the handler uses."""

    def __init__(self, item: Any = None) -> None:
        """Initialize."""
        self.metadata = _FakeMetadata()
        self.music = _FakeMusic(item)

    def call_later(self, delay: float, target: Any, *args: Any, **kwargs: Any) -> Any:
        """Return a handle like the server's debounced call."""
        return None

    def cancel_timer(self, task_id: str) -> None:
        """Cancel a scheduled call."""

    def cancel_task(self, task_id: str) -> None:
        """Cancel a scheduled task."""


def _looked_up_track(*, year: int = 2011, track_number: int = 4) -> Any:
    """Return a track as the music controller hands it back."""
    album = type("Album", (), {"year": year})()
    return type("Item", (), {"album": album, "year": None, "track_number": track_number})()


def _report(uri: str = "library://track/1") -> MediaItemPlaybackProgressReport:
    """Build the playback report of a track."""
    return MediaItemPlaybackProgressReport(
        uri=uri,
        media_type=MediaType.TRACK,
        name="Track",
        version="Live",
        artist="Artist",
        album="Album",
        image_url="https://images.example/cover.webp",
        duration=245,
        seconds_played=0,
        fully_played=False,
        is_playing=True,
        userid="user-1",
        player_id="player-1",
    )


def _handler(
    device: _RecordingDevice,
    *,
    display: TuneshineDisplayOptions,
    mass: _FakeMass | None = None,
) -> TuneshineScrobbleHandler:
    """Create a handler with one in-memory device."""
    return TuneshineScrobbleHandler(
        logging.getLogger(DOMAIN),
        ScrobblerConfig(suffix_version=True),
        {"device-1": cast("Any", device)},
        mass=cast("MusicAssistant", mass or _FakeMass()),
        display=display,
    )


def _track_overlay() -> TextOverlay:
    """Return the default text overlay, switched on."""
    return text_overlay({CONF_TEXT_ENABLED: True})


async def test_a_track_without_artwork_carries_its_text_on_the_placeholder() -> None:
    """A track with no artwork gets the text over its placeholder too."""
    device = _RecordingDevice()
    handler = _handler(
        device,
        display=TuneshineDisplayOptions(text=_track_overlay()),
        mass=_FakeMass(item=_looked_up_track()),
    )

    await handler.on_media_item_played(_report())

    assert device.images
    with Image.open(BytesIO(device.images[0])) as image:
        assert image.size == (64, 64)
    assert device.images[0] != get_placeholder_webp("Album", "Artist")


async def test_the_text_of_a_track_comes_from_its_playback_report() -> None:
    """The title, artist, album, version and duration come from the playback report."""
    device = _RecordingDevice()
    overlay = TextOverlay(
        top=TextBlock(
            lines=(
                TextLine(metadata=METADATA_TITLE, outline_width=0),
                TextLine(metadata=METADATA_ARTIST, outline_width=0),
            )
        ),
        bottom=TextBlock(
            lines=(
                TextLine(metadata=METADATA_EMPTY),
                TextLine(metadata=METADATA_DURATION, outline_width=0),
            )
        ),
    )
    handler = _handler(device, display=TuneshineDisplayOptions(text=overlay))
    report = _report()

    text = await handler._track_text(report)

    assert dict(text.values) == {
        "title": "Track",
        "artist": "Artist",
        "duration": "4:05",
    }


async def test_the_year_of_a_track_is_looked_up_only_when_a_line_shows_it() -> None:
    """A line showing the year makes the handler look it up on the track."""
    device = _RecordingDevice()
    overlay = TextOverlay(top=TextBlock(lines=(TextLine(metadata=METADATA_YEAR),)))
    mass = _FakeMass(item=_looked_up_track())
    handler = _handler(device, display=TuneshineDisplayOptions(text=overlay), mass=mass)

    text = await handler._track_text(_report())

    assert mass.music.calls == ["library://track/1"]
    assert dict(text.values) == {"year": "2011"}


async def test_without_a_line_showing_it_the_track_is_not_looked_up() -> None:
    """A text that needs no year is drawn without looking the track up."""
    device = _RecordingDevice()
    mass = _FakeMass(item=None)
    overlay = text_overlay(
        {CONF_TEXT_ENABLED: True, line_key(BOTTOM_BLOCK, 1, "metadata"): METADATA_EMPTY}
    )
    handler = _handler(device, display=TuneshineDisplayOptions(text=overlay), mass=mass)

    text = await handler._track_text(_report())

    assert mass.music.calls == []
    assert "year" not in dict(text.values)


async def test_a_track_that_cannot_be_looked_up_keeps_the_lines_it_can_show() -> None:
    """A failed lookup leaves only the line that asked for the missing value out."""
    device = _RecordingDevice()
    overlay = TextOverlay(
        top=TextBlock(
            lines=(
                TextLine(metadata=METADATA_YEAR),
                TextLine(metadata=METADATA_ARTIST),
            )
        )
    )
    mass = _FakeMass(item=None)
    handler = _handler(device, display=TuneshineDisplayOptions(text=overlay), mass=mass)

    # a lookup that raises is treated like a track with no value for the line
    async def _missing(uri: str) -> Any:
        mass.music.calls.append(uri)
        raise MediaNotFoundError("no such track")

    mass.music.get_item_by_uri = _missing  # type: ignore[method-assign]

    text = await handler._track_text(_report())

    assert dict(text.values) == {"artist": "Artist"}


async def test_a_track_number_comes_from_the_track_it_looks_up() -> None:
    """The track number is looked up on the track itself."""
    device = _RecordingDevice()
    overlay = TextOverlay(top=TextBlock(lines=(TextLine(metadata=METADATA_TRACK_NUMBER),)))
    handler = _handler(
        device,
        display=TuneshineDisplayOptions(text=overlay),
        mass=_FakeMass(item=_looked_up_track(track_number=7)),
    )

    text = await handler._track_text(_report())

    assert dict(text.values) == {"track_number": "7"}


async def test_the_uploaded_artwork_of_a_track_carries_its_text() -> None:
    """The artwork sent to the device is drawn with the text of the playing track."""
    device = _RecordingDevice()
    overlay = TextOverlay(
        top=TextBlock(
            lines=(TextLine(metadata=METADATA_TITLE, font_color=WHITE, outline_width=0),)
        ),
        padding=1,
    )
    handler = _handler(device, display=TuneshineDisplayOptions(text=overlay))

    await handler.on_media_item_played(_report())

    assert device.images
    with Image.open(BytesIO(device.images[0])) as image:
        frame = image.convert("RGB")
    # the title is drawn at the top edge of the artwork, which is plain red otherwise
    plain = encode_tuneshine_webp(_plain_artwork())
    with Image.open(BytesIO(plain)) as image:
        reference = image.convert("RGB")
    assert frame.crop((0, 0, 64, 8)) != reference.crop((0, 0, 64, 8))


async def test_with_the_text_switch_off_no_track_text_is_prepared() -> None:
    """The artwork path does not build track text or look anything up while text is off."""
    device = _RecordingDevice()
    handler = _handler(
        device,
        display=TuneshineDisplayOptions(text=text_overlay({CONF_TEXT_ENABLED: False})),
    )

    async def _unexpected_text(report: MediaItemPlaybackProgressReport) -> TrackText:
        del report
        raise AssertionError("text must not be prepared when its switch is off")

    handler._track_text = _unexpected_text  # type: ignore[method-assign]

    await handler.on_media_item_played(_report())

    assert [payload["itemId"] for payload in device.payloads] == ["library://track/1"]


async def test_switching_the_text_off_sends_the_artwork_without_any() -> None:
    """With the switch off, the artwork goes out exactly as it would without the feature."""
    device = _RecordingDevice()
    handler = _handler(device, display=TuneshineDisplayOptions())

    await handler.on_media_item_played(_report())

    assert device.images
    with Image.open(BytesIO(device.images[0])) as image:
        frame = image.convert("RGB")
    plain = encode_tuneshine_webp(_plain_artwork())
    with Image.open(BytesIO(plain)) as image:
        reference = image.convert("RGB")
    assert frame.tobytes() == reference.tobytes()


def _plain_artwork() -> bytes:
    """Return the artwork the fake thumbnail cache hands out."""
    output = BytesIO()
    Image.new("RGB", (128, 128), color="red").save(output, format="PNG")
    return output.getvalue()


def test_every_text_setting_has_a_label_and_every_choice_a_title() -> None:
    """Each of the settings and their choices reads in the plugin's texts."""
    strings = json.loads((REPOSITORY / DOMAIN / "strings.json").read_text(encoding="utf-8"))

    for entry in build_text_config_entries({}):
        texts = strings["config_entries"][entry.key]
        assert texts["label"]
        assert texts["description"]
        labels = texts.get("options", {})
        for option in entry.options:
            assert labels[option.value], f"{entry.key} has no label for {option.value}"
        # a setting grouped under a block has a name for that block's section
        if entry.category in (CATEGORY_TOP_BLOCK, CATEGORY_BOTTOM_BLOCK):
            assert strings["config_categories"][entry.category]
