"""The MCP endpoint: tools for speaking, and the Events extension for listening.

Protocol revision 2026-07-28 puts its version and capabilities in every request
and keeps no session. Older clients open with `initialize`, and get the same
tools without events, which that revision introduced. Both are served without
keeping anything about the client.
"""

import asyncio
import base64
import binascii
import contextlib
import hmac
import json
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Generator, Sequence
from typing import Any

from earthshine import messages, tools
from earthshine.bot import Bot
from earthshine.config import SOURCE, VERSION
from earthshine.ledger import Event
from earthshine.web import Reply, Request

MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26")
META = "io.modelcontextprotocol"
EVENTS = f"{META}/events"
SERVER_INFO = {
    "name": "earthshine",
    "title": "Discord",
    "version": VERSION,
    "websiteUrl": SOURCE,
}

PARSE_ERROR, INVALID_REQUEST = -32700, -32600
METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32601, -32602, -32603
HEADER_MISMATCH, UNSUPPORTED_VERSION = -32020, -32022
NOT_FOUND, RESOURCE_EXHAUSTED = -32023, -32025

# Tools and event types change only with a release, so a client may keep them.
CACHE = {"ttlMs": 3_600_000, "cacheScope": "public"}
NEXT_POLL_MS = 2000
PAGE_EVENTS = 50
HEARTBEAT_MS, HEARTBEAT_BOUNDS = 30_000, (5_000, 60_000)
MAX_STREAMS = 64

log = logging.getLogger(__name__)

type Message = dict[str, Any]

EVENT_TYPES: list[Message] = [
    {
        "name": "message.received",
        "title": "Message received",
        "description": (
            "Someone said something the bot listens to. A burst arrives together, "
            "once its channel has gone quiet."
        ),
        "delivery": ["push", "poll"],
        "payloadSchema": messages.MESSAGE_SCHEMA,
    },
    {
        "name": "reaction.added",
        "title": "Reaction added",
        "description": "Someone reacted to a message where the bot listens.",
        "delivery": ["push", "poll"],
        "payloadSchema": messages.REACTION_SCHEMA,
    },
]
for _type in EVENT_TYPES:
    _type["inputSchema"] = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }


class RpcError(Exception):
    def __init__(
        self, code: int, message: str, data: object = None, *, status: int = 200
    ) -> None:
        super().__init__(message)
        self.status = status
        self.body: Message = {"code": code, "message": message}
        if data is not None:
            self.body["data"] = data


def _malformed(message: str) -> RpcError:
    return RpcError(INVALID_PARAMS, message, status=400)


def _mismatch(message: str) -> RpcError:
    return RpcError(HEADER_MISMATCH, f"Header mismatch: {message}", status=400)


def _named(value: str) -> str:
    """A header value, out of the Base64 form an unsafe name travels in."""
    if value.startswith("=?base64?") and value.endswith("?="):
        try:
            return base64.b64decode(value[9:-2], validate=True).decode()
        except binascii.Error, UnicodeDecodeError:
            raise _mismatch("Mcp-Name is not valid Base64") from None
    return value


def _optional_int(params: Message, key: str, low: int = 0) -> int | None:
    value = params.get(key)
    if value is None:
        return None
    if type(value) is not int or value < low:
        raise RpcError(INVALID_PARAMS, f"{key} must be an integer of at least {low}")
    return value


def _occurrence(event: Event) -> Message:
    return {
        "eventId": event.event_id,
        "name": event.name,
        "timestamp": messages.utc_time(event.sent),
        "data": event.data,
    }


