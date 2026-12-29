"""A small HTTP/1.1 server: one JSON body in, one JSON body or event stream out."""

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from http import HTTPStatus

MAX_HEAD_BYTES = 64 * 1024
MAX_BODY_BYTES = 1024 * 1024
# How long a client may take over a request, or sit on an idle connection.
READ_SECONDS = 75.0

log = logging.getLogger(__name__)


class BadRequest(Exception):
    def __init__(self, status: HTTPStatus) -> None:
        super().__init__(status.phrase)
        self.status = status


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    # Names are lowercase. A header sent twice is refused.
    headers: Mapping[str, str]
    body: bytes


class Reply:
    """What goes back for one request."""

    def __init__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._reader = reader
        self._writer = writer
        self.reusable = True
        self.started = False

    def _head(self, status: int, headers: Mapping[str, str]) -> None:
        self.started = True
        lines = [f"HTTP/1.1 {status} {HTTPStatus(status).phrase}"]
        lines += [f"{name}: {value}" for name, value in headers.items()]
        self._writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))

    async def send(
        self,
        status: int,
        body: object = None,
        headers: Mapping[str, str] = frozendict(),
    ) -> None:
        """A whole response, with `body` as JSON unless it is None."""
        data = b"" if body is None else json.dumps(body).encode()
        kind = {} if body is None else {"Content-Type": "application/json"}
        self._head(status, {**kind, "Content-Length": str(len(data)), **headers})
        self._writer.write(data)
        await self._writer.drain()

    @contextlib.asynccontextmanager
    async def stream(self) -> AsyncGenerator[Callable[[object], Awaitable[None]]]:
        """An event stream. Leaving the block ends it, and a client that hangs up
        cancels the block."""
        # Nothing follows a stream here, and closing is how both sides end one.
        self.reusable = False
        self._head(
            200,
            {
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
                "Connection": "close",
            },
        )
        owner = asyncio.current_task()
        assert owner is not None

        async def send(message: object) -> None:
            self._writer.write(b"data: " + json.dumps(message).encode() + b"\n\n")
            await self._writer.drain()

        async def watch() -> None:
            with contextlib.suppress(ConnectionError):
                while await self._reader.read(4096):
                    pass
            owner.cancel()

        watcher = asyncio.create_task(watch())
        try:
            yield send
        except asyncio.CancelledError:
            # Hung up on: the request is over, but this task was not told to stop.
            if not watcher.done() or watcher.cancelled() or owner.uncancel():
                raise
        finally:
            watcher.cancel()


type Handler = Callable[[Request, Reply], Awaitable[None]]


async def _chunked(reader: asyncio.StreamReader) -> bytes:
    body = b""
    while True:
        line = await reader.readline()
        try:
            size = int(line.split(b";")[0], 16)
        except ValueError:
            raise BadRequest(HTTPStatus.BAD_REQUEST) from None
        if len(body) + size > MAX_BODY_BYTES:
            raise BadRequest(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
        if not size:
            while (await reader.readline()).strip():
                pass
            return body
        body += await reader.readexactly(size)
        await reader.readexactly(2)


async def _body(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, headers: dict[str, str]
) -> bytes:
    if headers.get("expect", "").lower() == "100-continue":
        writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
    length = headers.get("content-length", "0")
    if "transfer-encoding" in headers:
        # A request framed both ways is read differently by different proxies.
        chunked = headers["transfer-encoding"].lower() == "chunked"
        if not chunked or "content-length" in headers:
            raise BadRequest(HTTPStatus.BAD_REQUEST)
        return await _chunked(reader)
    if not (length.isascii() and length.isdecimal()):
        raise BadRequest(HTTPStatus.BAD_REQUEST)
    if int(length) > MAX_BODY_BYTES:
        raise BadRequest(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
    return await reader.readexactly(int(length))


async def _request(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> tuple[Request, bool]:
    """The next request, and whether the client keeps the connection after it."""
    head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
    first, *lines = head[:-4].split("\r\n")
    match first.split(" "):
        case [method, target, "HTTP/1.1" | "HTTP/1.0" as version]:
            pass
        case _:
            raise BadRequest(HTTPStatus.BAD_REQUEST)
    headers: dict[str, str] = {}
    for line in lines:
        name, colon, value = line.partition(":")
        name = name.lower()
        if not colon or not name or name != name.strip() or name in headers:
            raise BadRequest(HTTPStatus.BAD_REQUEST)
        headers[name] = value.strip(" \t")
    body = await _body(reader, writer, headers)
    keeps = version == "HTTP/1.1" and headers.get("connection", "").lower() != "close"
    return Request(method, target.partition("?")[0], headers, body), keeps


async def _serve(
    handler: Handler, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    keeps = True
    while keeps:
        reply = Reply(reader, writer)
        try:
            async with asyncio.timeout(READ_SECONDS):
                request, keeps = await _request(reader, writer)
        except BadRequest as error:
            await reply.send(error.status, headers={"Connection": "close"})
            return
        except asyncio.LimitOverrunError:
            status = HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE
            await reply.send(status, headers={"Connection": "close"})
            return
        await handler(request, reply)
        keeps = keeps and reply.reusable


async def listen(handler: Handler, host: str, port: int) -> asyncio.Server:
    async def accept(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await _serve(handler, reader, writer)
        except asyncio.IncompleteReadError, TimeoutError, ConnectionError:
            # The client left, or never finished asking.
            pass
        except Exception:
            log.exception("a request failed")
        finally:
            writer.close()

    return await asyncio.start_server(accept, host, port, limit=MAX_HEAD_BYTES)
