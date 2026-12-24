"""Handle connecting to the HUE Eventstream and distribute events."""

import asyncio
from collections import deque
from collections.abc import Callable, Coroutine
from enum import Enum
from inspect import iscoroutinefunction
import json
import random
import string
from typing import TYPE_CHECKING, Any, TypedDict

from aiohttp import ClientError
import httpx

from aiohue.errors import AiohueException, InvalidAPIVersion, InvalidEvent, Unauthorized
from aiohue.v2.models.geofence_client import GeofenceClientPost, GeofenceClientPut
from aiohue.v2.models.resource import ResourceTypes

if TYPE_CHECKING:
    from aiohue.v2 import HueBridgeV2


CONNECTION_TIMEOUT = 90  # 90 seconds
KEEPALIVE_INTERVAL = 60  # every minute


class EventStreamStatus(Enum):
    """Status options of EventStream."""

    CONNECTING = 0
    CONNECTED = 1
    DISCONNECTED = 2


class HueEvent(TypedDict):
    """Hue Event message as emitted by the EventStream."""

    id: str  # UUID
    creationtime: str
    type: str  # = EventType (add, update, delete)
    # data contains a list with (partial) resource objects
    # in case of add or update this is a full or partial resource object
    # in case of delete this will include only the
    # ResourceIndentifier (type and id) of the deleted object
    data: list[dict]


class EventType(Enum):
    """Enum with possible Events."""

    # resource events match those emitted by Hue eventstream
    RESOURCE_ADDED = "add"
    RESOURCE_UPDATED = "update"
    RESOURCE_DELETED = "delete"
    # connection events emitted by (this) events controller
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    RECONNECTED = "reconnected"


EventCallBackType = Callable[[EventType, dict | None], Coroutine[Any, Any, None] | None]
EventSubscriptionType = tuple[
    EventCallBackType,
    tuple[EventType, ...] | None,
    tuple[ResourceTypes, ...] | None,
]


