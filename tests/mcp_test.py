"""The endpoint, over HTTP, against the published schemas."""

import http.client
import socket
from typing import Any

import jsonschema
import pytest
from discord_fake_support import FakeDiscord
from support import (
    GENERAL,
    KIM,
    META,
    MODERN,
    OWNER,
    SAM,
    SECRET,
    Server,
    Stream,
    conforms,
    eventually,
)

from earthshine import tools
from earthshine.config import VERSION

EVENTS = f"{META}/events"


# -- who may ask --------------------------------------------------------------


def test_only_the_bots_own_secret_opens_it(server: Server) -> None:
    body, headers = server.request("tools/list")
    for wrong in ("", "Bearer", "Bearer x", f"Basic {SECRET}", SECRET, "Bearer é"):
        status, found, _ = server.http(
            "POST",
            body,
            **{**headers, "Authorization": wrong.encode().decode("latin-1")},
        )
        assert (status, found["www-authenticate"]) == (401, "Bearer"), wrong


def test_browsers_and_other_methods_are_turned_away(server: Server) -> None:
    body, headers = server.request("tools/list")
    assert server.http("POST", body, **headers, Origin="http://127.0.0.1")[0] == 403
    assert server.http("GET")[0] == 405
    assert server.http("DELETE")[1]["allow"] == "POST"
    assert server.http("POST", body, path="/", **headers)[0] == 404


# -- the current revision -----------------------------------------------------


def test_discovery_offers_tools_and_events(server: Server) -> None:
    answer = server.rpc("server/discover")
    conforms(answer, "DiscoverResultResponse")
    result = answer["result"]
    assert result["supportedVersions"][0] == MODERN
    assert result["capabilities"] == {"tools": {}, "extensions": {EVENTS: {}}}
    conforms(result["capabilities"]["extensions"][EVENTS], "EventsCapability")
    assert result["_meta"][f"{META}/serverInfo"]["version"] == VERSION


def test_every_tool_and_event_type_is_described(server: Server) -> None:
    listed = server.rpc("tools/list")
    conforms(listed, "ListToolsResultResponse")
    assert [t["name"] for t in listed["result"]["tools"]] == list(tools.BY_NAME)
    types = server.rpc("events/list")
    conforms(types, "ListEventsResultResponse")
    names = [kind["name"] for kind in types["result"]["events"]]
    assert names == ["message.received", "reaction.added"]


def test_the_instructions_fit_what_clients_keep() -> None:
    # Claude Code cuts a server's instructions at 2048 characters.
    assert len(tools.INSTRUCTIONS) <= 2048


def broken(server: Server, **change: Any) -> tuple[int, Any]:
    """A `tools/call` with headers or `_meta` entries replaced; None removes one."""
    body, headers = server.request("tools/call", name="status", arguments={})
    meta = body["params"]["_meta"]
    for name, value in change.items():
        if name.startswith("meta_"):
            meta[f"{META}/{name[5:]}"] = value
        else:
            headers[name] = value
    body["params"]["_meta"] = {k: v for k, v in meta.items() if v is not None}
    headers = {name: value for name, value in headers.items() if value is not None}
    status, _, answer = server.http("POST", body, **headers)
    return status, answer


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"Mcp_Method": None}, -32020),
        ({"Mcp_Method": "tools/list"}, -32020),
        ({"Mcp_Name": None}, -32020),
        ({"Mcp_Name": "send"}, -32020),
        ({"Mcp_Name": "=?base64?!?="}, -32020),
        ({"MCP_Protocol_Version": None}, -32020),
        ({"MCP_Protocol_Version": "2025-11-25"}, -32020),
        ({"meta_protocolVersion": None}, -32602),
        ({"meta_clientCapabilities": None}, -32602),
        (
            {
                "MCP_Protocol_Version": "1900-01-01",
                "meta_protocolVersion": "1900-01-01",
            },
            -32022,
        ),
    ],
)
def test_a_request_that_disagrees_with_itself_is_refused(
    server: Server, change: dict[str, Any], code: int
) -> None:
    status, answer = broken(server, **change)
    assert (status, answer["error"]["code"]) == (400, code)
    assert answer["id"] == 7
    if code == -32022:
        conforms(answer, "UnsupportedProtocolVersionError")
        assert answer["error"]["data"]["requested"] == "1900-01-01"


