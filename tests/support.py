"""The real server on its own thread, beside albedo's fake Discord."""

import asyncio
import http.client
import json
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import Any

import jsonschema
from discord_fake_support import FakeDiscord

from earthshine.__main__ import run
from earthshine.config import load

OWNER, FRIEND, STRANGER = (
    "100000000000000001",
    "100000000000000002",
    "100000000000000003",
)
GUILD, GENERAL, QUIET, IGNORED, THREAD = (
    "200000000000000001",
    "300000000000000001",
    "300000000000000002",
    "300000000000000003",
    "400000000000000001",
)
SECRET = "s" * 40
META = "io.modelcontextprotocol"
MODERN = "2026-07-28"
SCHEMAS = Path(__file__).with_name("schemas")

type Json = dict[str, Any]


def _definitions(name: str) -> Json:
    return json.loads((SCHEMAS / name).read_text("utf-8"))["$defs"]


# The extension's own names win: its schema repeats the core's.
DEFINITIONS = _definitions("mcp-2026-07-28.json") | _definitions("events-beta.json")


def conforms(value: object, name: str) -> None:
    """`value` is what the published schema calls a `name`."""
    schema = {"$ref": f"#/$defs/{name}", "$defs": DEFINITIONS}
    jsonschema.Draft202012Validator(schema).validate(value)


def eventually[T](look: Callable[[], T], what: str, seconds: float = 8) -> T:
    deadline = time.monotonic() + seconds
    while not (found := look()):
        if time.monotonic() > deadline:
            raise TimeoutError(f"no {what} within {seconds}s")
        time.sleep(0.01)
    return found


def user(id: str, name: str, *, bot: bool = False) -> Json:
    return {"id": id, "username": name, "global_name": name.title(), "bot": bot}


KIM, SAM, EVE = user(OWNER, "kim"), user(FRIEND, "sam"), user(STRANGER, "eve")


class Discord(FakeDiscord):
    """Albedo's fake, with what `inspect` asks besides."""

    description = ""

    def _rest(
        self, method: str, target: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, Any]:
        path = target.removeprefix("/api/v10")
        if path == "/applications/@me":
            return 200, {
                "id": self.application_id,
                "flags": 1 << 19,
                "description": self.description,
            }
        if path == "/users/@me/guilds":
            return 200, list(self.guilds.values())
        if path.startswith("/guilds/") and path.endswith("/channels"):
            guild = path.split("/")[2]
            return 200, [
                c for c in self.channels.values() if c.get("guild_id") == guild
            ]
        return super()._rest(method, target, headers, body)


def fake_discord() -> FakeDiscord:
    fake = Discord(bot_username="ivy")
    fake.add_guild(
        GUILD,
        "Workshop",
        channels=[
            {"id": GENERAL, "name": "general"},
            {"id": QUIET, "name": "workshop"},
            {"id": IGNORED, "name": "elsewhere"},
        ],
        threads=[{"id": THREAD, "name": "a thread", "parent_id": GENERAL}],
    )
    for person in (KIM, SAM, EVE):
        fake.add_user(person["id"], person["username"], person["global_name"])
    return fake


