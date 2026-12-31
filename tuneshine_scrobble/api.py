"""Small async client for the Tuneshine local HTTP API."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import aiohttp

# A device that is busy decoding an image, or that woke up from Wi-Fi power save, can take a
# few seconds before it answers: the connect-and-identify requests need less patience than an
# image upload, which the device may have to decode first.
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10, sock_connect=5)
UPLOAD_TIMEOUT = aiohttp.ClientTimeout(total=30, sock_connect=5)
# A look at what the device currently shows only tells whether an update is needed at all,
# so it waits a much shorter time than an update does and never retries: a device slow to
# answer must not hold the next track's artwork back.
STATE_TIMEOUT = aiohttp.ClientTimeout(total=3, sock_connect=2)

# The device runs a small embedded web server with a single worker task: it answers one
# connection at a time and gives up on a request it cannot start, or finish, in time with
# HTTP 408 ("Server closed this connection"). A short backoff lets the device catch up before
# the next attempt, instead of piling another request onto it.
RETRY_DELAYS: tuple[float, ...] = (1.0, 3.0)

# HTTP statuses the device answers when it is momentarily unable to take the request.
RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504})

_OPENAPI_SCHEMA_PREFIX = "#/components/schemas/"


class TuneshineApiError(Exception):
    """A Tuneshine request failed or the device API is incompatible."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        """
        Initialize the error.

        :param message: What went wrong.
        :param retryable: Whether asking the device again after a pause can succeed.
        """
        super().__init__(message)
        self.retryable = retryable


class TuneshineDevice:
    """A validated Tuneshine device and its local API client."""

    def __init__(self, session: aiohttp.ClientSession, base_url: str) -> None:
        """Initialize the client for a resolved device."""
        self._session = session
        self.base_url = base_url.rstrip("/")
        self.hardware_id: str | None = None
        self.name = base_url
        self.last_uri: str | None = None
        self._update_lock = asyncio.Lock()

    async def connect(self) -> None:
        """Validate the device's API and identify its hardware."""
        spec = await self._request_json("GET", "/openapi.json")
        validate_openapi_spec(spec)
        state = await self._request_json("GET", "/state")
        hardware_id = state.get("hardwareId")
        if not isinstance(hardware_id, str) or not hardware_id:
            raise TuneshineApiError("GET /state did not return a hardwareId")
        self.hardware_id = hardware_id
        if isinstance(state.get("name"), str) and state["name"]:
            self.name = state["name"]
        # the display may already be showing a track, which a reload of the plugin must not
        # send again: remember it as what this device holds
        self.last_uri = _shown_uri(state)

    async def playing_uri(self) -> str | None:
        """
        Return the item the device currently shows, if it shows one.

        A device that is not showing an item of its own (its idle image, the startup splash
        or a remote one) returns None, so a report is never held back for it. A device that
        cannot be asked is treated the same way: what it shows is unknown, not known to be
        the track.
        """
        try:
            return _shown_uri(
                await self._request_json("GET", "/state", timeout=STATE_TIMEOUT, retry=False)
            )
        except TuneshineApiError:
            return None

    async def update_track(self, metadata: Mapping[str, str], image_data: bytes) -> None:
        """Upload the artwork of a track and the metadata that goes with it."""
        form_data = aiohttp.FormData()
        form_data.add_field(
            "image",
            image_data,
            filename="artwork.webp",
            content_type="image/webp",
        )
        form_data.add_field(
            "metadata",
            json.dumps(metadata),
            content_type="application/json",
        )
        async with self._update_lock:
            result = await self._request_json(
                "POST", "/image", form_data=form_data, timeout=UPLOAD_TIMEOUT
            )
        if result.get("status") != "ok":
            raise TuneshineApiError("POST /image did not return status 'ok'")

    async def clear_track(self) -> None:
        """Remove the current local image so the device returns to its idle image."""
        async with self._update_lock:
            result = await self._request_json("DELETE", "/image")
        if result.get("status") != "ok":
            raise TuneshineApiError("DELETE /image did not return status 'ok'")

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        form_data: aiohttp.FormData | None = None,
        timeout: aiohttp.ClientTimeout | None = None,
        retry: bool = True,
    ) -> dict[str, Any]:
        """
        Make a bounded JSON request and report malformed or failed responses.

        A device that is momentarily busy is retried a few times with a growing pause.

        :param method: The HTTP method.
        :param path: The device path to request.
        :param form_data: Multipart form data to send as the request body.
        :param timeout: The timeout of one attempt, the request timeout when not given.
        :param retry: Whether a busy device is asked again after a pause.
        """
        request_timeout = timeout or REQUEST_TIMEOUT

        async def attempt() -> dict[str, Any]:
            return await self._attempt_json(
                method, path, form_data=form_data, timeout=request_timeout
            )

        if not retry:
            return await attempt()
        return await _with_retries(attempt)

    async def _attempt_json(
        self,
        method: str,
        path: str,
        *,
        form_data: aiohttp.FormData | None,
        timeout: aiohttp.ClientTimeout,
    ) -> dict[str, Any]:
        """Make one JSON request to the device."""
        try:
            async with self._session.request(
                method,
                f"{self.base_url}{path}",
                data=form_data,
                timeout=timeout,
                # the device serves one connection at a time, so a pooled connection it may
                # have let go of between tracks would only be a source of resets: open a
                # fresh connection per request and let the device close it after answering
                headers={"Connection": "close"},
            ) as response:
                if response.status >= 400:
                    body = (await response.text())[:200]
                    raise TuneshineApiError(
                        f"{method} {path} returned HTTP {response.status}: {body}",
                        retryable=response.status in RETRYABLE_STATUSES,
                    )
                payload = await response.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise TuneshineApiError(
                f"{method} {path} failed: {_describe(err)}",
                # a device that timed out or dropped the connection is busy or asleep,
                # not gone, so asking it again after a pause can well succeed
                retryable=isinstance(
                    err, aiohttp.ClientConnectionError | aiohttp.ClientPayloadError | TimeoutError
                ),
            ) from err
        if not isinstance(payload, dict):
            raise TuneshineApiError(f"{method} {path} returned a non-object JSON response")
        return payload