def test_a_name_may_travel_in_base64(server: Server) -> None:
    assert broken(server, Mcp_Name="=?base64?c3RhdHVz?=")[0] == 200


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (b"{", -32700),
        (b"[]", -32600),
        (b'{"jsonrpc":"2.0","id":null,"method":"ping"}', -32600),
        (b'{"jsonrpc":"2.0","id":true,"method":"ping"}', -32600),
        (b'{"jsonrpc":"2.0","id":1,"method":"ping","params":[]}', -32600),
        (b'{"jsonrpc":"2.0","id":1,"result":{}}', -32600),
        (b'{"id":1,"method":"ping"}', -32600),
    ],
)
def test_what_is_not_a_request_is_not_answered_as_one(
    server: Server, body: bytes, code: int
) -> None:
    status, _, answer = server.http("POST", body)
    assert (status, answer["error"]["code"]) == (400, code)
    assert "id" not in answer
    conforms(answer, "JSONRPCErrorResponse")


@pytest.mark.parametrize("method", ["resources/list", "initialize", "ping"])
def test_an_unknown_method_is_a_404_with_a_reason(server: Server, method: str) -> None:
    """The last two went away with sessions."""
    body, headers = server.request(method)
    status, _, answer = server.http("POST", body, **headers)
    assert (status, answer["error"]["code"]) == (404, -32601)


def test_a_notification_gets_no_answer(server: Server) -> None:
    body = {"jsonrpc": "2.0", "method": "notifications/cancelled"}
    assert server.http("POST", body)[::2] == (202, None)


# -- tools --------------------------------------------------------------------


def test_arguments_that_do_not_fit_are_for_the_model_to_fix(server: Server) -> None:
    assert server.refusal("send") == "missing argument: channel"
    assert "unknown argument: colour" in server.refusal("status", colour="red")
    assert "limit must be a number from 1" in server.refusal(
        "history", channel="c1", limit=101
    )
    for wrong in ("1", 1.5, True, 0, -1):
        assert "message must be" in server.refusal(
            "react", channel="c1", message=wrong, emoji="x"
        )
    assert "files must be" in server.refusal("send", channel="c1", files=[1])
    # A model that fills in every argument means "not given" by null.
    assert server.call("history", channel="c1", before=None)["messages"] == []


def test_an_unknown_tool_is_a_protocol_error(server: Server) -> None:
    answer = server.rpc("tools/call", name="nuke", arguments={})
    assert answer["error"]["code"] == -32602


def test_results_and_refusals_conform(server: Server) -> None:
    for arguments in ({"channel": "general"}, {"channel": "nowhere"}):
        answer = server.rpc("tools/call", name="history", arguments=arguments)
        conforms(answer, "CallToolResultResponse")


# -- older clients ------------------------------------------------------------


@pytest.mark.parametrize(
    "asked", ["2025-11-25", "2025-06-18", "2025-03-26", "2024-01-01"]
)
def test_an_older_client_shakes_hands_first(server: Server, asked: str) -> None:
    def post(method: str, version: str | None = None, **params: Any) -> Any:
        headers = {"MCP_Protocol_Version": version} if version else {}
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        status, found, answer = server.http("POST", body, **headers)
        assert (status, "mcp-session-id" in found) == (200, False)
        return answer

    result = post("initialize", protocolVersion=asked, capabilities={})["result"]
    agreed = result["protocolVersion"]
    assert agreed == (asked if asked != "2024-01-01" else "2025-11-25")
    assert result["capabilities"] == {"tools": {}}
    assert result["instructions"] == tools.INSTRUCTIONS
    assert post("ping", agreed)["result"] == {}
    assert "ttlMs" not in post("tools/list", agreed)["result"]
    status = post("tools/call", agreed, name="status", arguments={})["result"]
    assert status["structuredContent"]["state"] == "online"
    # Events came with the current revision.
    assert post("events/list", agreed)["error"]["code"] == -32601


