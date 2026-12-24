# Aiohue

## Asynchronous library to control Philips Hue

Requires Python 3.11+ and uses asyncio.

For usage examples, see the examples folder.

## Hue Bridge version

This library supports both the new style V2 API (only available on V2 bridges) and the old style V1 API.
The biggest advantage of the V2 API is that it supports event based updates so polling is not required.

`HueBridgeV2` uses one HTTPX client per bridge. When the bridge supports HTTP/2,
commands and the event stream share a TLS connection. A read-only request for
the bridge resource every minute checks that connection without changing any
bridge resources. This checks connectivity, not delivery of individual events.
On HTTP/1.1 the stream has its own connection, so aiohue still creates or
renames an away geofence client to trigger a heartbeat event.

`HueBridgeV2.request()` still returns the Hue response data and raises Hue or
aiohttp exceptions. The lower-level `create_request()` context manager now
yields a streaming `httpx.Response`: use `response.aiter_lines()` for events
or `await response.aread()` before calling `response.json()`.
V1, discovery and app-key creation continue to use aiohttp.

## Contribution guidelines

Object hierarchy and property/method names should match the Philips Hue API.
