"""Tests for validating the Tuneshine API exposed by a device."""

import pytest

from tuneshine_scrobble.api import TuneshineApiError, validate_openapi_spec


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
                            }
                        }
                    },
                }
            },
        },
        "components": {
            "schemas": {
                "ImageUrlRequest": {
                    "allOf": [
                        {"$ref": "#/components/schemas/TrackMetadata"},
                        {"type": "object", "properties": {"imageUrl": {"type": "string"}}},
                    ]
                },
                "TrackMetadata": {
                    "type": "object",
                    "properties": {
                        "trackName": {"type": "string"},
                        "artistName": {"type": "string"},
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