# -- events -------------------------------------------------------------------


def test_polling_starts_now_and_pages_through_the_rest(
    server: Server, fake: FakeDiscord
) -> None:
    beginning = server.now()
    fake.post(GENERAL, "before anyone asked", KIM)
    server.heard(beginning)
    first = server.rpc("events/poll", name="message.received", cursor=None)
    conforms(first, "PollEventsResultResponse")
    assert first["result"]["events"] == []
    at = first["result"]["cursor"]
    ids = [fake.post(GENERAL, str(n), KIM) for n in range(3)]
    server.heard(at, 3)
    page = server.rpc("events/poll", name="message.received", cursor=at, maxEvents=2)
    conforms(page, "PollEventsResultResponse")
    assert [event["eventId"] for event in page["result"]["events"]] == ids[:2]
    assert page["result"]["hasMore"] is True
    rest = server.poll(page["result"]["cursor"])
    assert [event["eventId"] for event in rest["events"]] == ids[2:]
    assert rest["hasMore"] is False


@pytest.mark.parametrize(
    ("params", "code"),
    [
        ({"name": "nope"}, -32023),
        ({"arguments": {"channel": "c1"}}, -32602),
        ({"cursor": 5}, -32602),
        ({"maxEvents": 0}, -32602),
        ({"maxAgeMs": -1}, -32602),
    ],
)
def test_a_bad_subscription_is_refused(
    server: Server, params: dict[str, Any], code: int
) -> None:
    for method in ("events/poll", "events/stream"):
        if "maxEvents" in params and method == "events/stream":
            continue
        answer = server.rpc(method, **{"name": "message.received", **params})
        assert answer["error"]["code"] == code, method


def test_a_stream_confirms_then_pushes(server: Server, fake: FakeDiscord) -> None:
    stream = Stream(server, name="message.received", heartbeatMs=1)
    assert stream.response.getheader("Content-Type") == "text/event-stream"
    active = stream.next()
    conforms(active, "EventsActiveNotification")
    assert active["params"]["heartbeatMs"] == 5000
    assert active["params"]["_meta"] == {f"{META}/subscriptionId": 7}
    dm = fake.dm_channel(OWNER)
    ids = [fake.post(dm, text, KIM) for text in ("one", "two")]
    events = [stream.next(), stream.next()]
    for event in events:
        conforms(event, "EventNotification")
    assert [event["params"]["eventId"] for event in events] == ids
    stream.close()
    # Picking up from the first event brings the second and nothing else.
    again = Stream(
        server, name="message.received", cursor=events[0]["params"]["cursor"]
    )
    assert again.next()["params"]["cursor"] == events[0]["params"]["cursor"]
    assert again.next()["params"]["eventId"] == ids[1]
    again.close()


def test_payloads_match_the_schema_they_are_promised_by(
    server: Server, fake: FakeDiscord
) -> None:
    promised = {
        kind["name"]: kind["payloadSchema"]
        for kind in server.result("events/list")["events"]
    }
    at, reactions = server.now(), server.now("reaction.added")
    dm = fake.dm_channel(OWNER)
    file = {"id": "5" * 18, "filename": "a.png"}
    first = fake.post(dm, "hi <:wave:555555555555555555>", KIM, attachments=[file])
    fake.post(GENERAL, "||x||", SAM, reply_to=first, nick="Sammy")
    fake.react(dm, first, OWNER, "👍")
    fake.react(GENERAL, fake.post(GENERAL, "", SAM), OWNER)
    for data in server.heard(at, 3):
        jsonschema.validate(data, promised["message.received"])
        assert set(data) <= set(promised["message.received"]["properties"])
    for data in server.heard(reactions, 2, name="reaction.added"):
        jsonschema.validate(data, promised["reaction.added"])
        assert set(data) <= set(promised["reaction.added"]["properties"])