class EventStream:
    """Holds the connection to the HUE Clip EventStream."""

    def __init__(self, bridge: "HueBridgeV2") -> None:
        """Initialize instance."""
        self._bridge = bridge
        self._event_queue: asyncio.Queue[HueEvent] = asyncio.Queue()
        self._last_event_id = ""
        self._status = EventStreamStatus.DISCONNECTED
        self._bg_tasks: list[asyncio.Task[None]] = []
        self._subscribers: list[EventSubscriptionType] = []
        self._logger = bridge.logger.getChild("events")
        self._event_history: deque[HueEvent] = deque(maxlen=25)

    @property
    def connected(self) -> bool:
        """Return bool if we're connected."""
        return self._status == EventStreamStatus.CONNECTED

    @property
    def status(self) -> EventStreamStatus:
        """Return connection status."""
        return self._status

    @property
    def last_events(self) -> deque[HueEvent]:
        """Return the recent event history."""
        return self._event_history

    async def initialize(self) -> None:
        """
        Start listening for events.

        Starts the connection to the Hue Eventstream and collect events.
        Connection will be auto-reconnected if it gets lost.
        """
        assert len(self._bg_tasks) == 0
        self._bg_tasks.append(asyncio.create_task(self.__event_reader()))
        self._bg_tasks.append(asyncio.create_task(self.__event_processor()))
        for task in self._bg_tasks:
            task.add_done_callback(self.__task_done)

    def __task_done(self, task: asyncio.Task[None]) -> None:
        """Report terminal failures as soon as a background task exits."""
        if not task.cancelled() and (error := task.exception()) is not None:
            self._logger.error("EventStream task failed", exc_info=error)

    async def stop(self) -> None:
        """Stop listening for events."""
        self._status = EventStreamStatus.DISCONNECTED
        for task in self._bg_tasks:
            task.cancel()
        await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        self._bg_tasks.clear()

    def subscribe(
        self,
        callback: EventCallBackType,
        event_filter: EventType | tuple[EventType, ...] | None = None,
        resource_filter: ResourceTypes | tuple[ResourceTypes, ...] | None = None,
    ) -> Callable:
        """
        Subscribe to events emitted by the Hue bridge for resources.

        Parameters:
            - `callback` - callback function to call when an event emits.
            - `event_filter` - Optionally provide an EventType as filter.
            - `resource_filter` - Optionally provide a ResourceType as filter.

        Returns:
            function to unsubscribe.
        """
        if event_filter is not None and not isinstance(event_filter, tuple):
            event_filter = (event_filter,)
        if resource_filter is not None and not isinstance(resource_filter, tuple):
            resource_filter = (resource_filter,)
        subscription = (callback, event_filter, resource_filter)

        def unsubscribe() -> None:
            self._subscribers.remove(subscription)

        self._subscribers.append(subscription)
        return unsubscribe

    def emit(self, event_type: EventType, data: dict | None = None) -> None:
        """Emit event to all listeners."""
        for callback, event_filter, resource_filter in self._subscribers:
            if event_filter is not None and event_type not in event_filter:
                continue
            if (
                data is not None
                and resource_filter is not None
                and ResourceTypes(data.get("type")) not in resource_filter
            ):
                continue
            if iscoroutinefunction(callback):
                asyncio.create_task(callback(event_type, data))
            else:
                callback(event_type, data)

    async def __event_reader(self) -> None:
        """

        Read incoming SSE messages and put them in a Queue to be processed.

        Background task that keeps (re)connecting until stopped.

        https://html.spec.whatwg.org/multipage/server-sent-events.html#event-stream-interpretation
        """
        self._status = EventStreamStatus.CONNECTING
        connect_attempts = 0

        while True:
            connect_attempts += 1
            headers = {"Accept": "text/event-stream", "Cache-Control": "no-cache"}
            if self._last_event_id:
                headers["last-event-id"] = self._last_event_id
            try:
                async with self._bridge.create_request(
                    "get",
                    "eventstream/clip/v2",
                    timeout=CONNECTION_TIMEOUT,
                    headers=headers,
                ) as resp:
                    if resp.status_code == 404:
                        raise InvalidAPIVersion
                    if resp.status_code == 403:
                        raise Unauthorized
                    resp.raise_for_status()
                    self._status = EventStreamStatus.CONNECTED
                    if connect_attempts == 1:
                        self.emit(EventType.CONNECTED)
                    else:
                        self.emit(EventType.RECONNECTED)
                    connect_attempts = 1  # reset on successful connect
                    self._logger.debug("Connected to EventStream")
                    await self.__read_stream(resp)
            except (httpx.HTTPError, TimeoutError) as err:
                self._logger.debug("Error reading EventStream: %s", err)
            finally:
                self._status = EventStreamStatus.DISCONNECTED

            # if we reach this point, the connection was lost
            self.emit(EventType.DISCONNECTED)

            reconnect_wait = min(2 * connect_attempts, 600)
            self._logger.debug(
                "Disconnected from EventStream"
                " - Reconnect will be attempted in %s seconds",
                reconnect_wait,
            )
            # every 10 failed connect attempts log warning
            if connect_attempts % 10 == 0:
                self._logger.warning(
                    "%s Attempts to (re)connect to bridge failed"
                    " - This might be an indication of connection issues.",
                    connect_attempts,
                )
            self._status = EventStreamStatus.CONNECTING
            await asyncio.sleep(reconnect_wait)

    async def __read_stream(self, response: httpx.Response) -> None:
        """Keep the heartbeat scoped to the negotiated stream, including on reconnect."""
        keepalive = asyncio.create_task(self.__keepalive(response.http_version))
        keepalive.add_done_callback(self.__task_done)
        try:
            async for line in response.aiter_lines():
                self.__parse_message(line)
        finally:
            keepalive.cancel()
            await asyncio.gather(keepalive, return_exceptions=True)

    async def __event_processor(self) -> None:
        """Process incoming Hue events on the Queue and distribute those."""
        while True:
            event: HueEvent = await self._event_queue.get()
            # each clip event has array of updated/added/deleted objects in data property
            # we fire an event for each object that was added/updated/deleted
            for item in event["data"]:
                self.emit(EventType(event["type"]), item)

    def __parse_message(self, msg: str) -> None:
        """Parse a plain message string as received from EventStream."""
        try:
            line = msg.strip()
            if not line or ":" not in line:
                return
            key, value = line.split(":", 1)
            if not key:
                return
            if key == "id":
                self._last_event_id = value.removeprefix(" ")
                return
            if key == "data":
                # events is array with multiple events
                events: list[HueEvent] = json.loads(value)
                for event in events:
                    if event.get("type") not in ["add", "update", "delete"]:
                        raise InvalidEvent(f"Received invalid event {event}")
                    self._event_queue.put_nowait(event)
                    self._event_history.append(event)
                return
            if key != "data":
                self._logger.debug("Received unexpected message: %s - %s", key, value)
        except Exception as exc:  # pylint: disable=broad-except
            self._logger.warning(
                "Unable to parse Event message: %s", line, exc_info=exc
            )

    async def __keepalive(self, http_version: str) -> None:
        """Keep the stream's connection active so a read timeout detects a dead bridge."""
        while True:
            await asyncio.sleep(KEEPALIVE_INTERVAL)
            if not self.connected:
                return
            try:
                if http_version == "HTTP/2":
                    # HTTPX has no PING API. A GET uses the same multiplexed socket.
                    async with (
                        asyncio.timeout(CONNECTION_TIMEOUT - KEEPALIVE_INTERVAL),
                        self._bridge.create_request(
                            "get", "clip/v2/resource/bridge"
                        ) as resp,
                    ):
                        await resp.aread()
                        resp.raise_for_status()
                else:
                    await self.__geofence_keepalive()
            except (httpx.HTTPError, ClientError, TimeoutError, AiohueException) as err:
                self._logger.debug("Error while sending keepalive: %s", err)

    async def __geofence_keepalive(self) -> None:
        """Trigger an event on HTTP/1.1, where SSE has a dedicated socket."""
        prefix = "aiohue_"
        geofence = self._bridge.sensors.geofence_client
        for client in geofence.items:
            if client.name.startswith(prefix):
                suffix = "".join(
                    random.choice(string.ascii_lowercase) for _ in range(10)
                )
                await geofence.update(
                    client.id,
                    GeofenceClientPut(name=f"{prefix}{suffix}", is_at_home=False),
                )
                return
        await geofence.create(GeofenceClientPost(name=prefix, is_at_home=False))
