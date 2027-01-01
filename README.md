# Tuneshine Scrobbler for Music Assistant

A community plugin that sends the currently playing track from
[Music Assistant](https://music-assistant.io) to one or all Tuneshine displays on your local
network.

The Tuneshine logo identifies the compatible service. Tuneshine and its logo are trademarks of
Tuneshine, Inc. This independent community plugin is not affiliated with, sponsored, or endorsed by
Tuneshine. Visit the [official Tuneshine site](https://www.tuneshine.rocks/).

## Installation

Install the plugin from the community catalog in the Marketplace of your Music Assistant server.
Once installed, add it as a music source under **Settings > Music sources**.

## What it does

- Discovers Tuneshine devices on the local network through `_tuneshine._tcp.local.` mDNS, or
  connects to addresses given by hand. See [Finding devices](#finding-devices).
- Validates each device's `/openapi.json` and `/state` before adding it as a target.
- On track start, crops and encodes the artwork as a 64x64 WebP with Music Assistant's thumbnail
  cache, and uploads the image bytes with the track metadata to `POST /image`.
- A display is updated once per track. The plugin remembers what each device shows from its
  connection state and successful updates, so a track the device already shows is neither
  generated nor uploaded again.
- Keeps the last ten track images in memory until the plugin unloads or reloads. Near the end of a
  track it prepares the next queued track's image in the background, so starting that track only
  has to upload it. A newer track abandons any artwork still being generated for an older one.
- Clears the display with `DELETE /image` five seconds after playback stops, so the Tuneshine
  returns to its idle image. The delay lets the next track take over the display first: a track
  change moves straight from artwork to artwork, and a pause followed by a resume keeps the
  current artwork on the display.
- Also clears the display when the plugin is removed or the Music Assistant server shuts down, so
  a Tuneshine is not left showing the last track until it is next updated. A device that cannot be
  reached then is logged and skipped rather than delaying the shutdown.
- Honors the shared Music Assistant user and player filters (who and which players are sent to).
- Each plugin instance targets one discovered Tuneshine, or all discovered Tuneshine devices (the
  default).
- Optionally adds a looping animation to the artwork or placeholder. See
  [Artwork animations](#artwork-animations).
- Optionally draws the track's metadata over the artwork, in up to four lines. See
  [Text over the artwork](#text-over-the-artwork).

When a track has no artwork, the plugin draws the UI's `lucide-disc-3` album icon instead. Its
saturated foreground and background colors are distinct and deterministic from the normalized album
name (falling back to the artist when the album is unknown), and stay vivid with at least 2.5:1
contrast. If Music Assistant cannot process an available artwork URL, the plugin logs a warning and
uploads the placeholder rather than asking the Tuneshine to retry the unavailable URL.

The album glyph is based on Lucide's
[Disc3 icon](https://github.com/lucide-icons/lucide/blob/main/icons/disc-3.svg); see
[NOTICE](./NOTICE).

## Usage

1. Add the plugin under **Settings > Music sources**.
2. Wait for mDNS discovery, then open the plugin's settings and pick the Tuneshine to use. The
   default, **All discovered Tuneshines**, sends every update to each device found.
3. Play a track. The Tuneshine shows the artwork and metadata as soon as playback starts, and
   returns to its idle image five seconds after playback stops.

If the selected device goes offline, updates are held for it rather than redirected to other
devices. Select **All discovered Tuneshines** to send to whatever is currently on the network.

Each plugin instance can be configured separately, so different instances can target different
devices or apply different user and player filters.

## Finding devices

Devices are found through mDNS by default. A Tuneshine that mDNS cannot see, or a network that has
multicast switched off, can be addressed directly with **Manual device addresses** in the
plugin's settings, under the advanced options:

- an IP address, such as `192.168.1.50`;
- a hostname, such as `tuneshine-abcd.local` (the last four digits of the hardware ID, as the
  Tuneshine app shows it);
- a full URL, such as `http://192.168.1.50:8080`.

An address without a port uses the port Tuneshine serves its API on. Addresses added here replace
mDNS discovery for the instance: a device configured by hand is neither added, moved nor dropped
by what the network announces.

A device that is not there yet is tried again every 20 seconds, so a Tuneshine that is switched on
later, or that was not ready when the plugin loaded, is picked up without another reload. The same
check runs for mDNS: a device the network knows about but that did not answer when the plugin
loaded is tried again, instead of waiting for its mDNS record to expire.

A display is updated once per track. The plugin remembers the item each device shows from its
connection check and successful updates, so a second report of the same track costs no request and
no animation. A device whose current item is still unknown is asked for `/state` before its first
update, so a track it already shows is neither generated nor uploaded again. That look is given
only a few seconds and is not retried, so a device slow to answer never holds the artwork back; a
device that cannot be asked is sent the track as usual. A device that is momentarily busy - it
answers HTTP 408 or closes the connection while it decodes an image - is asked again, twice, with a
growing pause before the update is given up on for that track. A device that mDNS reports gone but
that still answers when asked directly is kept: a lost mDNS record does not take a working display
away.

Generated track images are kept in a small in-memory cache of the ten most recent tracks, including
prefetched ones, and the cache is dropped when the plugin unloads or reloads. When playback reaches
90 % of a track, or its last minute, the artwork of the next item in the playing queue is prepared
in the background; it is not uploaded until that track actually starts. A report for a newer track
cancels artwork still being generated for an older one instead of waiting for it or uploading it.

With debug logging on, the plugin logs what each track cost end to end: how long the image took to
generate, how long it took to upload to each device, how big the image is, and how long passed
between the playback report and the device taking the update. The logs carry no track or device
details beyond the device's name.

## Text over the artwork

The plugin can draw the metadata of the playing track over the artwork it sends. Turn the text on
with **Text over the artwork** in the plugin's settings; everything else about it then appears under
the advanced options. The text is drawn once for each track, and while an artwork animation moves
under it the text stays fixed.

Up to four lines are drawn, in two blocks: a block at the top of the artwork and one at the
bottom, each holding up to two lines. Every line picks:

- **Metadata**: the track title, artist, album, album artist, year, version, track number or
  duration, or **Empty** to skip the line. A line whose metadata this track has no value for is not
  drawn either, and the lines that remain close up the gap.
- **Alignment**: set against the left or the right edge of the artwork.
- **Font color**: six hexadecimal digits, such as `ffffff`.
- **Outline color and width**: the color of the outline around the letters, and how thick it is in
  pixels; 0 draws none.

Each block also picks its own **text opacity**: how strongly that block stands out from the
artwork, from 0 (invisible) to 1 (solid). A block is drawn as one picture, its letters and their
outlines together, so fading it fades both into the artwork at once.

And every track shares:

- **Edge padding**: how far the drawn text, its outline included, stays from the edge of the artwork,
  in pixels;
- **Line spacing**: how many pixels of blank artwork sit between the two lines of a block;
- **Uppercase**: whether every line is drawn in capitals, on by default.

The settings of a block, and those of its two lines, sit together under that block, so the top and
the bottom block each read as one section of the settings.

A fresh install draws four lines, all white with a one-pixel black outline: the track and the
artist on top, the year over the album below, with the block at the top at 70 % opacity and the
one at the bottom at 50 %.

The text is set in [Tiny5](https://github.com/Gissio/font_Tiny5), a free five-pixel bitmap font that
ships with the plugin as a flattened PNG glyph atlas and its metrics, so it loads without parsing
the BDF font. Each letter is a set of whole pixels with no anti-aliasing, so the text stays crisp on
an artwork that is only 64 pixels square. A line that is wider than the artwork is cut short and
ends in an ellipsis, and a character the font has no glyph for is drawn as its missing glyph.

A line showing the year or the track number makes the plugin look the track up, since the playback
report does not carry those. A track that cannot be looked up is drawn without that line.

## Artwork animations

Tuneshine firmware 2.3.0 and later plays an uploaded animated WebP on its own, looping it for as
long as the image stays on the display. The plugin can therefore animate the artwork it uploads
without sending anything more often than it does for still artwork.

Pick an animation under **Artwork animation** in the plugin's settings. Most loop for about ten
seconds:

- **None (still artwork)**: the default, a single 64x64 WebP frame.
- **Shine sweep**: a wide soft white band with a brighter core at about 75 degrees from horizontal
  sweeps across the artwork in 25 frames over 0.8 seconds, then rests for about nine seconds
  before sweeping again (10 s loop).
- **Rotating disc**: the artwork is cropped to a disc on black and turns once like a record on a
  player, in 312 frames so the turn stays smooth, with the CD's centre hole cut out (15 mm on a
  120 mm disc). A faint soft rim of light follows the outer edge of the disc and the edge of its
  hole, and a subtle sheen of two soft wedges lies on the bottom-left to top-right diagonal; both
  stay fixed while the artwork turns (10 s loop).
- **Camera focus**: the artwork stays sharp for nine seconds, then the lens hunts for focus for
  three seconds: the view blurs while zooming in about 6 % and then comes back sharp, like a
  camera lens moving to find the subject (12 s loop).
- **Slow pan**: the artwork is zoomed in 1.7x and the view drifts once around it clockwise from the
  top, so the cover fills the frame and its middle stays in view (10 s loop).
- **Center zoom**: the view zooms steadily into the middle of the artwork. Once it has doubled,
  a tiny copy of the whole cover fades in at the centre and grows as the zoom carries on, until
  it fills the frame again (10 s loop). By default the loop turns over without pausing; a rest
  can hold the full artwork still between zooms.
- **Snowfall**: small soft flakes fall across the artwork, forever (10 s loop). Each flake
  has its own speed, size and brightness, and drifts and sways on its way down instead of
  dropping in a straight line.

Every animation is cut from the same small set of parameters, and each one states its own
defaults:

| Parameter | Meaning | Shine sweep | Rotating disc | Camera focus | Slow pan | Center zoom | Snowfall |
|---|---|---|---|---|---|---|---|
| loop interval (`loop_ms`) | how long one loop lasts | 10000 ms | 10000 ms | 12000 ms | 10000 ms | 10000 ms | 10000 ms |
| motion duration (`motion_ms`) | how long the moving part lasts | 800 ms | 10000 ms | 3000 ms | 10000 ms | - | 10000 ms |
| rest between moves (`rest_ms`) | how long the full artwork is held still between moves | - | - | - | - | 0 ms | - |
| frame time (`frame_ms`) | how long one frame stays on screen | 32 ms | 32 ms | 32 ms | 32 ms | 32 ms | 100 ms |
| effect size (`size`) | the width of the highlight, the blur depth, the widest flake or the copy's first diameter, in pixels | 20 px | - | 2.6 px | - | 5 px | 1.15 px |
| zoom (`zoom`) | how far the view is enlarged by the end of the loop, or before it looks at the artwork | - | - | 1.06x | 1.7x | 4x | - |
| flake count (`count`) | how many flakes fall | - | - | - | - | - | 28 |

Every animation but the zoom times its move with `motion_ms`, and the rest of its loop holds the
artwork still. The zoom instead takes a `rest_ms`: the rest holds the full artwork, and the zoom
takes whatever the loop leaves it, so a longer rest shortens the zoom rather than lengthening the
loop.

Shine, disc, focus, pan and zoom run at a little over 31 frames a second (32 ms a frame), so their
motion reads as one continuous movement; the snowfall moves slowly enough that 10 frames a second
is smooth. The frame time is not offered as a setting: it decides how many frames a loop is cut
into, and changing it breaks the loop's timing. The shine's 75 degree sweep angle, the disc's
CD-scaled centre hole and the zoom's twice-in copy are fixed for the same reason.

The parameters that can be tuned appear under the advanced options of the plugin, each shown only
while its animation is selected. A value outside the offered range is held inside it:

| Setting | Range | Step |
|---|---|---|
| Shine: loop interval | 5 - 30 s | 0.5 s |
| Shine: sweep duration | 0.4 - 2 s | 50 ms |
| Shine: highlight width | 8 - 30 px | 0.5 px |
| Disc: rotation period | 4 - 30 s | 0.5 s |
| Focus: loop length | 6 - 30 s | 0.5 s |
| Focus: focus hunt duration | 1 - 6 s | 250 ms |
| Focus: blur depth | 1 - 4 px | 0.1 px |
| Pan: lap length | 4 - 30 s | 0.5 s |
| Pan: zoom | 1 - 2x | 0.05x |
| Zoom: loop length | 4 - 30 s | 0.5 s |
| Zoom: rest between zooms | 0 - 10 s | 0.25 s |
| Zoom: depth | 2.5 - 8x | 0.25x |
| Zoom: copy size | 2 - 12 px | 0.5 px |
| Snowfall: flake size | 1 - 2 px | 0.05 px |
| Snowfall: flake count | 8 - 60 | 1 |

The animation is baked into the uploaded image, so every track gets the same effect and the
animation starts over on each track change. An animated WebP is larger than a still one (from about
30 kB for the shine sweep to about 500 kB for the disc and pan at the finer frame rate, depending
on the artwork) but well under the device's 768 kB limit, and the device needs no further requests
to keep it playing. WebP encoding uses the fastest effort setting, which is plenty for a 64-pixel
display and keeps even the longest animations quickly generated. An animation is encoded at the
best quality that comes inside a 512 kB budget, and a detailed artwork that overflows at high
quality is searched down to a lower quality to fit it. If even that is not enough every other frame
is dropped, so an animation always fits the device. The album-placeholder glyph that is drawn for
tracks without artwork gets the same animation.

Animations that zoom or turn the artwork (disc, pan, focus, zoom) sample the artwork at 256 pixels and
shrink each frame to the 64-pixel output, so the motion is cut from real detail instead of an
upscaled thumbnail.

Animated WebP images must be exactly 64x64 or the device shows only the first frame, which is why
the plugin always encodes the animation at that size.

A Tuneshine that cannot play an animated WebP shows the first frame, which is the plain artwork, so
the display keeps its artwork either way.

## Requirements

The plugin relies on Music Assistant reporting the start and the stop of a track to scrobblers
right away: on start so the display never waits for the completed-play threshold, and on stop so
the display can be cleared. Plugins cannot change how the server reports playback state, and the
community catalog rules forbid wrapping server code, so that behaviour has to be part of the
server itself.

Until a Music Assistant server release includes those reports, run the plugin against a server
build that has them, for example the `fix/tuneshine-scrobbler-now-playing` branch of the server.

## Development

The repository is based on the
[Music Assistant community provider template](https://github.com/music-assistant/community-provider-template).
Open it in its Dev Container on Windows, macOS or Linux (`Reopen in Container` in VS Code), or on
macOS or Linux with [uv](https://docs.astral.sh/uv/) installed, then run:

```sh
uv sync
scripts/run.sh   # start a dev server that loads the plugin from this checkout
```

`scripts/run.sh` starts a server that loads the provider folder from this checkout and keeps its
data and library in `.data`; delete that folder to start over. Restart the server after changing
plugin code, which is loaded at startup.

The artwork animations can be rendered locally as previews without a device:

```sh
uv run python scripts/make_animation_previews.py
```

It writes the encoded animation, a 4x slowed copy, a labelled frame sheet and a GIF for every
animation of two sample artworks into `previews/`.

After changing `tuneshine_scrobble/fonts/Tiny5.bdf`, rebuild the flattened glyph atlas and its
metrics with:

```sh
uv run python scripts/flatten_font.py
```

The tests do not require a physical Tuneshine device. The CI runs the same checks locally:

```sh
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run codespell
uv run pytest
```

`uv run pytest` checks the manifest, the texts and the icon, boots a real server that loads the
plugin, and covers the device API client and the now-playing handling against an in-memory device.

## Releases

Publish a GitHub release, not a pre-release, whose tag is the version, such as `v1.2.0`. The
community catalog picks up each release on its own and offers it on the channels it passes; the
release notes become the "What's new" text in the Marketplace.

## Privacy

The plugin makes HTTP requests only to devices advertising the Tuneshine mDNS service. It does not
contact any Tuneshine cloud service, and it sends no data anywhere else.

## Support

Open an issue in this repository for bugs, questions, or feature requests.

## Community catalog

This plugin is maintained independently of Music Assistant. Community catalog providers run with
the server's permissions and are installed at the user's own risk. See the
[catalog rules](https://github.com/music-assistant/.github/blob/main/COMMUNITY_CATALOG_RULES.md).
