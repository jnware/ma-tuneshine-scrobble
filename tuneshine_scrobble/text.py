"""
Text drawn over the artwork sent to a Tuneshine display.

The text is set in Tiny5, a free five-pixel bitmap font that ships with the plugin: every
letter is a set of whole pixels with no anti-aliasing, so it stays crisp on an artwork that
is only 64 pixels square, where a smoothed edge would only blur into the picture.

The artwork carries two blocks of text: one at the top and one at the bottom. Each block
holds up to two lines, and every line picks the metadata it shows, its alignment, its font
color and its own outline. A line left empty, or whose metadata the playing track has no
value for, is simply not drawn, and the lines that remain close up the gap it left. A block
is drawn as one picture, its letters and their outlines together, and its opacity fades
that whole picture into the artwork.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import pairwise
from pathlib import Path
from typing import Final

from PIL import Image

RGBColor = tuple[int, int, int]

# A color is written as six hexadecimal digits, with or without a leading hash.
_HEX_COLOR: Final[re.Pattern[str]] = re.compile(r"#?([0-9a-fA-F]{6})")
WHITE: Final[RGBColor] = (255, 255, 255)
BLACK: Final[RGBColor] = (0, 0, 0)

# What a line can show. The empty choice skips the line, and a line whose metadata the
# playing track has no value for is skipped as well.
METADATA_EMPTY: Final[str] = "empty"
METADATA_TITLE: Final[str] = "title"
METADATA_ARTIST: Final[str] = "artist"
METADATA_ALBUM: Final[str] = "album"
METADATA_ALBUM_ARTIST: Final[str] = "album_artist"
METADATA_YEAR: Final[str] = "year"
METADATA_VERSION: Final[str] = "version"
METADATA_TRACK_NUMBER: Final[str] = "track_number"
METADATA_DURATION: Final[str] = "duration"
# the metadata choices in the order they are offered
METADATA_VALUES: Final[tuple[str, ...]] = (
    METADATA_EMPTY,
    METADATA_TITLE,
    METADATA_ARTIST,
    METADATA_ALBUM,
    METADATA_ALBUM_ARTIST,
    METADATA_YEAR,
    METADATA_VERSION,
    METADATA_TRACK_NUMBER,
    METADATA_DURATION,
)
# The metadata a playback report does not carry, which is looked up on the track itself. A
# track that cannot be looked up, or has no such value, simply leaves the line out.
LOOKED_UP_METADATA: Final[frozenset[str]] = frozenset({METADATA_YEAR, METADATA_TRACK_NUMBER})

ALIGN_LEFT: Final[str] = "left"
ALIGN_RIGHT: Final[str] = "right"
ALIGN_VALUES: Final[tuple[str, ...]] = (ALIGN_LEFT, ALIGN_RIGHT)

# The two blocks of text the settings offer, in their order: the one on top of the artwork
# and the one on the bottom.
TOP_BLOCK: Final[str] = "top"
BOTTOM_BLOCK: Final[str] = "bottom"
BLOCK_VALUES: Final[tuple[str, ...]] = (TOP_BLOCK, BOTTOM_BLOCK)
# how many lines one block holds
LINES_PER_BLOCK: Final[int] = 2

# the font the plugin sets its text in, the character drawn for one the font has no glyph
# for, and the character a line that is cut short to fit the artwork ends in
_FONT_PATH: Final[Path] = Path(__file__).parent / "fonts" / "Tiny5.bdf"
_MISSING_GLYPH: Final[str] = "\ufffd"
_ELLIPSIS: Final[str] = "…"


@dataclass(frozen=True, slots=True)
class TextLine:
    """One line of text within a block: what it shows, and how it is drawn."""

    # the metadata the line shows, by its METADATA_ name; the empty choice skips the line
    metadata: str = METADATA_EMPTY
    # which edge of the artwork the line is set against
    align: str = ALIGN_LEFT
    font_color: RGBColor = WHITE
    outline_color: RGBColor = BLACK
    # how thick the outline around the letters is, in pixels; 0 draws none
    outline_width: int = 1


@dataclass(frozen=True, slots=True)
class TextBlock:
    """A block of text at the top or the bottom of the artwork: its lines, top to bottom."""

    # the lines of the block; a line that is not given is never drawn
    lines: tuple[TextLine, ...] = ()
    # how much of the artwork shows through the block, from 0 (nothing) to 1 (solid); the
    # block's letters and their outlines fade together, as one picture
    opacity: float = 1.0


@dataclass(frozen=True, slots=True)
class TextOverlay:
    """How the text of a track is drawn over its artwork."""

    # the block of text at the top of the artwork, and the one at the bottom
    top: TextBlock = field(default_factory=TextBlock)
    bottom: TextBlock = field(default_factory=TextBlock)
    # how far the drawn text, its outline included, stays from the edge of the artwork
    padding: int = 1
    # the blank room left between the two lines of one block, in pixels
    line_spacing: int = 1
    # whether every line is drawn in capitals
    uppercase: bool = True

    @property
    def metadata(self) -> frozenset[str]:
        """Return the metadata the drawn lines ask for."""
        return frozenset(
            line.metadata
            for block in (self.top, self.bottom)
            for line in block.lines
            if line.metadata != METADATA_EMPTY
        )

    @property
    def looked_up_metadata(self) -> frozenset[str]:
        """Return the metadata that has to be looked up on the track itself."""
        return self.metadata & LOOKED_UP_METADATA

    def render(self, values: Mapping[str, str], *, size: int) -> Image.Image | None:
        """
        Draw the lines of one track as a transparent layer the size of the artwork.

        Each block is drawn as one picture, its outline under its letters, and that whole
        picture is laid over the artwork at the block's opacity. Fading a block therefore
        fades its letters and their outlines together, as one. A line that is empty, or
        whose metadata this track has no value for, is left out, and the lines that remain
        close up the gap it left.

        :param values: The metadata of the track, by the name a line selects.
        :param size: The width and height of the square artwork, in pixels.
        :returns: The text as a transparent layer, or None when no line of it is drawn.
        """
        layer: Image.Image | None = None
        for block, at_top in ((self.top, True), (self.bottom, False)):
            lines = self._block_lines(block, values, size, at_top=at_top)
            if lines:
                picture = _block_picture(lines, block.opacity, size)
                layer = picture if layer is None else Image.alpha_composite(layer, picture)
        return layer

    def _block_lines(
        self, block: TextBlock, values: Mapping[str, str], size: int, *, at_top: bool
    ) -> list[tuple[_DrawnLine, TextLine]]:
        """
        Return the lines one block draws, moved onto the artwork.

        :param block: The block to draw.
        :param values: The metadata of the track, by the name a line selects.
        :param size: The width and height of the square artwork, in pixels.
        :param at_top: Whether this is the top block rather than the bottom one.
        """
        lines = [
            (drawn, line)
            for line in block.lines[:LINES_PER_BLOCK]
            if (drawn := self._line(line, values, size)) is not None
        ]
        if not lines:
            return []
        return _stack(lines, size, self.padding, self.line_spacing, at_top=at_top)

    def _line(self, line: TextLine, values: Mapping[str, str], size: int) -> _DrawnLine | None:
        """Return one line of text set as far as it fits the artwork, or None when skipped."""
        if line.metadata == METADATA_EMPTY:
            return None
        text = " ".join(values.get(line.metadata, "").split())
        if self.uppercase:
            text = text.upper()
        if not text:
            return None
        room = size - 2 * self.padding - 2 * line.outline_width
        text = _fit(text, room)
        return _draw_line(text) if text else None


@dataclass(frozen=True, slots=True)
class TrackText:
    """The text of one track: how it is drawn, and the metadata it is drawn from."""

    # how the lines are drawn
    overlay: TextOverlay = field(default_factory=TextOverlay)
    # the metadata of the track, by the name a line selects, as hashable key/value pairs so
    # that the placeholder cache tells tracks with different text apart
    values: tuple[tuple[str, str], ...] = ()

    @property
    def is_empty(self) -> bool:
        """Return whether the track draws no line of text at all."""
        return not self.overlay.metadata

    def layer(self, *, size: int) -> Image.Image | None:
        """
        Return the text as a transparent layer the size of the artwork, if any.

        :param size: The width and height of the square artwork, in pixels.
        """
        return self.overlay.render(dict(self.values), size=size)


@dataclass(frozen=True, slots=True)
class _DrawnLine:
    """A line of text drawn with its pen at x = 0 and its baseline at y = 0."""

    # the pixels of the letters
    points: tuple[tuple[int, int], ...]
    # the box those pixels cover: left, right, then top and bottom, which lie above and
    # below the baseline
    box: tuple[int, int, int, int]


def _stack(
    lines: Sequence[tuple[_DrawnLine, TextLine]],
    size: int,
    padding: int,
    line_spacing: int,
    *,
    at_top: bool,
) -> list[tuple[_DrawnLine, TextLine]]:
    """
    Return the lines of one block moved onto the artwork, their outlines included.

    The two lines are set one under the other, the blank artwork between the ink of one and
    the next the configured line spacing. Together they are then moved so that the
    outermost ink they draw, outlines included, sits the configured padding from the edge
    the block belongs to. Both blocks read from top to bottom, so a line that is left out
    closes up the gap it made.

    :param lines: The lines of the block, in the order they are drawn.
    :param size: The width and height of the square artwork, in pixels.
    :param padding: How far the ink of the block stays from the edge of the artwork.
    :param line_spacing: The blank room left between the two lines of the block, in pixels.
    :param at_top: Whether this is the top block rather than the bottom one.
    """
    # The baselines follow the ink of the lines, so the spacing is the blank artwork left
    # between the bottom of one line and the top of the next.
    baselines = [0]
    for (above, _), (below, _) in pairwise(lines):
        gap = above.box[3] + line_spacing + 1 - below.box[2]
        baselines.append(baselines[-1] + gap)
    tops = [
        baseline + drawn.box[2] - line.outline_width
        for baseline, (drawn, line) in zip(baselines, lines, strict=True)
    ]
    bottoms = [
        baseline + drawn.box[3] + line.outline_width
        for baseline, (drawn, line) in zip(baselines, lines, strict=True)
    ]
    vertical = padding - min(tops) if at_top else size - 1 - padding - max(bottoms)
    placed: list[tuple[_DrawnLine, TextLine]] = []
    for baseline, (drawn, line) in zip(baselines, lines, strict=True):
        left = drawn.box[0] - line.outline_width
        right = drawn.box[1] + line.outline_width
        horizontal = size - 1 - padding - right if line.align == ALIGN_RIGHT else padding - left
        dy = vertical + baseline
        placed.append(
            (
                _DrawnLine(
                    points=tuple((x + horizontal, y + dy) for x, y in drawn.points),
                    box=(
                        drawn.box[0] + horizontal,
                        drawn.box[1] + horizontal,
                        drawn.box[2] + dy,
                        drawn.box[3] + dy,
                    ),
                ),
                line,
            )
        )
    return placed


def _fit(text: str, room: int) -> str:
    """
    Return a line of text as far as it fits the room it has, cut short with an ellipsis.

    :param text: The line to set.
    :param room: How wide the line, outline aside, may be, in pixels.
    """
    if _width(text) <= room:
        return text
    if _width(_ELLIPSIS) > room:
        return ""
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if _width(text[:middle] + _ELLIPSIS) <= room:
            low = middle
        else:
            high = middle - 1
    return text[:low].rstrip() + _ELLIPSIS


def _width(text: str) -> int:
    """Return the width of the ink a line leaves, in pixels."""
    drawn = _draw_line(text)
    return drawn.box[1] - drawn.box[0] + 1 if drawn else 0


def _draw_line(text: str) -> _DrawnLine | None:
    """
    Return the pixels of a line of text and the box they cover.

    Every glyph is placed as the font places it, so a letter sits above or below the
    baseline, and as far from the pen as its own bitmap says: the tall accents of the font
    hang above the capitals and a comma drops below them.

    :param text: The line to draw.
    :returns: The pixels and their box, or None when the line leaves no ink at all.
    """
    font = _font()
    pen = 0
    points: list[tuple[int, int]] = []
    for character in text:
        glyph = font.glyphs.get(ord(character)) or font.glyphs.get(ord(_MISSING_GLYPH))
        if glyph is None:
            continue
        points += [
            (pen + glyph.left + column, row - glyph.above)
            for row, bits in enumerate(glyph.rows)
            for column in range(glyph.width)
            if bits >> (glyph.width - 1 - column) & 1
        ]
        pen += glyph.advance
    if not points:
        return None
    xs = [x for x, _ in points]
    ys = [y for _, y in points]
    return _DrawnLine(points=tuple(points), box=(min(xs), max(xs), min(ys), max(ys)))


def _outline(points: tuple[tuple[int, int], ...], width: int) -> set[tuple[int, int]]:
    """
    Return the pixels around a line that its outline covers.

    The outline is every pixel within the outline width of a pixel of the text on either
    side and on the diagonal, so a one pixel outline rings each pixel on all eight sides.

    :param points: The pixels of the text itself.
    :param width: How thick the outline is, in pixels.
    """
    inside = set(points)
    ring = set(inside)
    for _ in range(width):
        # every pixel a step away from the text, in each of the eight directions
        ring |= {
            (x + offset_x, y + offset_y)
            for x, y in ring
            for offset_x in (-1, 0, 1)
            for offset_y in (-1, 0, 1)
        }
    return ring - inside


def _block_picture(
    lines: Sequence[tuple[_DrawnLine, TextLine]], opacity: float, size: int
) -> Image.Image:
    """
    Return one block of text as a picture of its own, faded to the block's opacity.

    The outline of every line goes down before the letters of all of them, so a letter
    always covers an outline. Letters and outlines both start out solid; the whole picture
    is then given the block's opacity at once, which is what makes the two fade into the
    artwork together rather than the letters fading out of their own outline.

    :param lines: The lines of the block, with the pixels they cover on the artwork.
    :param opacity: How much of the artwork shows through the block, from 0 to 1.
    :param size: The width and height of the square artwork, in pixels.
    """
    picture = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    for drawn, line in lines:
        if line.outline_width > 0:
            _paint(picture, _outline(drawn.points, line.outline_width), line.outline_color)
    for drawn, line in lines:
        _paint(picture, drawn.points, line.font_color)
    return _fade(picture, opacity)


def _fade(picture: Image.Image, opacity: float) -> Image.Image:
    """
    Return a picture with every pixel's opacity scaled by a block's opacity.

    :param picture: The picture to fade.
    :param opacity: How much of the picture stays, from 0 (nothing) to 1 (all of it).
    """
    alpha = _alpha(opacity)
    if alpha == 255:
        return picture
    faded = picture.copy()
    faded.putalpha(picture.getchannel("A").point(lambda value: value * alpha // 255))
    return faded


def _alpha(opacity: float) -> int:
    """
    Return a block's opacity as the alpha its picture is drawn with.

    :param opacity: How much of the artwork shows through the block, from 0 to 1.
    """
    return round(min(max(opacity, 0.0), 1.0) * 255)


def _paint(
    layer: Image.Image,
    points: Iterable[tuple[int, int]],
    color: RGBColor,
    alpha: int = 255,
) -> None:
    """
    Draw pixels of one color and opacity onto the transparent text layer.

    A pixel is written as it is given, rather than mixed with what is already in the layer:
    the layer is laid over the artwork by its alpha afterwards, which is what lets the
    artwork show through a faint block while its letters stay crisp. Pixels that fall
    outside the artwork are dropped: a line the artwork has no room for is not drawn.

    :param layer: The transparent text layer to draw on.
    :param points: The pixels to draw.
    :param color: The color to draw them in.
    :param alpha: The opacity of the color, from 0 to 255.
    """
    pixels = layer.load()
    assert pixels is not None
    value = (color[0], color[1], color[2], alpha)
    width, height = layer.size
    for x, y in points:
        if 0 <= x < width and 0 <= y < height:
            pixels[x, y] = value


def parse_color(value: object, default: RGBColor = WHITE) -> RGBColor:
    """
    Return a hexadecimal color as its three channels.

    :param value: The configured color, such as ``ffffff``, ``#ffffff`` or ``FF00FF``.
    :param default: The color returned when the value is not a color.
    """
    match = _HEX_COLOR.fullmatch(value.strip()) if isinstance(value, str) else None
    if match is None:
        return default
    digits = match.group(1)
    return (int(digits[0:2], 16), int(digits[2:4], 16), int(digits[4:6], 16))


def is_color(value: object) -> bool:
    """
    Return whether a configured value names a color.

    :param value: The configured value to check.
    """
    return isinstance(value, str) and _HEX_COLOR.fullmatch(value.strip()) is not None


@dataclass(frozen=True, slots=True)
class _Glyph:
    """One glyph of the bitmap font."""

    # how far the pen moves over the glyph, in pixels
    advance: int
    # how far the glyph's bitmap starts right of the pen
    left: int
    # how many rows of the bitmap sit above the baseline
    above: int
    width: int
    # one entry per row of the bitmap, the leftmost pixel in the highest bit of the width
    rows: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class _Font:
    """A parsed bitmap font: its glyphs, by code point."""

    glyphs: Mapping[int, _Glyph]


@lru_cache(maxsize=1)
def _font() -> _Font:
    """Return the plugin's bitmap font, parsed the first time text is drawn."""
    return _parse_bdf(_FONT_PATH)


