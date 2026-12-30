"""
Regenerate the preview files for every artwork animation.

Run from the repository root:

    uv run python scripts/make_animation_previews.py

The previews are written to `previews/` as the real encoded animation for the sample
artwork, a 4x slowed copy to watch the movement, a labelled frame sheet, and a GIF for
viewers that do not animate WebP.
"""

from __future__ import annotations

import struct
import sys
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw

# run from the repository root, so the checkout's provider package is importable
sys.path.insert(0, str(Path(__file__).parents[1]))

from tuneshine_scrobble.animations import ANIMATION_VALUES, ANIMATIONS
from tuneshine_scrobble.images import encode_tuneshine_webp

OUT = Path("previews")


def durs(data: bytes) -> list[int]:
    """Return the duration in milliseconds of every frame of an animated WebP."""
    pos, out = 12, []
    while pos < len(data):
        fourcc = data[pos : pos + 4]
        size = struct.unpack_from("<I", data, pos + 4)[0]
        if fourcc == b"ANMF":
            out.append(int.from_bytes(data[pos + 20 : pos + 23], "little"))
        pos += 8 + size + (size & 1)
    return out


def frames_of(data: bytes) -> list[Image.Image]:
    """Return every frame of an animated WebP."""
    out = []
    with Image.open(BytesIO(data)) as im:
        for i in range(len(durs(data))):
            im.seek(i)
            out.append(im.convert("RGB").copy())
    return out


def write_sheet(path: Path, frames: list[Image.Image], times: list[int], title: str) -> None:
    """Write a labelled sheet of the frames of one loop."""
    cols, cell, pad, label_h, top = 11, 128, 14, 26, 34
    rows = (len(frames) + cols - 1) // cols
    sheet = Image.new(
        "RGB",
        (cols * (cell + pad) + pad, top + rows * (cell + label_h + pad) + pad),
        (18, 18, 20),
    )
    draw = ImageDraw.Draw(sheet)
    draw.text((pad, 12), title, fill=(240, 240, 245))
    elapsed = 0
    for i, frame in enumerate(frames):
        cx, cy = i % cols, i // cols
        x = pad + cx * (cell + pad)
        y = top + pad + cy * (cell + label_h + pad)
        sheet.paste(frame.resize((cell, cell), Image.Resampling.NEAREST), (x, y))
        draw.text(
            (x, y + cell + 5), f"{i}: {elapsed / 1000:.2f}s ({times[i]}ms)", fill=(210, 210, 215)
        )
        elapsed += times[i]
    sheet.save(path)


def write_slow(path: Path, frames: list[Image.Image], times: list[int], scale: int = 4) -> None:
    """Write a slowed down copy of the animation so its movement is easy to watch."""
    out = BytesIO()
    frames[0].save(
        out,
        format="WEBP",
        save_all=True,
        append_images=frames[1:],
        duration=[t * scale for t in times],
        loop=0,
        quality=90,
        method=4,
    )
    path.write_bytes(out.getvalue())


def write_gif(path: Path, frames: list[Image.Image], times: list[int], size: int = 128) -> None:
    """Write a GIF copy for viewers that do not animate WebP."""
    images = [f.resize((size, size), Image.Resampling.NEAREST) for f in frames]
    images[0].save(
        path, save_all=True, append_images=images[1:], duration=times, loop=0, optimize=False
    )


def sample_artwork(kind: str) -> bytes:
    """Return one of the sample artworks as PNG bytes."""
    if kind == "stripes":
        size = 300
        image = Image.new("RGB", (size, size), (0, 0, 0))
        draw = ImageDraw.Draw(image)
        third = size // 3
        draw.rectangle((0, 0, third - 1, size), fill=(0, 0, 0))
        draw.rectangle((third, 0, 2 * third - 1, size), fill=(128, 128, 128))
        draw.rectangle((2 * third, 0, size, size), fill=(255, 255, 255))
        draw.ellipse((22, 96, 122, 196), fill=(215, 45, 45), outline=(255, 255, 255), width=6)
        draw.polygon([(150, 96), (212, 208), (88 + 62, 208)], fill=(250, 205, 70))
        draw.rectangle((232, 120, 286, 190), fill=(40, 160, 155))
    else:
        image = Image.new("RGB", (300, 300))
        draw = ImageDraw.Draw(image)
        for y in range(300):
            draw.line((0, y, 300, y), fill=(30 + y // 2, 60 + y // 3, 150 - y // 3))
        draw.ellipse((190, 40, 260, 110), fill=(255, 205, 90))
        draw.polygon(
            [(0, 300), (0, 210), (90, 150), (190, 230), (300, 170), (300, 300)], fill=(35, 95, 70)
        )
        draw.polygon([(0, 300), (0, 250), (140, 215), (300, 265), (300, 300)], fill=(20, 60, 45))
        for i in range(120):
            draw.point(((i * 37) % 300, (i * 53) % 300), fill=(255, 255, 255))
    buf = BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def main() -> None:
    """Write the previews for every animation of both sample artworks."""
    OUT.mkdir(exist_ok=True)
    for kind in ("landscape", "stripes"):
        source = sample_artwork(kind)
        for animation in ANIMATION_VALUES:
            if animation not in ANIMATIONS:
                continue
            stem = f"{kind}-{animation}"
            data = encode_tuneshine_webp(source, animation=animation)
            (OUT / f"{stem}.webp").write_bytes(data)
            frames = frames_of(data)
            times = durs(data)
            write_sheet(OUT / f"{stem}-frames.png", frames, times, f"{animation} / {kind}")
            write_slow(OUT / f"{stem}-slow4x.webp", frames, times)
            write_gif(OUT / f"{stem}.gif", frames, times)
            print(
                f"{stem}: {len(data):6d} bytes, {len(frames):3d} frames, "
                f"{sum(times)} ms, sizes {sorted(set(times))}"
            )


if __name__ == "__main__":
    main()
