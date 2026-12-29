"""Small async client for the Tuneshine local HTTP API."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any

import aiohttp

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=15)
_OPENAPI_SCHEMA_PREFIX = "#/components/schemas/"


class TuneshineApiError(Exception):
    """A Tuneshine request failed or the device API is incompatible."""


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

    async def update_track(
        self, metadata: Mapping[str, str], image_data: bytes | None = None
    ) -> None:
        """Send a processed image, falling back to the device fetching its image URL."""
        async with self._update_lock:
            if image_data is not None:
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
                result = await self._request_json("POST", "/image", form_data=form_data)
            elif metadata.get("imageUrl"):
                result = await self._request_json("POST", "/image", json_body=metadata)
            else:
                raise TuneshineApiError("Track update requires image data or an imageUrl")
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
        json_body: Mapping[str, str] | None = None,
        form_data: aiohttp.FormData | None = None,
    ) -> dict[str, Any]:
        """Make a bounded JSON request and report malformed or failed responses."""
        try:
            async with self._session.request(
                method,
                f"{self.base_url}{path}",
                json=json_body,
                data=form_data,
                timeout=REQUEST_TIMEOUT,
            ) as response:
                if response.status >= 400:
                    body = (await response.text())[:200]
                    raise TuneshineApiError(
                        f"{method} {path} returned HTTP {response.status}: {body}"
                    )
                payload = await response.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise TuneshineApiError(f"{method} {path} failed: {err}") from err
        if not isinstance(payload, dict):
            raise TuneshineApiError(f"{method} {path} returned a non-object JSON response")
        return payload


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
