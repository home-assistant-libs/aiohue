"""Test the v2 event stream."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from unittest.mock import MagicMock, call, patch

from aiohttp import ClientConnectionError
import pytest

from aiohue import HueBridgeV2
from aiohue.v2 import EventType


@asynccontextmanager
async def _stream_that_closes() -> AsyncIterator[MagicMock]:
    """Return an event stream response that ends without any message."""

    async def no_lines() -> AsyncIterator[bytes]:
        return
        yield  # pylint: disable=unreachable

    response = MagicMock()
    response.content = no_lines()
    yield response


@asynccontextmanager
async def _busy_response() -> AsyncIterator[MagicMock]:
    """Return the response of a bridge that is too busy to open the stream."""

    async def body() -> AsyncIterator[bytes]:
        yield b"Service Unavailable"

    yield MagicMock(ok=False, status=503, content=body())


async def test_disconnected_emitted_once_per_outage():
    """Test a disconnect is emitted once per outage, not for every failed attempt.

    The bridge measures the outage from the disconnect event to decide whether
    to fetch the full state, so repeated disconnect events made it look short.
    """
    bridge = HueBridgeV2("192.168.1.123", "mock-key")
    connection_events = []
    bridge.events.subscribe(lambda event_type, _: connection_events.append(event_type))
    with (
        patch.object(
            bridge,
            "create_request",
            side_effect=[
                _stream_that_closes(),
                ClientConnectionError(),
                ClientConnectionError(),
                _stream_that_closes(),
                asyncio.CancelledError(),
            ],
        ),
        patch("asyncio.sleep"),
        pytest.raises(asyncio.CancelledError),
    ):
        # pylint: disable-next=protected-access
        await bridge.events._EventStream__event_reader()

    assert connection_events == [
        EventType.CONNECTED,
        EventType.DISCONNECTED,
        EventType.RECONNECTED,
        EventType.DISCONNECTED,
    ]


@pytest.mark.parametrize(
    ("responses", "expected_events"),
    [
        pytest.param(
            [_stream_that_closes, _busy_response, _stream_that_closes],
            [
                EventType.CONNECTED,
                EventType.DISCONNECTED,
                EventType.RECONNECTED,
                EventType.DISCONNECTED,
            ],
            id="busy_during_outage",
        ),
        pytest.param(
            [_busy_response, _stream_that_closes],
            [EventType.RECONNECTED, EventType.DISCONNECTED],
            id="busy_at_startup",
        ),
    ],
)
async def test_error_response_is_not_a_connection(
    responses: list[Callable[[], AbstractAsyncContextManager[MagicMock]]],
    expected_events: list[EventType],
):
    """Test an HTTP error response emits no connection events."""
    bridge = HueBridgeV2("192.168.1.123", "mock-key")
    connection_events = []
    bridge.events.subscribe(lambda event_type, _: connection_events.append(event_type))
    with (
        patch.object(
            bridge,
            "create_request",
            side_effect=[
                *(response() for response in responses),
                asyncio.CancelledError(),
            ],
        ),
        patch("asyncio.sleep"),
        pytest.raises(asyncio.CancelledError),
    ):
        # pylint: disable-next=protected-access
        await bridge.events._EventStream__event_reader()

    assert connection_events == expected_events


async def test_error_responses_back_off():
    """Test the wait before a reconnect grows with every HTTP error response."""
    bridge = HueBridgeV2("192.168.1.123", "mock-key")
    with (
        patch.object(
            bridge,
            "create_request",
            side_effect=[
                _busy_response(),
                _busy_response(),
                _busy_response(),
                asyncio.CancelledError(),
            ],
        ),
        patch("asyncio.sleep") as sleep,
        pytest.raises(asyncio.CancelledError),
    ):
        # pylint: disable-next=protected-access
        await bridge.events._EventStream__event_reader()

    assert sleep.await_args_list == [call(2), call(4), call(6)]
