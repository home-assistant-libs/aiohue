"""Test the v2 event stream."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import MagicMock, patch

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