def _shown_uri(state: Mapping[str, Any]) -> str | None:
    """
    Return the item a device state says its display shows, if it shows one.

    Only an image the local API set is one of ours: a remote image or the device's own
    idle or startup picture is not a track this plugin sent, so it names no item.

    :param state: The device state, as GET /state returns it.
    """
    if state.get("imageSource") not in (None, "local"):
        return None
    metadata = state.get("localMetadata")
    if not isinstance(metadata, Mapping):
        return None
    item_id = metadata.get("itemId")
    return item_id if isinstance(item_id, str) and item_id else None


def _describe(err: BaseException) -> str:
    """Return a description of a failed request that is never empty."""
    # a bare TimeoutError has no message at all, which used to log as "failed: "
    detail = str(err).strip()
    return f"{type(err).__name__}: {detail}" if detail else type(err).__name__


async def _with_retries(
    attempt: Callable[[], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    """
    Run one device request, retrying the failures a busy device answers with.

    :param attempt: A coroutine function that makes one request.
    """
    attempts = len(RETRY_DELAYS) + 1
    for index in range(attempts):
        try:
            return await attempt()
        except TuneshineApiError as err:
            if not err.retryable or index == attempts - 1:
                if index:
                    # the device never got any faster, which is worth seeing in the log
                    raise TuneshineApiError(
                        f"{err} (after {index + 1} attempts)", retryable=err.retryable
                    ) from err
                raise
            await asyncio.sleep(RETRY_DELAYS[index])
    raise AssertionError("not reached")  # pragma: no cover - the loop returns or raises


def _validate_metadata_schema(
    post_schema: object,
    schemas: Mapping[str, Any],
) -> None:
    """Require every track metadata field the plugin sends to be supported."""
    metadata_fields = (
        "trackName",
        "artistName",
        "albumName",
        "serviceName",
        "itemId",
        "contentType",
    )
    for field in metadata_fields:
        if not _schema_has_property(post_schema, field, schemas, frozenset()):
            raise TuneshineApiError(f"POST /image schema does not support {field}")


def validate_openapi_spec(spec: object) -> None:
    """Require the state and image operations and the metadata fields this plugin sends."""
    if not isinstance(spec, dict):
        raise TuneshineApiError("OpenAPI document is not a JSON object")
    paths = spec.get("paths")
    if not isinstance(paths, dict):
        raise TuneshineApiError("OpenAPI document has no paths object")
    if not _has_operation(paths, "/state", "get"):
        raise TuneshineApiError("OpenAPI document does not provide GET /state")

    post_schema = _image_json_schema(paths, "post")
    multipart_schema = _image_request_schema(paths, "post", "multipart/form-data")
    components = spec.get("components")
    schemas = components.get("schemas") if isinstance(components, dict) else {}
    if not isinstance(schemas, dict):
        schemas = {}
    _validate_metadata_schema(post_schema, schemas)
    if not _schema_has_property(post_schema, "imageUrl", schemas, frozenset()):
        raise TuneshineApiError("POST /image schema does not support imageUrl")
    for field in ("image", "metadata"):
        if not _schema_has_property(multipart_schema, field, schemas, frozenset()):
            raise TuneshineApiError(f"POST /image multipart schema does not support {field}")

    if not _has_operation(paths, "/image", "delete"):
        raise TuneshineApiError("OpenAPI document does not provide DELETE /image")


def _has_operation(paths: Mapping[str, Any], path: str, method: str) -> bool:
    """Return whether the OpenAPI paths include a method on a path."""
    operations = paths.get(path)
    return isinstance(operations, dict) and isinstance(operations.get(method), dict)


def _image_json_schema(paths: Mapping[str, Any], method: str) -> object:
    """Return an /image operation's JSON request schema or explain why it is unavailable."""
    return _image_request_schema(paths, method, "application/json")


def _image_request_schema(paths: Mapping[str, Any], method: str, content_type: str) -> object:
    """Return an /image operation's request schema for the requested content type."""
    image_path = paths.get("/image")
    operation = image_path.get(method) if isinstance(image_path, dict) else None
    method_name = method.upper()
    if not isinstance(operation, dict):
        raise TuneshineApiError(f"OpenAPI document does not provide {method_name} /image")
    request_body = operation.get("requestBody")
    if not isinstance(request_body, dict):
        raise TuneshineApiError(f"{method_name} /image has no request body")
    content = request_body.get("content")
    if not isinstance(content, dict):
        raise TuneshineApiError(f"{method_name} /image has no request content")
    request_content = content.get(content_type)
    if not isinstance(request_content, dict):
        raise TuneshineApiError(f"{method_name} /image does not accept {content_type}")
    return request_content.get("schema")


def _schema_has_property(
    schema: object,
    property_name: str,
    schemas: Mapping[str, Any],
    visited: frozenset[str],
) -> bool:
    """Resolve local OpenAPI schema references and allOf properties."""
    if not isinstance(schema, dict):
        return False
    properties = schema.get("properties")
    if isinstance(properties, dict) and property_name in properties:
        return True

    reference = schema.get("$ref")
    if isinstance(reference, str) and reference.startswith(_OPENAPI_SCHEMA_PREFIX):
        schema_name = reference.removeprefix(_OPENAPI_SCHEMA_PREFIX)
        if (
            schema_name not in visited
            and schema_name in schemas
            and _schema_has_property(
                schemas[schema_name], property_name, schemas, visited | {schema_name}
            )
        ):
            return True

    all_of = schema.get("allOf")
    if isinstance(all_of, list):
        return any(_schema_has_property(item, property_name, schemas, visited) for item in all_of)
    return False
