"""Small async client for the Tuneshine local HTTP API."""

from __future__ import annotations

import asyncio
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

    async def update_track(self, metadata: Mapping[str, str]) -> None:
        """Send track metadata and optional artwork to POST /image."""
        async with self._update_lock:
            result = await self._request_json("POST", "/image", json_body=metadata)
        if result.get("status") != "ok":
            raise TuneshineApiError("POST /image did not return status 'ok'")

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Make a bounded JSON request and report malformed or failed responses."""
        try:
            async with self._session.request(
                method,
                f"{self.base_url}{path}",
                json=json_body,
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


def validate_openapi_spec(spec: object) -> None:
    """Require the state and image operations and the metadata fields this plugin sends."""
    if not isinstance(spec, dict):
        raise TuneshineApiError("OpenAPI document is not a JSON object")
    paths = spec.get("paths")
    if not isinstance(paths, dict):
        raise TuneshineApiError("OpenAPI document has no paths object")
    if not _has_operation(paths, "/state", "get"):
        raise TuneshineApiError("OpenAPI document does not provide GET /state")

    schema = _image_json_schema(paths)
    components = spec.get("components")
    schemas = components.get("schemas") if isinstance(components, dict) else {}
    if not isinstance(schemas, dict):
        schemas = {}
    for field in ("trackName", "artistName", "imageUrl"):
        if not _schema_has_property(schema, field, schemas, frozenset()):
            raise TuneshineApiError(f"POST /image schema does not support {field}")


def _has_operation(paths: Mapping[str, Any], path: str, method: str) -> bool:
    """Return whether the OpenAPI paths include a method on a path."""
    operations = paths.get(path)
    return isinstance(operations, dict) and isinstance(operations.get(method), dict)


def _image_json_schema(paths: Mapping[str, Any]) -> object:
    """Return POST /image's JSON request schema or explain why it is unavailable."""
    image_path = paths.get("/image")
    if not isinstance(image_path, dict) or not isinstance(image_path.get("post"), dict):
        raise TuneshineApiError("OpenAPI document does not provide POST /image")
    request_body = image_path["post"].get("requestBody")
    if not isinstance(request_body, dict):
        raise TuneshineApiError("POST /image has no request body")
    content = request_body.get("content")
    if not isinstance(content, dict):
        raise TuneshineApiError("POST /image has no request content")
    json_content = content.get("application/json")
    if not isinstance(json_content, dict):
        raise TuneshineApiError("POST /image does not accept application/json")
    return json_content.get("schema")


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
