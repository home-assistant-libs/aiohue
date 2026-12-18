"""Test error handling of the v2 request method."""

import asyncio
from collections.abc import AsyncIterator
import json
from unittest.mock import Mock, patch

import aiohttp
import httpx
import pytest

from aiohue.errors import AiohueException, BridgeBusy, Unauthorized
from aiohue.v2 import HueBridgeV2


@pytest.mark.parametrize("status", [200, 400])
async def test_error_description_is_raised(
    v2_bridge: HueBridgeV2, http_handler: Mock, status: int
) -> None:
    """Prefer the CLIP error description even on a 4xx response."""
    http_handler.return_value = httpx.Response(
        status,
        json={
            "data": [],
            "errors": [{"description": "The instance doesn't support triggers."}],
        },
    )

    with pytest.raises(AiohueException) as err:
        await v2_bridge.request("put", "clip/v2/resource/behavior_instance/1234")

    assert str(err.value) == "The instance doesn't support triggers."


async def test_error_status_without_body(
    v2_bridge: HueBridgeV2, http_handler: Mock
) -> None:
    """Test a 4xx without a parsable body still raises for status."""
    http_handler.return_value = httpx.Response(400, text="Bad Request")

    with pytest.raises(aiohttp.ClientResponseError) as err:
        await v2_bridge.request("get", "clip/v2/resource/light")
    assert err.value.status == 400
    assert "Bad Request" in str(err.value)
    assert err.value.request_info.url.path == "/clip/v2/resource/light"


async def test_forbidden_raises_unauthorized(
    v2_bridge: HueBridgeV2, http_handler: Mock
) -> None:
    """Test a 403 raises Unauthorized."""
    http_handler.return_value = httpx.Response(403)

    with pytest.raises(Unauthorized):
        await v2_bridge.request("get", "clip/v2/resource/light")


@pytest.mark.parametrize(
    ("content_type", "error"),
    [
        ("text/plain", aiohttp.ContentTypeError),
        ("application/json", json.JSONDecodeError),
    ],
)
async def test_success_with_unparsable_body(
    v2_bridge: HueBridgeV2,
    http_handler: Mock,
    content_type: str,
    error: type[Exception],
) -> None:
    """Preserve the distinction between unexpected content and invalid JSON."""
    http_handler.return_value = httpx.Response(
        200, content=b"not JSON", headers={"Content-Type": content_type}
    )

    with pytest.raises(error):
        await v2_bridge.request("get", "clip/v2/resource/light")


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (httpx.ConnectError("offline"), aiohttp.ClientOSError),
        (httpx.RemoteProtocolError("disconnected"), aiohttp.ServerDisconnectedError),
        (httpx.ReadTimeout("timeout"), TimeoutError),
    ],
)
async def test_connection_errors(
    v2_bridge: HueBridgeV2,
    http_handler: Mock,
    failure: httpx.RequestError,
    expected: type[Exception],
) -> None:
    """Callers can still distinguish a temporary failure from a Hue error."""
    http_handler.side_effect = failure

    with pytest.raises(expected) as err:
        await v2_bridge.request("get", "clip/v2/resource")
    assert err.value.__cause__ is failure


@pytest.mark.parametrize("deadline", [0.01, aiohttp.ClientTimeout(total=0.01)])
async def test_request_deadline(
    v2_bridge: HueBridgeV2, http_handler: Mock, deadline: float | aiohttp.ClientTimeout
) -> None:
    """A stalled response has its own deadline even without a socket timeout."""

    async def stalled_body() -> AsyncIterator[bytes]:
        yield b'{"data":'
        await asyncio.Event().wait()

    response = http_handler.return_value = httpx.Response(200, content=stalled_body())
    async with asyncio.timeout(2):
        with pytest.raises(TimeoutError):
            await v2_bridge.request("get", "clip/v2/resource", timeout=deadline)
    assert response.is_closed


async def test_retry_overload(v2_bridge: HueBridgeV2, http_handler: Mock) -> None:
    """Retry overloaded bridges, but stop at the configured limit."""
    http_handler.side_effect = [
        httpx.Response(429),
        httpx.Response(503),
        httpx.Response(200, json={"data": [{"id": "1234"}]}),
    ]
    with patch("asyncio.sleep") as sleep:
        assert await v2_bridge.request("get", "clip/v2/resource/light") == [
            {"id": "1234"}
        ]
    assert sleep.await_count == 2

    http_handler.side_effect = [httpx.Response(503), httpx.Response(429)]
    with (
        patch("aiohue.v2.MAX_RETRIES", 2),
        patch("asyncio.sleep"),
        pytest.raises(BridgeBusy),
    ):
        await v2_bridge.request("get", "clip/v2/resource/light")
