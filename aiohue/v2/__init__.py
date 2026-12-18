"""Control a Philips Hue bridge with V2 API."""

import asyncio
import logging
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from types import TracebackType
from typing import Any, Self
from uuid import uuid4

import aiohttp
import httpx
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from aiohue.errors import BridgeBusy, Unauthorized, raise_from_error

from .controllers.config import ConfigController
from .controllers.devices import DevicesController
from .controllers.events import (
    KEEPALIVE_INTERVAL,
    EventCallBackType,
    EventStream,
    EventType,
)
from .controllers.groups import GroupsController
from .controllers.lights import LightsController
from .controllers.scenes import ScenesController
from .controllers.sensors import SensorsController
from .controllers.speakers import SpeakersController

# how many times do we retry on a 503 or 429 (bridge overload/rate limit)
MAX_RETRIES = 25
REQUEST_TIMEOUT = 300
# Keep the HTTP/1.1 fallback's command connection warm between heartbeats.
IDLE_CONNECTION_TIMEOUT = KEEPALIVE_INTERVAL + 30


def _response_error(
    response: httpx.Response, *, content_type: str | None = None
) -> aiohttp.ClientResponseError:
    """Preserve the response exceptions callers use to handle bridge failures."""
    request = response.request
    info = aiohttp.RequestInfo(
        URL(str(request.url)),
        request.method,
        CIMultiDictProxy(CIMultiDict(request.headers.multi_items())),
    )
    error = aiohttp.ClientResponseError
    message = response.reason_phrase
    if content_type is not None:
        error = aiohttp.ContentTypeError
        message = f"Attempt to decode JSON with unexpected mimetype: {content_type}"
    return error(
        info,
        (),
        status=response.status_code,
        message=message,
        headers=CIMultiDictProxy(CIMultiDict(response.headers.multi_items())),
    )


def _response_data(response: httpx.Response) -> dict | list[dict]:
    """Prefer a CLIP error description over a generic HTTP error."""
    content_type = (
        response.headers.get("content-type", "").partition(";")[0].strip().lower()
    )
    if response.is_success and not (
        content_type == "application/json"
        or (content_type.startswith("application/") and content_type.endswith("+json"))
    ):
        raise _response_error(response, content_type=content_type)

    try:
        result = response.json()
    except ValueError as err:
        if response.is_success:
            raise
        raise _response_error(response) from err

    if isinstance(result, dict) and (errors := result.get("errors")):
        raise_from_error(errors[0])
    if not response.is_success:
        raise _response_error(response)
    data: dict | list[dict] = result["data"]
    return data


