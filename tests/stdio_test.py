"""The endpoint over stdio, as a client that starts it gets it."""

import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from discord_fake_support import FakeDiscord
from support import GENERAL, KIM, SECRET, Json, Server, conforms, free_port

ROOT = Path(__file__).parents[1]


class Client:
    """A process on the other end of a pipe, spoken to in lines."""

    def __init__(self, folder: Path, bot: str = "ivy") -> None:
        config = str(folder / "config.toml")
        self.process = subprocess.Popen(
            [sys.executable, "-m", "earthshine", "--config", config, "stdio", bot],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def say(self, message: object) -> None:
        text = message if isinstance(message, bytes) else json.dumps(message).encode()
        assert self.process.stdin
        self.process.stdin.write(text + b"\n")
        self.process.stdin.flush()

    def hear(self) -> Json:
        assert self.process.stdout
        return json.loads(self.process.stdout.readline())

    def end(self) -> tuple[int, bytes]:
        """Its exit status, and what it wrote to stderr."""
        _, errors = self.process.communicate(timeout=20)
        return self.process.returncode, errors


@pytest.fixture
def client(server: Server) -> Iterator[Client]:
    started = Client(server.folder)
    yield started
    assert started.end() == (0, b"")


def test_an_older_client_can_use_the_tools(client: Client, fake: FakeDiscord) -> None:
    hello = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {}}
    client.say({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": hello})
    assert client.hear()["result"]["protocolVersion"] == "2025-06-18"
    client.say({"jsonrpc": "2.0", "method": "notifications/initialized"})
    asked = {"name": "send", "arguments": {"channel": "general", "text": "héllo"}}
    client.say({"jsonrpc": "2.0", "id": "a", "method": "tools/call", "params": asked})
    # The notification got no answer, so this is the call's.
    answer = client.hear()
    assert (answer["id"], "result" in answer) == ("a", True)
    assert fake.sent[-1]["content"] == "héllo"


def test_a_stream_stays_open_while_calls_are_answered(
    client: Client, server: Server, fake: FakeDiscord
) -> None:
    client.say(server.request("events/stream", name="message.received")[0])
    assert client.hear()["method"] == "notifications/events/active"
    call, _ = server.request("tools/call", name="status", arguments={})
    client.say({**call, "id": 8})
    answer = client.hear()
    conforms(answer, "CallToolResultResponse")
    assert (answer["id"], answer["result"]["structuredContent"]["state"]) == (
        8,
        "online",
    )
    fake.post(GENERAL, "still there?", KIM)
    event = client.hear()["params"]
    assert event["data"]["content"] == "still there?"
    # A stream has no end of its own, and must not keep the process.
    server.stop()


@pytest.mark.parametrize(
    ("line", "code"), [(b"nonsense", -32700), (b'{"jsonrpc":"2.0","id":4}', -32600)]
)
def test_what_is_not_a_request_is_refused(
    client: Client, line: bytes, code: int
) -> None:
    client.say(b"")
    client.say(line)
    assert client.hear()["error"]["code"] == code


def test_a_name_cannot_become_a_header(client: Client, server: Server) -> None:
    body, _ = server.request("tools/call", name="x\r\nAuthorization: y", arguments={})
    client.say(body)
    assert client.hear()["error"]["message"].startswith("Unknown tool: x")


def test_it_says_so_when_there_is_nothing_to_reach(
    tmp_path: Path, fake: FakeDiscord
) -> None:
    server = Server(tmp_path, fake)
    server.stop()
    server.port = free_port()
    server.write()
    client = Client(tmp_path)
    client.say({"jsonrpc": "2.0", "method": "notifications/initialized"})
    client.say({"jsonrpc": "2.0", "id": 5, "method": "ping"})
    answer: dict[str, Any] = client.hear()
    assert (answer["id"], answer["error"]["code"]) == (5, -32603)
    assert "serve` running?" in answer["error"]["message"]
    assert SECRET not in json.dumps(answer)
    assert client.end() == (0, b"")


def test_a_bot_the_config_does_not_have(server: Server) -> None:
    status, errors = Client(server.folder, "nobody").end()
    assert status == 1
    assert errors.rstrip().endswith(b"config.toml has no bot called nobody")
