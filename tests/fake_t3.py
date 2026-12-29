"""T3 Code's MCP endpoint and sign-in, as version 0.1.18 answers them."""

import base64
import hashlib
import json
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, override
from urllib.parse import parse_qs, urlsplit

type Json = dict[str, Any]

THREAD = "mcp:11111111-2222-3333-4444-555555555555"
PROJECT = "66666666-7777-8888-9999-000000000000"
TOKEN = "a-t3-token"


class Refusal(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class FakeT3:
    def __init__(self) -> None:
        self.runtime_mode = "auto"
        # Messages the thread took, by client request id, in order.
        self.taken: dict[str, Json] = {}
        self.attempts: Counter[str] = Counter()
        # The status every run has now, and whether the turn waits on a question.
        self.status = "completed"
        self.question = False
        # The MCP servers projects were given, by project and name.
        self.servers: dict[tuple[str, str], Json] = {}
        # Failures to answer the next calls with: an HTTP status or a refusal.
        self.failures: list[int | str] = []
        self.tokens = {TOKEN}
        self.redirects: Json = {}
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._server.daemon_threads = True
        serve = self._server.serve_forever
        threading.Thread(target=serve, args=(0.01,), daemon=True).start()

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    @property
    def url(self) -> str:
        return f"{self.origin}/mcp"

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    @property
    def messages(self) -> list[str]:
        return [sent["message"] for sent in self.taken.values()]

    @property
    def modes(self) -> list[str]:
        return [sent["mode"] for sent in self.taken.values()]

    def session(self, *, days: float = 30) -> Json:
        """A saved sign-in, as `login` leaves it."""
        expires_at = time.time() + days * 86400
        return {"url": self.url, "token": TOKEN, "expires_at": expires_at}

    # -- tools ----------------------------------------------------------------

    def tool(self, name: str, arguments: Json) -> Json:
        self.attempts[name] += 1
        if arguments.get("threadId", THREAD) != THREAD:
            raise Refusal("thread_not_found")
        if self.failures and isinstance(self.failures[0], str):
            raise Refusal(str(self.failures.pop(0)))
        return {
            "t3_thread_send": self._send,
            "t3_thread_wait": self._wait,
            "t3_thread_read": self._read,
            "t3_mcp_server_update": self._add,
        }[name](arguments)

    def _send(self, arguments: Json) -> Json:
        if self.question and arguments["mode"] != "queue":
            raise Refusal("thread_not_sendable")
        key = arguments["clientRequestId"]
        if self.taken.setdefault(key, arguments)["message"] != arguments["message"]:
            raise Refusal("invalid_request")
        order = list(self.taken).index(key) + 1
        return {
            "threadId": THREAD,
            "runId": f"run:{order}",
            "status": "queued" if self.question else "starting",
            "delivery": "queued" if self.question else "started",
        }

    def _wait(self, arguments: Json) -> Json:
        status = self.status
        time.sleep(0.02)
        waiting = status in ("running", "queued")
        return {"runId": arguments["runId"], "status": status, "timedOut": waiting}

    def _add(self, arguments: Json) -> Json:
        key = arguments["projectId"], arguments["name"]
        self.servers[key] = arguments["server"]
        return {"servers": {}}

    def _read(self, _: Json) -> Json:
        thread = {
            "projectId": PROJECT,
            "runtimeMode": self.runtime_mode,
            "pendingRequestCount": int(self.question),
            "status": self.status,
        }
        return {"thread": thread, "items": []}

    # -- signing in -----------------------------------------------------------

    def _metadata(self) -> Json:
        return {
            "issuer": self.origin,
            "authorization_endpoint": f"{self.origin}/oauth/mcp/authorize",
            "token_endpoint": f"{self.origin}/oauth/mcp/token",
            "registration_endpoint": f"{self.origin}/oauth/mcp/register",
        }

    def approve(self, url: str) -> str:
        """The address the owner's browser is sent to once they approve."""
        asked = {key: value[0] for key, value in parse_qs(urlsplit(url).query).items()}
        assert asked["redirect_uri"] in self.redirects[asked["client_id"]]
        assert (asked["code_challenge_method"], asked["resource"]) == ("S256", self.url)
        self.redirects["code"] = asked
        back = f"code=the-code&state={asked['state']}&iss={self.origin}"
        return f"{asked['redirect_uri']}?{back}"

    def _token(self, form: Json) -> Json:
        asked = self.redirects.pop("code")
        digest = hashlib.sha256(form["code_verifier"].encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        assert challenge == asked["code_challenge"]
        assert (form["code"], form["client_id"]) == ("the-code", asked["client_id"])
        return {"access_token": TOKEN, "token_type": "Bearer", "expires_in": 2592000}

    # -- http -----------------------------------------------------------------

    def _post(self, path: str, body: bytes, token: str) -> tuple[int, Json]:
        if path == "/oauth/mcp/register":
            self.redirects["client"] = json.loads(body)["redirect_uris"]
            return 200, {"client_id": "client"}
        if path == "/oauth/mcp/token":
            form = {key: value[0] for key, value in parse_qs(body.decode()).items()}
            return 200, self._token(form)
        if self.failures and isinstance(self.failures[0], int):
            return int(self.failures.pop(0)), {}
        if token.removeprefix("Bearer ") not in self.tokens:
            return 401, {"error": "invalid_mcp_credential"}
        call = json.loads(body)
        try:
            params = call["params"]
            found = self.tool(params["name"], params["arguments"])
            result: Json = {"structuredContent": found, "content": []}
        except Refusal as refusal:
            text = json.dumps({"code": refusal.code, "message": f"no: {refusal.code}"})
            result = {"isError": True, "content": [{"type": "text", "text": text}]}
        return 200, {"jsonrpc": "2.0", "id": call["id"], "result": result}

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def answer(self, status: int, body: Json) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                self.answer(200, fake._metadata())

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                token = self.headers.get("Authorization", "")
                self.answer(*fake._post(self.path, body, token))

            @override
            def log_message(self, format: str, *args: object) -> None:
                """Keep the test output to the tests."""

        return Handler