class Endpoint:
    """Serves every bot at `/mcp`. The bearer token says which one is asked."""

    def __init__(self, bots: Sequence[Bot]) -> None:
        self.bots = bots
        self.closing = False
        self._streams: Counter[str] = Counter()

    def close(self) -> None:
        """End every open stream properly instead of dropping it."""
        self.closing = True
        for bot in self.bots:
            bot.published.give()

    def _bot(self, request: Request) -> Bot | None:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        # Compare with every secret, so the time taken says nothing.
        matches = [
            bot
            for bot in self.bots
            if hmac.compare_digest(token.strip().encode(), bot.config.secret.encode())
        ]
        return matches[0] if matches and scheme.lower() == "bearer" else None

    async def handle(self, request: Request, reply: Reply) -> None:
        if request.path != "/mcp":
            await reply.send(404)
        elif "origin" in request.headers:
            # Agents are programs. Only a browser sends this, and none belongs here.
            await reply.send(403)
        elif (bot := self._bot(request)) is None:
            await reply.send(401, headers={"WWW-Authenticate": "Bearer"})
        elif request.method != "POST":
            await reply.send(405, headers={"Allow": "POST"})
        else:
            await self._answer(bot, request, reply)

    async def _answer(self, bot: Bot, request: Request, reply: Reply) -> None:
        id: object = None
        try:
            message = _parse(request.body)
            id = message.get("id")
            if "id" not in message:
                await reply.send(202)
                return
            await self._dispatch(bot, request, message, reply)
        except RpcError as error:
            await self._refuse(reply, id, error)
        except ConnectionError:
            raise
        except Exception:
            log.exception("a request for %s failed", bot.name)
            if not reply.started:
                error = RpcError(INTERNAL_ERROR, "Internal error", status=500)
                await self._refuse(reply, id, error)

    async def _refuse(self, reply: Reply, id: object, error: RpcError) -> None:
        known = {} if id is None else {"id": id}
        body = {"jsonrpc": "2.0", **known, "error": error.body}
        await reply.send(error.status, body)

    async def _dispatch(
        self, bot: Bot, request: Request, message: Message, reply: Reply
    ) -> None:
        method, params = message["method"], message["params"]
        modern = _is_modern(request, method, params)
        if modern:
            _check_modern(request, method, params)
        streams: dict[str, Callable[..., Awaitable[None]]] = {
            "events/stream": self._stream,
            "subscriptions/listen": self._listen,
        }
        if modern and method in streams:
            await streams[method](bot, message["id"], params, reply)
            return
        answers = MODERN_METHODS if modern else LEGACY_METHODS
        if method not in answers:
            status = 404 if modern else 200
            raise RpcError(
                METHOD_NOT_FOUND, f"Method not found: {method}", status=status
            )
        result = answers[method](bot, params)
        if isinstance(result, Awaitable):
            result = await result
        if modern:
            result = _complete(result)
        await reply.send(200, {"jsonrpc": "2.0", "id": message["id"], "result": result})

    async def _stream(
        self, bot: Bot, id: object, params: Message, reply: Reply
    ) -> None:
        """Push one event type until the client hangs up."""
        name = _event_type(params)
        page = bot.ledger.page(
            bot.name,
            name,
            _cursor(params),
            limit=PAGE_EVENTS,
            max_age_ms=_optional_int(params, "maxAgeMs"),
        )
        low, high = HEARTBEAT_BOUNDS
        asked = _optional_int(params, "heartbeatMs", 1) or HEARTBEAT_MS
        beat = max(low, min(asked, high))
        with self._one_more_stream(bot):
            async with reply.stream() as send:
                notify = _notifier(send, id)
                await notify(
                    "active",
                    cursor=page.start,
                    truncated=page.truncated,
                    heartbeatMs=beat,
                )
                clock = asyncio.get_running_loop().time
                heard = clock()
                while not self.closing:
                    for event in page.events:
                        cursor = bot.ledger.cursor(event.seq)
                        await notify("event", **_occurrence(event), cursor=cursor)
                        heard = clock()
                    left = heard + beat / 1000 - clock()
                    if left <= 0:
                        await notify("heartbeat", cursor=page.cursor)
                        heard = clock()
                    elif not page.more:
                        await bot.published.wait(left)
                    page = bot.ledger.page(
                        bot.name, name, page.cursor, limit=PAGE_EVENTS
                    )
                await send(_closed(id))

    @contextlib.contextmanager
    def _one_more_stream(self, bot: Bot) -> Generator[None]:
        if self._streams[bot.name] >= MAX_STREAMS:
            limit = {"limit": "subscriptions", "max": MAX_STREAMS}
            raise RpcError(RESOURCE_EXHAUSTED, "Too many open subscriptions", limit)
        self._streams[bot.name] += 1
        try:
            yield
        finally:
            self._streams[bot.name] -= 1

    async def _listen(
        self, bot: Bot, id: object, params: Message, reply: Reply
    ) -> None:
        """Agree to no change notifications, because nothing here changes, and
        hold the stream open as the protocol asks."""
        if not isinstance(params.get("notifications"), dict):
            raise _malformed("notifications must be an object")
        async with reply.stream() as send:
            await send(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/subscriptions/acknowledged",
                    "params": {"notifications": {}, "_meta": _subscription(id)},
                }
            )
            while not self.closing:
                await bot.published.wait()
            await send(_closed(id))


