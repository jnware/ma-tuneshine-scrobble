"""
Render artwork with the text feature and ship it to a Tuneshine device.

Run from the repository root:

    uv run python scripts/simulate_text_artwork.py [--device-url http://tuneshine.lan]

The image goes through the same path the plugin uses for a track: the artwork is cropped
and encoded as the 64-pixel WebP the device takes, with the text drawn over it. Uploading
it shows what the text looks like on a real device, without a Music Assistant server and
without a playing track.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from io import BytesIO
from pathlib import Path

import aiohttp
from PIL import Image, ImageDraw

# run from the repository root, so the checkout's provider package is importable
sys.path.insert(0, str(Path(__file__).parents[1]))

from tuneshine_scrobble.animations import ANIMATION_NONE
from tuneshine_scrobble.api import TuneshineApiError, TuneshineDevice
from tuneshine_scrobble.images import encode_tuneshine_webp
from tuneshine_scrobble.text import TrackText
from tuneshine_scrobble.text_settings import (
    CONF_TEXT_ENABLED,
    SettingValue,
    text_overlay,
    text_setting_defaults,
)

DEFAULT_DEVICE_URL = "http://tuneshine.lan"
SIZE = 256


def settings() -> dict[str, SettingValue]:
    """
    Return the text settings the artwork is drawn with.

    These are the plugin's own defaults with the text switched on, so the device shows
    exactly the layout a fresh install draws.
    """
    return {**text_setting_defaults(), CONF_TEXT_ENABLED: True}


# The track the artwork is drawn for, as the playback report carries it.
TRACK: dict[str, str] = {
    "title": "Midnight City",
    "artist": "M83",
    "album": "Hurry Up, We're Dreaming",
    "year": "2011",
}


def sample_artwork() -> bytes:
    """Return a square of sample artwork, as PNG, for the text to be drawn over."""
    image = Image.new("RGB", (SIZE, SIZE), (24, 32, 62))
    draw = ImageDraw.Draw(image)
    for step in range(0, SIZE, 8):
        shade = 40 + step // 8
        draw.line((0, step, SIZE, step), fill=(shade, shade + 20, 90))
    draw.ellipse((44, 44, SIZE - 44, SIZE - 44), outline=(255, 200, 80), width=10)
    draw.ellipse(
        (SIZE // 2 - 12, SIZE // 2 - 12, SIZE // 2 + 12, SIZE // 2 + 12), fill=(60, 200, 190)
    )
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def render(animation: str = ANIMATION_NONE) -> tuple[bytes, TrackText]:
    """Return the encoded artwork of the track, and the text drawn over it."""
    text = TrackText(
        overlay=text_overlay(settings()),
        values=tuple(sorted(TRACK.items())),
    )
    data = encode_tuneshine_webp(sample_artwork(), animation=animation, text=text)
    return data, text


async def ship(device_url: str, image_data: bytes, text: TrackText) -> None:
    """Upload the image and the metadata of the track to a Tuneshine device."""
    metadata = {
        "trackName": TRACK["title"],
        "artistName": TRACK["artist"],
        "albumName": TRACK["album"],
        "serviceName": "simulated",
        "itemId": "simulated-text-overlay",
        "contentType": "track",
    }
    async with aiohttp.ClientSession() as session:
        device = TuneshineDevice(session, device_url)
        await device.connect()
        try:
            await device.update_track(metadata, image_data)
        except TuneshineApiError as err:
            print(f"Upload failed: {err}")
            raise
    print(f"Uploaded {len(image_data)} bytes to {device.name} ({device_url})")
    lines = [
        *(line.metadata for line in text.overlay.top.lines),
        *(line.metadata for line in text.overlay.bottom.lines),
    ]
    print("Lines drawn:", ", ".join(name for name in lines if name != "empty"))
    print("Lines skipped:", ", ".join(name for name in lines if name == "empty") or "none")


def main() -> None:
    """Render the sample artwork and ship it to the device."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device-url", default=DEFAULT_DEVICE_URL, help="Tuneshine device URL")
    parser.add_argument(
        "--animation",
        default=ANIMATION_NONE,
        help="Artwork animation to draw the text over (default: none, a still image)",
    )
    parser.add_argument("--preview", help="Save a 4x upscaled PNG of the result here")
    args = parser.parse_args()

    image_data, text = render(args.animation)
    if args.preview:
        with Image.open(BytesIO(image_data)) as image:
            image.convert("RGB").resize((SIZE, SIZE), Image.Resampling.NEAREST).save(args.preview)
        print(f"Saved a preview to {args.preview}")
    print(json.dumps({"bytes": len(image_data)}, indent=2))
    asyncio.run(ship(args.device_url, image_data, text))


if __name__ == "__main__":
    main()