class HueBridgeV2:
    """Control a Philips Hue bridge with V2 API."""

    def __init__(
        self,
        host: str,
        app_key: str,
    ) -> None:
        """
        Initialize the Bridge instance.

        Parameters:
            `host`: the hostname or IP-address of the bridge as string.
            `app_key`: provide the hue appkey/username for authentication.
        """
        self._host = host
        self._app_key = app_key
        self._client: httpx.AsyncClient | None = None
        self.logger = logging.getLogger(f"{__package__}[{host}]")
        self._events = EventStream(self)
        # all resource controllers
        self._config = ConfigController(self)
        self._devices = DevicesController(self)
        self._lights = LightsController(self)
        self._scenes = ScenesController(self)
        self._groups = GroupsController(self)
        self._sensors = SensorsController(self)
        self._speakers = SpeakersController(self)
        self._disconnect_timestamp = 0.0

    @property
    def bridge_id(self) -> str | None:
        """Return the ID of the bridge we're currently connected to."""
        bridge_id: str = self._config.bridge_id
        return bridge_id

    @property
    def host(self) -> str:
        """Return the hostname of the bridge."""
        return self._host

    @property
    def events(self) -> EventStream:
        """Return the EventStream controller."""
        return self._events

    @property
    def config(self) -> ConfigController:
        """Get the Config Controller with config-like resources."""
        return self._config

    @property
    def devices(self) -> DevicesController:
        """Get the Devices Controller for managing all device resources."""
        return self._devices

    @property
    def lights(self) -> LightsController:
        """Get the Lights Controller for managing all light resources."""
        return self._lights

    @property
    def scenes(self) -> ScenesController:
        """Get the Scenes Controller for managing all scene resources."""
        return self._scenes

    @property
    def groups(self) -> GroupsController:
        """Get the Groups Controller for managing all group resources."""
        return self._groups

    @property
    def sensors(self) -> SensorsController:
        """Get the Sensors Controller for managing all sensor resources."""
        return self._sensors

    @property
    def speakers(self) -> SpeakersController:
        """Get the Speakers Controller for managing all speaker resources."""
        return self._speakers

    async def initialize(self) -> None:
        """Initialize the connection to the bridge and fetch all data."""
        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(self.close)
            await self.fetch_full_state()
            await self._events.initialize()
            self._events.subscribe(
                self._handle_connect_event,
                (EventType.RECONNECTED, EventType.DISCONNECTED),
            )
            cleanup.pop_all()

    async def close(self) -> None:
        """Close connection and cleanup."""
        await self.events.stop()
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        self.logger.info("Connection to bridge closed.")

    def subscribe(
        self,
        callback: EventCallBackType,
    ) -> Callable:
        """
        Subscribe to status changes for all resources.

        Returns:
            function to unsubscribe.
        """
        unsubscribes = [
            self.config.subscribe(callback),
            self.devices.subscribe(callback),
            self.groups.subscribe(callback),
            self.lights.subscribe(callback),
            self.scenes.subscribe(callback),
            self.sensors.subscribe(callback),
            self.speakers.subscribe(callback),
        ]

        def unsubscribe() -> None:
            for unsub in unsubscribes:
                unsub()

        return unsubscribe

    async def request(self, method: str, path: str, **kwargs: Any) -> dict | list[dict]:
        """Make request on the api and return response data."""
        # A socket read timeout can be reset by traffic on other HTTP/2 streams.
        # Preserve aiohttp's per-request deadline independently of socket activity.
        timeout = kwargs.get("timeout", REQUEST_TIMEOUT)
        if isinstance(timeout, aiohttp.ClientTimeout):
            kwargs["timeout"] = httpx.Timeout(
                None,
                connect=timeout.sock_connect or timeout.connect,
                pool=timeout.connect,
                read=timeout.sock_read,
            )
            timeout = timeout.total
        elif isinstance(timeout, httpx.Timeout):
            timeout = None
        elif "timeout" in kwargs:
            kwargs["timeout"] = None

        retries = 0

        while retries < MAX_RETRIES:
            retries += 1

            if retries > 1:
                retry_wait = 0.25 * retries
                self.logger.debug(
                    "Got 503 or 429 error from Hue bridge, retry request in %s seconds",
                    retry_wait,
                )
                await asyncio.sleep(retry_wait)

            try:
                async with (
                    asyncio.timeout(timeout or None),
                    self.create_request(method, path, **kwargs) as resp,
                ):
                    await resp.aread()
            except httpx.TimeoutException as err:
                raise aiohttp.ServerTimeoutError(str(err)) from err
            except httpx.RemoteProtocolError as err:
                raise aiohttp.ServerDisconnectedError(str(err)) from err
            except httpx.NetworkError as err:
                raise aiohttp.ClientOSError(str(err)) from err
            except httpx.RequestError as err:
                raise aiohttp.ClientError(str(err)) from err

            if resp.status_code in (429, 503):
                continue
            if resp.status_code == 403:
                raise Unauthorized
            return _response_data(resp)

        raise BridgeBusy(
            f"{retries} requests to the bridge failed, "
            "its probably overloaded. Giving up."
        )

    @asynccontextmanager
    async def create_request(
        self, method: str, path: str, **kwargs: Any
    ) -> AsyncGenerator[httpx.Response, None]:
        """Stream an authenticated HTTPX response from the V2 bridge."""
        if self._client is None:
            self._client = httpx.AsyncClient(
                http2=True,
                verify=False,  # noqa: S501 - local Hue certificates aren't publicly trusted
                trust_env=False,
                timeout=httpx.Timeout(REQUEST_TIMEOUT, connect=30),
                # Limit sockets on HTTP/1.1, not concurrent HTTP/2 streams.
                limits=httpx.Limits(
                    max_connections=3, keepalive_expiry=IDLE_CONNECTION_TIMEOUT
                ),
            )

        url = f"https://{self._host}/{path}"
        headers = httpx.Headers(kwargs.pop("headers", None))
        headers["hue-application-key"] = self._app_key
        async with self._client.stream(method, url, headers=headers, **kwargs) as res:
            yield res

    async def __aenter__(self) -> Self:
        """Return Context manager."""
        await self.initialize()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exit context manager."""
        await self.close()

    async def _handle_connect_event(
        self,
        event_type: EventType,
        item: Any = None,  # noqa: ARG002
    ) -> None:
        """Handle (disconnect) event from the EventStream."""
        # pylint: disable=unused-argument
        if event_type == EventType.DISCONNECTED:
            # If we receive a disconnect event, we store the timestamp
            self._disconnect_timestamp = time.time()
        elif event_type == EventType.RECONNECTED:  # noqa: SIM102
            # if the time between the disconnect and reconnect is more than 1 minute,
            # we fetch the full state.
            if (time.time() - self._disconnect_timestamp) > 60:
                await self.fetch_full_state()

    async def fetch_full_state(self) -> None:
        """Fetch state on all controllers."""
        full_state = await self.request("get", "clip/v2/resource")
        await asyncio.gather(
            self._config.initialize(full_state),
            self._devices.initialize(full_state),
            self._lights.initialize(full_state),
            self._scenes.initialize(full_state),
            self._sensors.initialize(full_state),
            self._speakers.initialize(full_state),
            self._groups.initialize(full_state),
        )

    async def get_diagnostics(self) -> dict[str, Any]:
        """Return a dict with diagnostic information for debugging and support purposes."""
        result = {}
        subst_ids = {}

        def _replace_id(item: dict) -> None:
            """Replace ID with a random one for privacy reasons."""
            id_key = "id" if "id" in item else "rid"
            org_item_id = item[id_key]
            if org_item_id not in subst_ids:
                subst_ids[org_item_id] = f"redacted-{uuid4()}"
            new_id = subst_ids[org_item_id]
            item[id_key] = new_id

        # add full state to result
        full_state = await self.request("get", "clip/v2/resource")
        for item in full_state:
            _replace_id(item)
        result["full_state"] = full_state

        # add last event messages to result
        last_events = []
        for event in self._events.last_events:
            item = dict(event)
            if "id" in item or "rid" in item:
                _replace_id(item)
            last_events.append(item)
        result["events"] = last_events

        return result
