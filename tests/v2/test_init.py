"""Test v2 bridge."""

import json
from unittest.mock import Mock, patch

import httpx
import pytest

from aiohue.errors import Unauthorized
from aiohue.v2 import HueBridgeV2
from aiohue.v2.controllers.events import KEEPALIVE_INTERVAL


async def test_bridge_init(v2_resources: list[dict]) -> None:
    """Test v2 bridge."""
    bridge = HueBridgeV2("192.168.1.123", "mock-key")
    assert bridge.host == "192.168.1.123"

    with patch.object(bridge, "request", return_value=v2_resources):
        await bridge.fetch_full_state()

    assert bridge.config is not None
    assert bridge.config.bridge_id == "aabbccddeeffggh"

    assert bridge.devices is not None
    assert len(bridge.devices.get_lights("42b8327b-b7d7-2469-3c45-069a41b4dca8")) == 1
    assert len(bridge.devices.get_sensors("fb657eb4-38ba-fd3c-7535-d56f4350699f")) == 5

    assert bridge.lights is not None
    assert bridge.scenes is not None
    assert bridge.speakers is not None
    assert len(bridge.devices.get_speakers("b6257363-71db-1b79-10d8-69c4e3dcdae4")) == 1
    assert bridge.sensors is not None
    assert bridge.groups is not None

    # test required version check (fixture bridge runs 1.78.2071401010)
    assert bridge.config.check_version("1.79.2071401010") is False
    assert bridge.config.check_version("1.78.2071401010") is True
    assert bridge.config.check_version("1.50.1950111030") is True


async def test_shared_http2_client(v2_bridge: HueBridgeV2, http_handler: Mock) -> None:
    """Reuse a warm HTTP/2-capable client without changing caller headers."""
    http_handler.side_effect = [
        httpx.Response(200, json={"data": []}),
        httpx.Response(200, json={"data": [{"id": "1234"}]}),
    ]
    headers = {"X-Test": "test"}
    body = {"on": {"on": True}}
    with patch("httpx.AsyncClient", wraps=httpx.AsyncClient) as client:
        await v2_bridge.request("get", "clip/v2/resource")
        result = await v2_bridge.request(
            "put", "clip/v2/resource/light/1234", json=body, headers=headers
        )

    client.assert_called_once()
    options = client.call_args.kwargs
    assert options["http2"] is True
    assert options["trust_env"] is False
    assert options["limits"].max_connections == 3
    assert options["limits"].keepalive_expiry > KEEPALIVE_INTERVAL
    request = http_handler.call_args.args[0]
    assert request.url == "https://127.0.0.1/clip/v2/resource/light/1234"
    assert request.method == "PUT"
    assert request.headers["hue-application-key"] == "mock-key"
    assert request.headers["x-test"] == "test"
    assert headers == {"X-Test": "test"}
    assert json.loads(request.content) == body
    assert result == [{"id": "1234"}]


async def test_failed_initialization_closes_client(http_handler: Mock) -> None:
    """A failed context entry does not leave an open client."""
    http_handler.return_value = httpx.Response(403)
    client = httpx.AsyncClient(trust_env=False)
    with patch("httpx.AsyncClient", return_value=client), pytest.raises(Unauthorized):
        await HueBridgeV2("127.0.0.1", "mock-key").initialize()
    assert client.is_closed