def test_a_quiet_stream_beats(server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("earthshine.mcp.HEARTBEAT_BOUNDS", (20, 60_000))
    stream = Stream(server, name="message.received", heartbeatMs=20)
    active, beat = stream.next(), stream.next()
    conforms(beat, "EventsHeartbeatNotification")
    assert beat["params"]["cursor"] == active["params"]["cursor"]
    stream.close()


def test_stopping_the_server_ends_a_stream_properly(server: Server) -> None:
    stream = Stream(server, name="message.received")
    listening = Stream(server, "subscriptions/listen", notifications={})
    stream.next()
    acknowledged = listening.next()
    conforms(acknowledged, "SubscriptionsAcknowledgedNotification")
    server.stop()
    conforms(stream.next(), "StreamEventsResultResponse")
    conforms(listening.next(), "SubscriptionsListenResultResponse")
    with pytest.raises(StopIteration):
        stream.next()


def test_streams_are_capped_and_a_closed_one_makes_room(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("earthshine.mcp.MAX_STREAMS", 1)
    stream = Stream(server, name="message.received")
    stream.next()
    refused = server.rpc("events/stream", name="message.received")
    assert refused["error"]["code"] == -32025
    assert refused["error"]["data"] == {"limit": "subscriptions", "max": 1}
    stream.close()

    def reopened() -> bool:
        another = Stream(server, name="message.received")
        opened = another.response.getheader("Content-Type") == "text/event-stream"
        another.close()
        return opened

    eventually(reopened, "room for a stream")


# -- http ---------------------------------------------------------------------


def exchange(server: Server, data: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", server.port), 5) as raw:
        raw.sendall(data)
        raw.shutdown(socket.SHUT_WR)
        found = b""
        while part := raw.recv(65536):
            found += part
        return found


HEAD = f"POST /mcp HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {SECRET}\r\n"
PING = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'


def test_one_connection_carries_many_requests(server: Server) -> None:
    one = f"{HEAD}Content-Length: {len(PING)}\r\n\r\n".encode() + PING
    assert exchange(server, one * 3).count(b'"result": {}') == 3


def test_a_body_may_come_in_chunks(server: Server) -> None:
    chunks = b"".join(
        b"%x;x=y\r\n%s\r\n" % (1, PING[i : i + 1]) for i in range(len(PING))
    )
    sent = f"{HEAD}Transfer-Encoding: chunked\r\n\r\n".encode() + chunks + b"0\r\n\r\n"
    assert b'"result": {}' in exchange(server, sent)


@pytest.mark.parametrize(
    ("data", "status"),
    [
        (b"nonsense\r\n\r\n", 400),
        (b"GET / HTTP/2\r\n\r\n", 400),
        (f"{HEAD}Host: y\r\n\r\n".encode(), 400),
        (f"{HEAD}X : y\r\n\r\n".encode(), 400),
        (f"{HEAD}Content-Length: -1\r\n\r\n".encode(), 400),
        (f"{HEAD}Content-Length: 9999999\r\n\r\n".encode(), 413),
        (f"{HEAD}Transfer-Encoding: gzip\r\n\r\n".encode(), 400),
        (
            f"{HEAD}Transfer-Encoding: chunked\r\nContent-Length: 1\r\n\r\n".encode(),
            400,
        ),
        (f"{HEAD}Transfer-Encoding: chunked\r\n\r\nfffffff\r\n".encode(), 413),
        (f"{HEAD}X: {'y' * 70_000}\r\n\r\n".encode(), 431),
    ],
)
def test_a_malformed_request_is_refused(
    server: Server, data: bytes, status: int
) -> None:
    assert exchange(server, data).startswith(f"HTTP/1.1 {status} ".encode())


def test_a_client_that_leaves_is_no_trouble(server: Server) -> None:
    connection = http.client.HTTPConnection("127.0.0.1", server.port)
    connection.putrequest("POST", "/mcp")
    connection.putheader("Content-Length", "50")
    connection.endheaders()
    connection.close()
    assert server.call("status")["state"] == "online"
