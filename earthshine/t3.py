"""A client for T3 Code's own MCP endpoint, where outside agents reach its threads."""

import asyncio
import base64
import contextlib
import hashlib
import json
import secrets
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, override
from urllib.parse import parse_qs, urlencode, urlsplit

from earthshine.config import VERSION, write_private

REVISION = "2026-07-28"
META = "io.modelcontextprotocol"
CLIENT_NAME = "earthshine"
SCOPES = "orchestration:read orchestration:operate"
SIGN_IN_SECONDS = 600
# T3 answers a wait within the time it was given, and anything else sooner.
ANSWER_SECONDS = 60

type Record = dict[str, Any]

# Loopback must not go through whatever proxy the environment names.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class T3Error(Exception):
    """T3 Code refused, with its own code for why."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class Unreachable(Exception):
    """T3 Code is not running, or not at this address."""


class SignedOut(Exception):
    """There is no sign-in, or T3 Code no longer takes it."""

    def __init__(self) -> None:
        super().__init__(
            "t3 code needs you to sign in. run `python -m earthshine login`"
        )


def _open(request: urllib.request.Request) -> tuple[int, str, bytes]:
    """The status, content type and body, whatever the status."""
    if urlsplit(request.full_url).scheme not in ("http", "https"):
        raise ValueError(f"not an http address: {request.full_url}")
    try:
        with _opener.open(request, timeout=ANSWER_SECONDS) as response:
            return response.status, response.headers.get_content_type(), response.read()
    except urllib.error.HTTPError as error:
        with error:
            return error.code, error.headers.get_content_type(), error.read()
    except OSError as error:
        raise Unreachable(str(getattr(error, "reason", error))) from error


def _message(kind: str, body: bytes) -> object:
    """The JSON-RPC response in a body, which may be an event stream. None when
    there is none."""
    text = body.decode(errors="replace").replace("\r\n", "\n")
    frames = [text]
    if kind == "text/event-stream":
        blocks = [block.split("\n") for block in text.split("\n\n")]
        frames = [
            "\n".join(line[5:] for line in block if line.startswith("data:"))
            for block in blocks
        ]
    for frame in frames:
        with contextlib.suppress(ValueError):
            message = json.loads(frame)
            if isinstance(message, dict) and message.keys() & {"result", "error"}:
                return message
    return None


class T3:
    def __init__(self, url: str, store: Path) -> None:
        self.url = url
        self.store = store

    def session(self) -> Record | None:
        """The saved sign-in, read each time because `login` is another process."""
        try:
            saved = json.loads(self.store.read_text("utf-8"))
        except FileNotFoundError:
            return None
        usable = saved["url"] == self.url and saved["expires_at"] > time.time()
        return saved if usable else None

    def days_left(self) -> float | None:
        session = self.session()
        return (session["expires_at"] - time.time()) / 86400 if session else None

    async def call(self, tool: str, **arguments: object) -> Record:
        """A tool's structured result."""
        return await asyncio.to_thread(self._call, tool, arguments)

    def _call(self, tool: str, arguments: Record) -> Record:
        session = self.session()
        if session is None:
            raise SignedOut
        meta = {
            f"{META}/protocolVersion": REVISION,
            f"{META}/clientInfo": {"name": CLIENT_NAME, "version": VERSION},
            f"{META}/clientCapabilities": {},
        }
        params = {"name": tool, "arguments": arguments, "_meta": meta}
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        request = urllib.request.Request(  # noqa: S310  # the scheme is checked
            self.url,
            json.dumps(body).encode(),
            {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": REVISION,
                "Mcp-Method": "tools/call",
                "Mcp-Name": tool,
            },
        )
        request.add_unredirected_header("Authorization", f"Bearer {session['token']}")
        status, kind, data = _open(request)
        if status == 401:
            raise SignedOut
        # Something in front of T3 Code can answer too, with any kind of page.
        match _message(kind, data):
            case {"result": dict() as result}:
                return _tool_result(result)
            case {"error": {"code": code, "message": why}}:
                raise T3Error(str(code), str(why))
        raise Unreachable(f"HTTP {status} without an mcp answer")