CONFIG = """
[server]
port = {port}
discord_api = "{api}"

[bots.ivy]
token = {{ file = "token" }}
secret = {{ file = "secret" }}
owner = "{owner}"
debounce_ms = {debounce}
attach_from = ["shared"]
{bot}

[bots.ivy.people]
"{friend}" = {{ dm = true }}

[bots.ivy.channels]
"{general}" = {{ deliver = "interrupt" }}
"{quiet}" = {{ deliver = "after", mentions_only = true }}
{rest}
"""


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Server:
    def __init__(
        self,
        folder: Path,
        fake: FakeDiscord,
        *,
        debounce: int = 0,
        bot: str = "",
        rest: str = "",
    ) -> None:
        self.folder = folder
        self.fake = fake
        self.port = free_port()
        (folder / "token").write_text(fake.token)
        (folder / "secret").write_text(SECRET)
        self.write(debounce=debounce, bot=bot, rest=rest)
        self._cancel: Callable[..., object] = lambda: None
        self.start()

    def write(self, *, debounce: int = 0, bot: str = "", rest: str = "") -> None:
        text = CONFIG.format(
            port=self.port,
            api=self.fake.api_url,
            owner=OWNER,
            friend=FRIEND,
            general=GENERAL,
            quiet=QUIET,
            debounce=debounce,
            bot=bot,
            rest=rest,
        )
        (self.folder / "config.toml").write_text(text)

    # -- lifecycle ------------------------------------------------------------

    def start(self) -> None:
        """Run it, and return once the bot is online and knows its server."""
        started = threading.Event()

        async def main() -> None:
            task = asyncio.current_task()
            assert task is not None
            stop = asyncio.get_running_loop().call_soon_threadsafe
            self._cancel = partial(stop, task.cancel)
            started.set()
            await run(load(self.folder / "config.toml"))

        def thread() -> None:
            with asyncio.Runner() as runner, suppress(asyncio.CancelledError):
                runner.run(main())

        self._thread = threading.Thread(target=thread, daemon=True)
        self._thread.start()
        started.wait(5)
        self.until_online()

    def until_online(self) -> None:
        def named() -> bool:
            try:
                listed = self.call("channels")["channels"]
            except ConnectionError:
                return False
            return all(channel["name"] for channel in listed)

        eventually(named, "bot online")

    def stop(self) -> None:
        if self._thread.is_alive():
            self._cancel()
            self._thread.join(10)
            assert not self._thread.is_alive()

    def restart(self) -> None:
        self.stop()
        self.start()

    # -- asking ---------------------------------------------------------------

    def http(
        self, method: str, body: object = None, path: str = "/mcp", **headers: str
    ) -> tuple[int, dict[str, str], Any]:
        """One request, as status, headers and decoded body."""
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        sent = {"Authorization": f"Bearer {SECRET}"} | {
            name.replace("_", "-"): value for name, value in headers.items()
        }
        data = body if isinstance(body, (bytes, type(None))) else json.dumps(body)
        try:
            connection.request(method, path, data, sent)
            response = connection.getresponse()
            raw = response.read()
        finally:
            connection.close()
        found = {name.lower(): value for name, value in response.getheaders()}
        return response.status, found, json.loads(raw) if raw else None

    def request(self, method: str, **params: Any) -> tuple[Json, dict[str, str]]:
        """A current-revision request, as its body and headers."""
        meta = {
            f"{META}/protocolVersion": MODERN,
            f"{META}/clientInfo": {"name": "tests", "version": "1"},
            f"{META}/clientCapabilities": {},
        }
        headers = {"MCP_Protocol_Version": MODERN, "Mcp_Method": method}
        if "name" in params:
            headers["Mcp_Name"] = params["name"]
        body = {
            "jsonrpc": "2.0",
            "id": 7,
            "method": method,
            "params": {**params, "_meta": meta},
        }
        return body, headers

    def rpc(self, method: str, **params: Any) -> Json:
        """The whole response to a current-revision request."""
        body, headers = self.request(method, **params)
        return self.http("POST", body, **headers)[2]

    def result(self, method: str, **params: Any) -> Json:
        answer = self.rpc(method, **params)
        assert "result" in answer, answer
        return answer["result"]

    def call(self, tool: str, **arguments: Any) -> Any:
        """A tool's structured result."""
        result = self.result("tools/call", name=tool, arguments=arguments)
        assert not result.get("isError"), result
        return result.get("structuredContent", result["content"])

    def refusal(self, tool: str, **arguments: Any) -> str:
        """What the agent is told when a tool will not."""
        result = self.result("tools/call", name=tool, arguments=arguments)
        assert result["isError"] is True, result
        return result["content"][0]["text"]

    def poll(
        self, cursor: str | None = None, name: str = "message.received", **more: Any
    ) -> Json:
        return self.result("events/poll", name=name, cursor=cursor, **more)

    def heard(self, cursor: str | None, count: int = 1, **more: Any) -> list[Json]:
        """The data of the next `count` events after `cursor`."""

        def look() -> list[Json]:
            events = self.poll(cursor, **more)["events"]
            return events if len(events) >= count else []

        return [event["data"] for event in eventually(look, f"{count} events")]

    def now(self, name: str = "message.received") -> str:
        return self.poll(name=name)["cursor"]


class Stream:
    """An open event stream, read message by message."""

    def __init__(
        self, server: Server, method: str = "events/stream", **params: Any
    ) -> None:
        body, headers = server.request(method, **params)
        self.connection = http.client.HTTPConnection(
            "127.0.0.1", server.port, timeout=10
        )
        sent = {name.replace("_", "-"): value for name, value in headers.items()}
        sent["Authorization"] = f"Bearer {SECRET}"
        self.connection.request("POST", "/mcp", json.dumps(body), sent)
        self.response = self.connection.getresponse()
        self.messages = self._read()

    def _read(self) -> Iterator[Json]:
        for line in self.response:
            if line.startswith(b"data: "):
                yield json.loads(line[6:])

    def next(self) -> Json:
        return next(self.messages)

    def close(self) -> None:
        self.response.close()
        self.connection.close()
