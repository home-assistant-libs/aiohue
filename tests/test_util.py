"""Test the util module."""

from contextlib import asynccontextmanager
from unittest.mock import Mock

import aiohttp
import pytest

from aiohue.errors import LinkButtonNotPressed
from aiohue.util import create_app_key, dataclass_from_dict, update_dataclass
from aiohue.v2.models.feature import ColorTemperatureFeature


def mock_session(responses: dict[str, list | Exception]) -> Mock:
    """Return a mock ClientSession that answers per URL scheme."""
    session = Mock(spec=aiohttp.ClientSession)

    @asynccontextmanager
    async def _post(url: str, **_kwargs):
        answer = responses[url.split(":", 1)[0]]
        if isinstance(answer, Exception):
            raise answer
        resp = Mock(spec=aiohttp.ClientResponse)

        async def _json():
            return answer

        resp.json = _json
        yield resp

    session.post = Mock(side_effect=_post)
    return session


async def test_create_app_key_https() -> None:
    """Test the app key is returned from the https call."""
    session = mock_session({"https": [{"success": {"username": "app-key"}}]})

    assert await create_app_key("1.2.3.4", "test", session) == "app-key"


async def test_create_app_key_link_button_not_pressed() -> None:
    """Test a bridge error over https is raised without an http retry."""
    session = mock_session(
        {
            "https": [
                {
                    "error": {
                        "type": 101,
                        "address": "",
                        "description": "link button not pressed",
                    }
                }
            ],
            "http": [
                {
                    "error": {
                        "type": 4,
                        "address": "/",
                        "description": "method, GET, not available for resource, /",
                    }
                }
            ],
        }
    )

    with pytest.raises(LinkButtonNotPressed):
        await create_app_key("1.2.3.4", "test", session)
    assert session.post.call_count == 1


async def test_create_app_key_http_fallback() -> None:
    """Test http is used when the https call cannot connect."""
    session = mock_session(
        {
            "https": aiohttp.ClientConnectionError(),
            "http": [{"success": {"username": "app-key"}}],
        }
    )

    assert await create_app_key("1.2.3.4", "test", session) == "app-key"


@pytest.mark.parametrize(
    ("mirek_schema", "expected_minimum", "expected_maximum", "expected_keys"),
    [
        pytest.param(
            {"mirek_minimum": 153, "mirek_maximum": 65535},
            153,
            500,
            set(),
            id="invalid_maximum",
        ),
        pytest.param(
            {"mirek_minimum": 0, "mirek_maximum": 500},
            153,
            500,
            set(),
            id="invalid_minimum",
        ),
        pytest.param(
            {"mirek_minimum": 153, "mirek_maximum": 454},
            153,
            454,
            {"mirek_schema.mirek_maximum"},
            id="valid_change",
        ),
    ],
)
def test_update_dataclass_mirek_schema(
    mirek_schema: dict[str, int],
    expected_minimum: int,
    expected_maximum: int,
    expected_keys: set[str],
) -> None:
    """Test an update corrects invalid values and only reports real changes."""
    color_temperature = dataclass_from_dict(
        ColorTemperatureFeature,
        {
            "mirek": None,
            "mirek_schema": {"mirek_minimum": 153, "mirek_maximum": 500},
            "mirek_valid": False,
        },
    )

    changed_keys = update_dataclass(color_temperature, {"mirek_schema": mirek_schema})

    assert color_temperature.mirek_schema.mirek_minimum == expected_minimum
    assert color_temperature.mirek_schema.mirek_maximum == expected_maximum
    assert changed_keys == expected_keys
