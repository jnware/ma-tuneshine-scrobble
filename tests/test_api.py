"""Tests for validating the Tuneshine API exposed by a device."""

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from tuneshine_scrobble.api import TuneshineApiError, TuneshineDevice, validate_openapi_spec


def _spec() -> dict[str, object]:
    """Return the relevant shape of the Tuneshine OpenAPI document."""
    return {
        "paths": {
            "/state": {"get": {"operationId": "getState"}},
            "/image": {
                "post": {
                    "operationId": "postImage",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/ImageUrlRequest"}
                            },
                            "multipart/form-data": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "image": {"type": "string", "format": "binary"},
                                        "metadata": {"type": "string"},
                                    },
                                }
                            },
                        }
                    },
                },
                "delete": {
                    "operationId": "deleteImage",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/TrackMetadata"}
                            }
                        }
                    },
                },
            },
        },
        "components": {
            "schemas": {
                "ImageUrlRequest": {
                    "allOf": [
                        {"$ref": "#/components/schemas/TrackMetadata"},
                        {
                            "type": "object",
                            "properties": {
                                "imageUrl": {"type": "string"},
                            },
                        },
                    ]
                },
                "TrackMetadata": {
                    "type": "object",
                    "properties": {
                        "trackName": {"type": "string"},
                        "artistName": {"type": "string"},
                        "albumName": {"type": "string"},
                        "serviceName": {"type": "string"},
                        "itemId": {"type": "string"},
                        "contentType": {"type": "string"},
                    },
                },
            }
        },
    }


def test_openapi_spec_accepts_required_operations_and_metadata() -> None:
    """Track fields can be discovered through OpenAPI $ref and allOf."""
    validate_openapi_spec(_spec())


def test_openapi_spec_rejects_missing_image_action() -> None:
    """A device without POST /image is not treated as a Tuneshine target."""
    spec = _spec()
    paths = spec["paths"]
    assert isinstance(paths, dict)
    paths["/image"] = {}
    with pytest.raises(TuneshineApiError, match="POST /image"):
        validate_openapi_spec(spec)


def test_openapi_spec_rejects_missing_delete_image() -> None:
    """A device without DELETE /image cannot clear now-playing displays."""
    spec = _spec()
    paths = spec["paths"]
    assert isinstance(paths, dict)
    image_path = paths["/image"]
    assert isinstance(image_path, dict)
    image_path.pop("delete")
    with pytest.raises(TuneshineApiError, match="DELETE /image"):
        validate_openapi_spec(spec)


def test_openapi_spec_rejects_missing_multipart_image_field() -> None:
    """The provider requires multipart image bytes for server-processed artwork."""
    spec = _spec()
    paths = spec["paths"]
    assert isinstance(paths, dict)
    image_path = paths["/image"]
    assert isinstance(image_path, dict)
    post = image_path["post"]
    assert isinstance(post, dict)
    request_body = post["requestBody"]
    assert isinstance(request_body, dict)
    content = request_body["content"]
    assert isinstance(content, dict)
    multipart = content["multipart/form-data"]
    assert isinstance(multipart, dict)
    schema = multipart["schema"]
    assert isinstance(schema, dict)
    properties = schema["properties"]
    assert isinstance(properties, dict)
    properties.pop("image")
    with pytest.raises(TuneshineApiError, match="multipart schema does not support image"):
        validate_openapi_spec(spec)


def test_openapi_spec_rejects_incompatible_image_schema() -> None:
    """The provider refuses a spec that cannot accept track metadata."""
    spec = _spec()
    components = spec["components"]
    assert isinstance(components, dict)
    schemas = components["schemas"]
    assert isinstance(schemas, dict)
    schemas["TrackMetadata"] = {"type": "object", "properties": {"title": {"type": "string"}}}
    with pytest.raises(TuneshineApiError, match="trackName"):
        validate_openapi_spec(spec)


async def test_update_track_uploads_webp_as_multipart() -> None:
    """Processed artwork and its metadata are sent in the expected multipart fields."""
    received: dict[str, object] = {}

    async def handle_image(request: web.Request) -> web.Response:
        form = await request.post()
        image = form["image"]
        received["image"] = image.file.read()  # type: ignore[union-attr]
        received["filename"] = image.filename  # type: ignore[union-attr]
        raw_metadata = form["metadata"]
        received["metadata"] = (
            raw_metadata.decode("utf-8")
            if isinstance(raw_metadata, (bytes, bytearray))
            else raw_metadata
        )
        return web.json_response({"status": "ok"})

    app = web.Application()
    app.router.add_post("/image", handle_image)
    metadata = {
        "trackName": "Track",
        "artistName": "Artist",
        "serviceName": "Music Assistant",
        "itemId": "library://track/1",
        "contentType": "track",
    }

    async with TestServer(app) as server, ClientSession() as session:
        device = TuneshineDevice(session, str(server.make_url("/")))
        await device.update_track(metadata, b"webp-image-data")

    assert received == {
        "image": b"webp-image-data",
        "filename": "artwork.webp",
        "metadata": (
            '{"trackName": "Track", "artistName": "Artist", "serviceName": "Music Assistant", '
            '"itemId": "library://track/1", "contentType": "track"}'
        ),
    }


async def test_update_track_uses_image_url_if_server_processing_failed() -> None:
    """A valid image URL keeps the pre-existing device-fetch behavior as a fallback."""
    received: dict[str, object] = {}

    async def handle_image(request: web.Request) -> web.Response:
        received["content_type"] = request.content_type
        received["metadata"] = await request.json()
        return web.json_response({"status": "ok"})

    app = web.Application()
    app.router.add_post("/image", handle_image)
    metadata = {"trackName": "Track", "imageUrl": "https://images.example/cover.webp"}

    async with TestServer(app) as server, ClientSession() as session:
        device = TuneshineDevice(session, str(server.make_url("/")))
        await device.update_track(metadata)

    assert received == {"content_type": "application/json", "metadata": metadata}


async def test_clear_track_sends_delete_image() -> None:
    """Clearing now playing issues DELETE /image on the device."""
    methods: list[str] = []

    async def handle_image(request: web.Request) -> web.Response:
        methods.append(request.method)
        return web.json_response({"status": "ok"})

    app = web.Application()
    app.router.add_delete("/image", handle_image)

    async with TestServer(app) as server, ClientSession() as session:
        device = TuneshineDevice(session, str(server.make_url("/")))
        await device.clear_track()

    assert methods == ["DELETE"]