def _tool_result(result: Record) -> Record:
    if not result.get("isError"):
        return result["structuredContent"]
    text = next((part["text"] for part in result["content"] if "text" in part), "")
    try:
        failure = json.loads(text)
        raise T3Error(str(failure["code"]), str(failure["message"]))
    except ValueError, KeyError, TypeError:
        raise T3Error("failed", text or "the tool call failed") from None


# -- signing in ---------------------------------------------------------------


JSON = "application/json"


def _json(url: str, body: bytes | None = None, kind: str = JSON) -> Record:
    headers = {"Accept": JSON, "Content-Type": kind}
    status, _, data = _open(urllib.request.Request(url, body, headers))  # noqa: S310
    try:
        answer = json.loads(data)
    except ValueError:
        answer = {}
    if status >= 400 or not isinstance(answer, dict):
        why = answer.get("error_description") if isinstance(answer, dict) else None
        raise T3Error("sign_in", f"{urlsplit(url).path}: {why or f'HTTP {status}'}")
    return answer


class _Callback(HTTPServer):
    """Takes the one redirect a browser makes back to this machine."""

    timeout = 1.0

    def __init__(self, state: str) -> None:
        self.state = state
        self.answer: dict[str, str] = {}
        super().__init__(("127.0.0.1", 0), _CallbackHandler)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}/callback"

    def wait(self) -> dict[str, str]:
        deadline = time.monotonic() + SIGN_IN_SECONDS
        while not self.answer:
            if time.monotonic() > deadline:
                raise T3Error("sign_in", "nobody approved the sign-in in time")
            self.handle_request()
        return self.answer


class _CallbackHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        assert isinstance(self.server, _Callback)
        target = urlsplit(self.path)
        query = {name: values[0] for name, values in parse_qs(target.query).items()}
        # Any page can send a browser here. Only the real answer has the state.
        ours = secrets.compare_digest(query.get("state", ""), self.server.state)
        found = target.path == "/callback" and ours
        if found:
            self.server.answer = query
        self.send_response(200 if found else 404)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"You can close this tab." if found else b"")

    @override
    def log_message(self, format: str, *args: object) -> None:
        """Say nothing: the request line holds the authorization code."""


def sign_in(url: str, store: Path, show: Callable[[str], None]) -> float:
    """Ask T3 Code's owner for access in a browser, and save it. Returns when it
    ends, as a Unix time."""
    origin = "{0.scheme}://{0.netloc}".format(urlsplit(url))
    server = _json(f"{origin}/.well-known/oauth-authorization-server")
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    state = secrets.token_urlsafe(24)
    with _Callback(state) as callback:
        registration = {
            "client_name": CLIENT_NAME,
            "redirect_uris": [callback.url],
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }
        client = _json(
            server["registration_endpoint"], json.dumps(registration).encode()
        )
        shared = {"client_id": client["client_id"], "redirect_uri": callback.url}
        query = {
            "response_type": "code",
            "code_challenge": challenge.rstrip(b"=").decode(),
            "code_challenge_method": "S256",
            "state": state,
            "resource": url,
            "scope": SCOPES,
            **shared,
        }
        show(f"{server['authorization_endpoint']}?{urlencode(query)}")
        answer = callback.wait()
    if answer.get("iss", server["issuer"]) != server["issuer"]:
        raise T3Error("sign_in", "the answer came from another server")
    if "code" not in answer:
        raise T3Error("sign_in", answer.get("error", "no code came back"))
    grant = {
        "grant_type": "authorization_code",
        "code": answer["code"],
        "code_verifier": verifier,
        "resource": url,
        **shared,
    }
    form = "application/x-www-form-urlencoded"
    token = _json(server["token_endpoint"], urlencode(grant).encode(), form)
    expires_at = time.time() + token["expires_in"]
    saved = {"url": url, "token": token["access_token"], "expires_at": expires_at}
    write_private(store, json.dumps(saved))
    return expires_at
