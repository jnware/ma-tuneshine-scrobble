"""
Flatten the Tiny5 BDF font into a PNG glyph atlas and its metrics.

The plugin loads the flattened font instead of parsing the BDF file on every start. Run this
from the repository root after changing the BDF:

    uv run python scripts/flatten_font.py
"""

from __future__ import annotations

import json
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).parents[1]
FONT_DIR = ROOT / "tuneshine_scrobble" / "fonts"
BDF_PATH = FONT_DIR / "Tiny5.bdf"
ATLAS_PATH = FONT_DIR / "Tiny5.png"
METRICS_PATH = FONT_DIR / "Tiny5.json"
# the atlas is packed into rows no wider than this, with one blank pixel between glyphs
ATLAS_WIDTH = 256
PADDING = 1


def _parse_header(
    lines: list[str], index: int
) -> tuple[int, tuple[int, int, int, int] | None, int, int]:
    """Read one glyph's fields up to its BITMAP line, returning the next line index."""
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
    return encoding, box, advance, index


def _read_bitmap(lines: list[str], index: int, width: int, height: int) -> tuple[Image.Image, int]:
    """Read the hex bitmap rows of one glyph, returning it and the index after ENDCHAR."""
    bitmap = Image.new("L", (width, height), 0)
    pixels = bitmap.load()
    assert pixels is not None
    for row in range(height):
        text = lines[index].strip() if index < len(lines) else ""
        index += 1
        bits = int(text, 16) if text else 0
        for column in range(width):
            if bits >> (len(text) // 2 * 8 - 1 - column) & 1:
                pixels[column, row] = 255
    # skip the ENDCHAR line
    return bitmap, index + 1


def _parse_bdf() -> dict[int, tuple[int, int, int, Image.Image]]:
    """Return each glyph's metrics and tight bitmap, keyed by code point."""
    lines = BDF_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
    glyphs: dict[int, tuple[int, int, int, Image.Image]] = {}
    index = 0
    while index < len(lines):
        if not lines[index].strip().startswith("STARTCHAR "):
            index += 1
            continue
        encoding, box, advance, index = _parse_header(lines, index + 1)
        index += 1  # past the BITMAP line
        if box is None:
            continue
        width, height, offset_x, offset_y = box
        bitmap, index = _read_bitmap(lines, index, width, height)
        if not advance:
            continue
        ink = bitmap.getbbox()
        if ink is None:
            glyphs[encoding] = (advance, 0, 0, Image.new("L", (0, 0)))
            continue
        left, top, _, _ = ink
        glyphs[encoding] = (
            advance,
            offset_x + left,
            offset_y + height - top,
            bitmap.crop(ink),
        )
    return glyphs


def _pack(
    glyphs: dict[int, tuple[int, int, int, Image.Image]],
) -> tuple[Image.Image, list[list[int]]]:
    """Lay every glyph out in a PNG atlas and return it with the packed metrics."""
    placed: list[tuple[int, int, int, int, int, int, int, int]] = []
    x = y = row_height = 0
    for encoding in sorted(glyphs):
        advance, left, above, bitmap = glyphs[encoding]
        width, height = bitmap.size
        if width:
            if x + width > ATLAS_WIDTH:
                x = 0
                y += row_height + PADDING
                row_height = 0
            atlas_x, atlas_y = x, y
            x += width + PADDING
            row_height = max(row_height, height)
        else:
            atlas_x = atlas_y = 0
        placed.append((encoding, advance, left, above, width, height, atlas_x, atlas_y))
    atlas_height = max(1, y + row_height)
    atlas = Image.new("L", (ATLAS_WIDTH, atlas_height), 0)
    for encoding, _, _, _, width, _, atlas_x, atlas_y in placed:
        if width:
            atlas.paste(glyphs[encoding][3], (atlas_x, atlas_y))
    return atlas, [list(item) for item in placed]


def main() -> None:
    """Write the flattened atlas and metrics next to the BDF font."""
    glyphs = _parse_bdf()
    atlas, metrics = _pack(glyphs)
    atlas.save(ATLAS_PATH, optimize=True)
    METRICS_PATH.write_text(json.dumps(metrics, separators=(",", ":")), encoding="utf-8")
    print(
        f"Wrote {len(metrics)} glyphs to {ATLAS_PATH.name} ({atlas.size}) and {METRICS_PATH.name}"
    )


if __name__ == "__main__":
    main()