def _parse_bdf(path: Path) -> _Font:
    """
    Read the glyphs of a BDF font.

    :param path: The BDF file to read.
    """
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    glyphs: dict[int, _Glyph] = {}
    index = 0
    while index < len(lines):
        if lines[index].strip().startswith("STARTCHAR "):
            index = _read_glyph(lines, index + 1, glyphs)
        else:
            index += 1
    return _Font(glyphs=glyphs)


def _read_glyph(lines: Sequence[str], index: int, glyphs: dict[int, _Glyph]) -> int:
    """
    Read one glyph of a BDF font into the glyph table, and return the next line to read.

    :param lines: Every line of the BDF file.
    :param index: The first line after the glyph's STARTCHAR line.
    :param glyphs: The glyph table to add the glyph to.
    """
    encoding = 0
    box: tuple[int, int, int, int] | None = None
    advance = 0
    while index < len(lines) and not lines[index].strip().startswith("BITMAP"):
        fields = lines[index].strip().split()
        if fields[:1] == ["ENCODING"] and len(fields) > 1:
            encoding = int(fields[1])
        elif fields[:1] == ["BBX"] and len(fields) >= 5:
            box = (int(fields[1]), int(fields[2]), int(fields[3]), int(fields[4]))
        elif fields[:1] == ["DWIDTH"] and len(fields) > 1:
            advance = int(fields[1])
        index += 1
    index += 1  # past the BITMAP line
    if box is None:
        return index
    width, height, offset_x, offset_y = box
    rows: list[int] = []
    for _ in range(height):
        text = lines[index].strip() if index < len(lines) else ""
        index += 1
        # a BDF row is left-aligned in whole bytes, so a narrow glyph sits in the high bits
        rows.append(int(text, 16) >> (len(text) // 2 * 8 - width) if text else 0)
    if advance:
        glyphs[encoding] = _Glyph(
            advance=advance,
            left=offset_x,
            above=offset_y + height,
            width=width,
            rows=tuple(rows),
        )
    return index + 1  # past the ENDCHAR line
