"""Test the V2 event stream over HTTPX."""

import asyncio
from collections.abc import AsyncIterator
from unittest.mock import Mock, patch

import httpx
import pytest

from aiohue.errors import InvalidAPIVersion, Unauthorized
from aiohue.v2 import HueBridgeV2
from aiohue.v2.controllers.events import KEEPALIVE_INTERVAL, EventType


async def idle_stream() -> AsyncIterator[bytes]:
    """Keep an SSE response open until the reader is cancelled."""
    yield b": connected\n\n"
    await asyncio.Event().wait()


@pytest.mark.parametrize(
    ("version", "method", "path"),
    [
        (b"HTTP/2", "GET", "/clip/v2/resource/bridge"),
        (b"HTTP/1.1", "POST", "/clip/v2/resource/geofence_client"),
    ],
)
async def test_stream_keepalive(
    v2_bridge: HueBridgeV2, http_handler: Mock, version: bytes, method: str, path: str
) -> None:
    """Only the HTTP/1.1 fallback needs to generate a geofence event."""
    stream = httpx.Response(
        200, content=idle_stream(), extensions={"http_version": version}
    )
    heartbeat = asyncio.Event()

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/eventstream/clip/v2":
            return stream
        if version == b"HTTP/2" and http_handler.call_count == 2:
            # A malformed resource body must not stop the transport heartbeat.
            return httpx.Response(
                200, content=b"{", headers={"Content-Type": "application/json"}
            )
        heartbeat.set()
        return httpx.Response(200, json={"data": []})

    http_handler.side_effect = respond
    with patch("aiohue.v2.controllers.events.KEEPALIVE_INTERVAL", 0):
        await v2_bridge.events.initialize()
        async with asyncio.timeout(2):
            await heartbeat.wait()
        await v2_bridge.close()

    request, *probes = [call.args[0] for call in http_handler.call_args_list]
    assert request.headers["accept"] == "text/event-stream"
    assert request.headers.get("connection") != "close"
    assert request.headers["hue-application-key"] == "mock-key"
    assert len(probes) == (2 if version == b"HTTP/2" else 1)
    for probe in probes:
        assert probe.headers["hue-application-key"] == "mock-key"
        assert (probe.method, probe.url.path) == (method, path)
    assert stream.is_closed
    assert not v2_bridge.events.connected


async def test_stream_resume(v2_bridge: HueBridgeV2, http_handler: Mock) -> None:
    """Process fragmented events before EOF and resume after a network failure."""
    received = asyncio.Event()
    resumed = asyncio.Event()
    events = []

    def on_event(event: EventType, data: dict | None) -> None:
        events.append((event, data))
        if event == EventType.RESOURCE_UPDATED:
            received.set()
        if event == EventType.RECONNECTED:
            resumed.set()

    async def fragments() -> AsyncIterator[bytes]:
        yield b": hello\r\nid: 42:1\r\nda"
        yield b'ta: [{"type":"update","data":[{"id":"abc"}]}]\r\n\r\n'
        await received.wait()
        raise httpx.ReadError("connection lost")

    async def skip_backoff(delay: float) -> None:
        if delay == KEEPALIVE_INTERVAL:
            await asyncio.Event().wait()

    http_handler.side_effect = [
        httpx.Response(200, content=fragments()),
        httpx.Response(200, content=idle_stream()),
    ]
    v2_bridge.events.subscribe(on_event)
    with patch("asyncio.sleep", skip_backoff):
        await v2_bridge.events.initialize()
        async with asyncio.timeout(2):
            await resumed.wait()

    assert events == [
        (EventType.CONNECTED, None),
        (EventType.RESOURCE_UPDATED, {"id": "abc"}),
        (EventType.DISCONNECTED, None),
        (EventType.RECONNECTED, None),
    ]
    assert http_handler.call_args.args[0].headers["last-event-id"] == "42:1"


@pytest.mark.parametrize(
    ("status", "error"), [(403, Unauthorized), (404, InvalidAPIVersion)]
)
async def test_stream_rejects_failed_handshake(
    v2_bridge: HueBridgeV2, http_handler: Mock, status: int, error: type[Exception]
) -> None:
    """Never advertise a failed handshake as a connected stream."""
    http_handler.return_value = httpx.Response(status)
    connected = Mock()
    v2_bridge.events.subscribe(connected, EventType.CONNECTED)
    await v2_bridge.events.initialize()
    async with asyncio.timeout(2):
        with pytest.raises(error):
            await v2_bridge.events._bg_tasks[0]  # pylint: disable=protected-access
    connected.assert_not_called()
    assert not v2_bridge.events.connected
