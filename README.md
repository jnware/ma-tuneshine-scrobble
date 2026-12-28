# Tuneshine Scrobbler for Music Assistant

A community plugin that sends the currently playing track from Music Assistant to all or one
selected Tuneshine device discovered on the local network. It uses the device's local HTTP API
and does not require a Tuneshine cloud account.

The Tuneshine logo identifies the compatible service. Tuneshine and its logo are trademarks of
Tuneshine, Inc. This independent community plugin is not affiliated with, sponsored, or endorsed by
Tuneshine. Visit the [official Tuneshine site](https://www.tuneshine.rocks/).

## What it does

- Discovers devices through `_tuneshine._tcp.local.` mDNS.
- Checks each device's `/openapi.json` and `/state` before adding it as a target.
- Uses Music Assistant's thumbnail cache to crop and encode artwork as a 64x64 WebP, then uploads
  the image bytes and track metadata to `POST /image`.
- Sends the update when a track starts, rather than waiting for the completed-play threshold.
- Honors the shared Music Assistant user and player filters.
- Each plugin instance can target one discovered Tuneshine or all discovered devices (the default).

When a report has no artwork, the plugin draws the UI's `lucide-disc-3` album icon at about
three-quarters of the image size. Its saturated foreground and background colors are distinct and
deterministic from the normalized album name, falling back to the artist when album metadata is
absent; both colors stay vivid with at least 2.5:1 contrast. If Music Assistant cannot process an
available artwork URL, the plugin logs a warning and uploads the placeholder instead of asking the
Tuneshine to retry the unavailable URL.

The album glyph is based on Lucide's [Disc3 icon](https://github.com/lucide-icons/lucide/blob/main/icons/disc-3.svg);
see [NOTICE](./NOTICE).

## Development

The repository is based on the
[Music Assistant community provider template](https://github.com/music-assistant/community-provider-template).
Use its Dev Container on Windows, macOS, or Linux, then run:

```sh
uv run pytest
```

The tests do not require a physical Tuneshine.

Each plugin instance defaults to **All discovered Tuneshines**. To target one device, add the
instance, wait for mDNS discovery, then re-open its settings and select that device. If the
selected device goes offline, updates are held for that device rather than redirected to others.

### Test with a local Docker Compose server before publication

Build the Music Assistant server from the custom server branch that contains the immediate
now-playing scrobbler change, then make this plugin checkout available inside its container:

1. Bind-mount this repository's root into the server container, for example at
   `/opt/ma-tuneshine-scrobble`.
2. Set `PYTHONDEVMODE=1` in the container environment and add
   `--dev-providers-dir /opt/ma-tuneshine-scrobble` to the server command. If Compose already
   defines `command`, append the flag and path rather than replacing the existing arguments.
3. Restart the server. The plugin should appear under **Settings > Music sources**; add it, then
   play a track. Check the server logs if the provider is not listed or a device fails validation.
4. Restart the server after changing plugin code; local provider code is loaded at startup.

The container must be able to resolve and reach devices advertising `_tuneshine._tcp.local.`
over the local network. Docker network and multicast settings vary by host, so verify discovery
from the server container. Once this repository is public, a nightly/dev server can instead load
a published branch with `PROVIDER_REPO=jnware/ma-tuneshine-scrobble@branch`.

The provider makes HTTP requests only to devices advertising the Tuneshine mDNS service. Its
support contact and release instructions will be added when the repository is published.

## Community catalog

This plugin is maintained independently of Music Assistant. Community catalog providers run with
the server's permissions and are installed at the user's own risk. See the
[catalog rules](https://github.com/music-assistant/.github/blob/main/COMMUNITY_CATALOG_RULES.md).
