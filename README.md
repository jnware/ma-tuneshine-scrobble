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

- Discovers Tuneshine devices on the local network through `_tuneshine._tcp.local.` mDNS.
- Validates each device's `/openapi.json` and `/state` before adding it as a target.
- On track start, crops and encodes the artwork as a 64x64 WebP with Music Assistant's thumbnail
  cache, and uploads the image bytes with the track metadata to `POST /image`.
- Clears the display with `DELETE /image` a short moment after playback stops, so the Tuneshine
  returns to its idle image. The short delay lets the next track take over the display first: a
  track change moves straight from artwork to artwork, and a pause followed by a resume keeps the
  current artwork on the display.
- Also clears the display when the plugin is removed or the Music Assistant server shuts down, so
  a Tuneshine is not left showing the last track until it is next updated. A device that cannot be
  reached then is logged and skipped rather than delaying the shutdown.
- Honors the shared Music Assistant user and player filters (who and which players are sent to).
- Each plugin instance targets one discovered Tuneshine, or all discovered Tuneshine devices (the
  default).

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
   returns to its idle image a couple of seconds after playback stops.

If the selected device goes offline, updates are held for it rather than redirected to other
devices. Select **All discovered Tuneshines** to send to whatever is currently on the network.

Each plugin instance can be configured separately, so different instances can target different
devices or apply different user and player filters.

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
