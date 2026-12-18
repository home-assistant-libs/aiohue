"""Test helpers for v2."""

from collections.abc import AsyncIterator
from unittest.mock import Mock

import httpx
import pytest

from aiohue.v2 import HueBridgeV2
from tests.common import load_fixture


@pytest.fixture(scope="session")
def v2_resources() -> list[dict]:
    """Load v2 resources."""
    resources: list[dict] = load_fixture("v2_resources.json")
    return resources


@pytest.fixture(name="http_handler")
def http_handler_fixture(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Capture requests without bypassing the bridge's HTTPX client configuration."""
    handler = Mock()
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        httpx.AsyncHTTPTransport, "handle_async_request", transport.handle_async_request
    )
    return handler


@pytest.fixture(name="v2_bridge")
async def v2_bridge_fixture() -> AsyncIterator[HueBridgeV2]:
    """Provide a bridge without starting the event stream."""
    bridge = HueBridgeV2("127.0.0.1", "mock-key")
    try:
        yield bridge
    finally:
        await bridge.close()