type Send = Callable[[object], Awaitable[None]]


def _subscription(id: object) -> Message:
    return {f"{META}/subscriptionId": id}


def _notifier(send: Send, id: object) -> Callable[..., Awaitable[None]]:
    async def notify(kind: str, **params: object) -> None:
        method = f"notifications/events/{kind}"
        params["_meta"] = _subscription(id)
        await send({"jsonrpc": "2.0", "method": method, "params": params})

    return notify


def _closed(id: object) -> Message:
    """The response a stream ends with when the server is the one to end it."""
    result = {"resultType": "complete", "_meta": _subscription(id)}
    return {"jsonrpc": "2.0", "id": id, "result": result}


# -- reading a request -------------------------------------------------------


def _parse(body: bytes) -> Message:
    try:
        message = json.loads(body)
    except ValueError:
        raise RpcError(PARSE_ERROR, "Parse error", status=400) from None
    match message:
        case {"jsonrpc": "2.0", "method": str(), **rest} if type(rest.get("id", 0)) in (
            int,
            str,
        ) and isinstance(rest.get("params", {}), dict):
            return {"params": {}, **message}
    raise RpcError(INVALID_REQUEST, "Invalid Request", status=400)


def _version(request: Request, params: Message) -> tuple[str | None, str | None]:
    """The revision a request names in its header, and in its body."""
    meta = params.get("_meta")
    body = meta.get(f"{META}/protocolVersion") if isinstance(meta, dict) else None
    return request.headers.get("mcp-protocol-version"), body


def _is_modern(request: Request, method: str, params: Message) -> bool:
    header, body = _version(request, params)
    # An older client opens with `initialize` before any version is agreed, so
    # only a version in the body says otherwise there.
    named = body if method == "initialize" else body or header
    return named is not None and named not in LEGACY


def _check_modern(request: Request, method: str, params: Message) -> None:
    """Hold a request to what the current revision requires of every one."""
    header, body = _version(request, params)
    if header and body and header != body:
        raise _mismatch(f"MCP-Protocol-Version {header!r} is not {body!r}")
    if (body or header) != MODERN:
        versions = {"supported": [MODERN, *LEGACY], "requested": body or header}
        raise RpcError(
            UNSUPPORTED_VERSION, "Unsupported protocol version", versions, status=400
        )
    if header is None:
        raise _mismatch("MCP-Protocol-Version is missing")
    if body is None:
        raise _malformed(f"_meta needs {META}/protocolVersion")
    if not isinstance(params["_meta"].get(f"{META}/clientCapabilities"), dict):
        raise _malformed(f"_meta needs {META}/clientCapabilities")
    if (said := request.headers.get("mcp-method")) != method:
        raise _mismatch(f"Mcp-Method {said!r} is not {method!r}")
    if method in ("tools/call", "events/poll", "events/stream"):
        said = _named(request.headers.get("mcp-name", ""))
        if said != params.get("name"):
            raise _mismatch(f"Mcp-Name {said!r} is not {params.get('name')!r}")


