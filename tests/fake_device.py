"""A Tuneshine stand-in on the loopback interface, for tests that need real HTTP."""

from __future__ import annotations

import asyncio
import socket
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestServer
from zeroconf.asyncio import AsyncServiceInfo

from tuneshine_scrobble.api import validate_openapi_spec

# the operations the plugin validates before it uses a device, written out as a spec
_SPEC: dict[str, Any] = {
    "openapi": "3.0.3",
    "info": {"title": "Tuneshine Device API", "version": "1.0.1"},
    "paths": {
        "/openapi.json": {"get": {"operationId": "getSpec"}},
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
                    {"type": "object", "properties": {"imageUrl": {"type": "string"}}},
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


class FakeTuneshine:
    """
    A device that answers the local API over real HTTP.

    By default every request succeeds. ``fail_next`` makes the next request(s) answer HTTP 408
    like a busy device does, and ``hang`` makes the next request wait instead of answering.
    """

    def __init__(self, hardware_id: str = "aa:bb:cc:dd:ee:ff", name: str = "Living room") -> None:
        """Initialize the device answers."""
        self.hardware_id = hardware_id
        self.name = name
        self.spec = _SPEC
        self.requests: list[tuple[str, str]] = []
        self.uploads: list[bytes] = []
        self.clears = 0
        self.fail_next = 0
        self.fail_status = 408
        self.hang = 0
        self.hang_seconds = 5.0
        self.state_extra: dict[str, Any] = {}
        self._server: TestServer | None = None
        self._port: int | None = None
        self._base_url: str | None = None

    async def start(self) -> FakeTuneshine:
        """Serve the device on a free loopback port and return it."""
        app = web.Application()
        app.router.add_get("/openapi.json", self._handle_get_spec)
        app.router.add_get("/state", self._handle_state)
        app.router.add_post("/image", self._handle_post_image)
        app.router.add_delete("/image", self._handle_delete_image)
        # a device keeps its address when it goes off and comes back, so a restart keeps the port
        self._server = TestServer(app, port=self._port)
        await self._server.start_server()
        self._port = self._server.port
        self._base_url = str(self._server.make_url("")).rstrip("/")
        return self

    async def stop(self) -> None:
        """Stop serving the device."""
        if self._server is not None:
            await self._server.close()
            self._server = None

    @property
    def base_url(self) -> str:
        """Return the URL the device answers on, also while it is switched off."""
        assert self._base_url is not None
        return self._base_url

    async def _fail_if_asked(self) -> web.Response | None:
        """Answer like a busy device when a failure of this request was requested."""
        if self.hang:
            self.hang -= 1
            await asyncio.sleep(self.hang_seconds)
        if self.fail_next:
            self.fail_next -= 1
            return web.Response(status=self.fail_status, text="Server closed this connection")
        return None

    async def _handle_get_spec(self, request: web.Request) -> web.Response:
        """Answer GET /openapi.json."""
        self.requests.append(("GET", "/openapi.json"))
        if (failed := await self._fail_if_asked()) is not None:
            return failed
        return web.json_response(self.spec)

    async def _handle_state(self, request: web.Request) -> web.Response:
        """Answer GET /state."""
        self.requests.append(("GET", "/state"))
        if (failed := await self._fail_if_asked()) is not None:
            return failed
        return web.json_response(
            {"hardwareId": self.hardware_id, "name": self.name, **self.state_extra}
        )

    async def _handle_post_image(self, request: web.Request) -> web.Response:
        """Answer POST /image."""
        self.requests.append(("POST", "/image"))
        if (failed := await self._fail_if_asked()) is not None:
            return failed
        form = await request.post()
        self.uploads.append(form["image"].file.read())  # type: ignore[union-attr]
        return web.json_response({"status": "ok"})

    async def _handle_delete_image(self, request: web.Request) -> web.Response:
        """Answer DELETE /image."""
        self.requests.append(("DELETE", "/image"))
        if (failed := await self._fail_if_asked()) is not None:
            return failed
        self.clears += 1
        return web.json_response({"status": "ok"})


def service_info(
    *,
    name: str = "tuneshine-abcd",
    host: str = "tuneshine-abcd.local.",
    address: str = "192.168.1.50",
    port: int = 80,
) -> Any:
    """
    Return a resolved mDNS service as the discovery controller hands it to a provider.

    :param name: The service instance name, without its service type.
    :param host: The hostname the service points at.
    :param address: The IPv4 address the service points at.
    :param port: The port the service points at.
    """
    type_ = "_tuneshine._tcp.local."
    return AsyncServiceInfo(
        type_,
        f"{name}.{type_}",
        addresses=[socket.inet_aton(address)],
        port=port,
        server=host,
    )


def spec_is_valid() -> bool:
    """Return whether the spec the fake device serves passes the plugin's validation."""
    try:
        validate_openapi_spec(_SPEC)
    except Exception:  # noqa: BLE001 - the test helper reports any refusal as False
        return False
    return True