def _event_type(params: Message) -> str:
    """The subscribed type's name, once its arguments are known to fit."""
    for kind in EVENT_TYPES:
        if kind["name"] == params.get("name"):
            try:
                tools.check(params.get("arguments") or {}, kind["inputSchema"])
            except tools.InvalidArguments as error:
                raise RpcError(INVALID_PARAMS, str(error)) from None
            return kind["name"]
    raise RpcError(NOT_FOUND, "Unknown event type", {"kind": "event"})


def _cursor(params: Message) -> str | None:
    cursor = params.get("cursor")
    if cursor is not None and not isinstance(cursor, str):
        raise RpcError(INVALID_PARAMS, "cursor must be a string or null")
    return cursor


# -- answers -----------------------------------------------------------------


def _complete(result: Message) -> Message:
    info = {"_meta": {f"{META}/serverInfo": SERVER_INFO}}
    return {"resultType": "complete", **result, **info}


def _initialize(_: Bot, params: Message) -> Message:
    asked = params.get("protocolVersion")
    return {
        "protocolVersion": asked if asked in LEGACY else LEGACY[0],
        "capabilities": {"tools": {}},
        "serverInfo": SERVER_INFO,
        "instructions": tools.INSTRUCTIONS,
    }


def _ping(_: Bot, __: Message) -> Message:
    return {}


def _discover(_: Bot, __: Message) -> Message:
    return {
        "supportedVersions": [MODERN, *LEGACY],
        "capabilities": {"tools": {}, "extensions": {EVENTS: {}}},
        "instructions": tools.INSTRUCTIONS,
        **CACHE,
    }


def _list_tools(_: Bot, __: Message) -> Message:
    return {"tools": [tool.described() for tool in tools.TOOLS]}


def _list_tools_modern(bot: Bot, params: Message) -> Message:
    return {**_list_tools(bot, params), **CACHE}


async def _call_tool(bot: Bot, params: Message) -> Message:
    tool = tools.BY_NAME.get(str(params.get("name")))
    if tool is None:
        raise RpcError(INVALID_PARAMS, f"Unknown tool: {params.get('name')}")
    try:
        arguments = tools.check(params.get("arguments") or {}, tool.schema)
    except tools.InvalidArguments as error:
        # The model can fix this one, so it gets to read it.
        text = {"type": "text", "text": str(error)}
        return {"content": [text], "isError": True}
    return await tools.call(bot, tool, arguments)


def _list_events(_: Bot, __: Message) -> Message:
    return {"events": EVENT_TYPES}


def _poll(bot: Bot, params: Message) -> Message:
    asked = _optional_int(params, "maxEvents", 1) or PAGE_EVENTS
    page = bot.ledger.page(
        bot.name,
        _event_type(params),
        _cursor(params),
        limit=min(asked, PAGE_EVENTS),
        max_age_ms=_optional_int(params, "maxAgeMs"),
    )
    return {
        "events": [_occurrence(event) for event in page.events],
        "cursor": page.cursor,
        "truncated": page.truncated,
        "hasMore": page.more,
        "nextPollMs": NEXT_POLL_MS,
    }


type Answer = Callable[[Bot, Message], Message | Awaitable[Message]]

LEGACY_METHODS: dict[str, Answer] = {
    "initialize": _initialize,
    "ping": _ping,
    "tools/list": _list_tools,
    "tools/call": _call_tool,
}
MODERN_METHODS: dict[str, Answer] = {
    "server/discover": _discover,
    "tools/list": _list_tools_modern,
    "tools/call": _call_tool,
    "events/list": _list_events,
    "events/poll": _poll,
}
