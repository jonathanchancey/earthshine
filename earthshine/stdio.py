"""The same endpoint over stdio, for a client that starts its servers itself.

It is only a pipe. `serve` still holds the bot's one connection, and the secret is
read from the config, so the client's settings never have to hold it.
"""

import base64
import contextlib
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from http.client import HTTPException, HTTPResponse

from earthshine.config import BotConfig, Config
from earthshine.mcp import INTERNAL_ERROR, META

# Closing stdin asks for the process to end, once what was already asked is answered.
LAST_WORDS_SECONDS = 5.0

_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_stdout = threading.Lock()


def _say(message: bytes) -> None:
    # An error here means the client left, and nobody is waiting for this.
    with _stdout, contextlib.suppress(OSError):
        sys.stdout.buffer.write(message + b"\n")
        sys.stdout.buffer.flush()


def _repeated(message: object) -> dict[str, str]:
    """What http wants said again in the headers of a current-revision request."""
    match message:
        case {"method": str(method), "params": {"_meta": dict(meta), **params}}:
            version = meta.get(f"{META}/protocolVersion")
        case _:
            version, method, params = None, "", {}
    if not isinstance(version, str):
        return {}
    headers = {"MCP-Protocol-Version": version, "Mcp-Method": method}
    if isinstance(name := params.get("name"), str):
        # Encoded, so that no name can be more than a name.
        encoded = base64.b64encode(name.encode()).decode()
        headers["Mcp-Name"] = f"=?base64?{encoded}?="
    return headers


def _answers(response: HTTPResponse) -> Iterator[bytes]:
    if response.headers.get_content_type() != "text/event-stream":
        yield response.read()
        return
    for line in response:
        if line.startswith(b"data: "):
            yield line[6:].rstrip()


def _carry(url: str, secret: str, line: bytes) -> None:
    """One message there, and whatever comes back."""
    try:
        message = json.loads(line)
    except ValueError:
        message = None  # The endpoint says what is wrong with it.
    headers = {
        "Authorization": f"Bearer {secret}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        **_repeated(message),
    }
    request = urllib.request.Request(url, line, headers)  # noqa: S310  # it is ours
    try:
        with _opener.open(request) as response:
            for answer in filter(None, _answers(response)):
                _say(answer)
    except urllib.error.HTTPError as error:
        # A refusal of the request itself still has its reason as the body.
        if body := error.read():
            _say(body)
            return
        problem = f"the endpoint refused, with http {error.code}"
    except OSError, HTTPException, ValueError:
        problem = f"nothing answers at {url}. is `python -m earthshine serve` running?"
    else:
        return
    if isinstance(message, dict) and "id" in message:
        error_body = {"code": INTERNAL_ERROR, "message": problem}
        failed = {"jsonrpc": "2.0", "id": message["id"], "error": error_body}
        _say(json.dumps(failed).encode())


def pipe(config: Config, bot: BotConfig) -> None:
    """Carry messages until stdin ends. Each has its own thread, because a stream
    stays open while others are answered."""
    url = f"http://{config.host}:{config.port}/mcp"
    threads: list[threading.Thread] = []
    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        thread = threading.Thread(
            target=_carry, args=(url, bot.secret, line.strip()), daemon=True
        )
        thread.start()
        threads = [t for t in threads if t.is_alive()] + [thread]
    deadline = time.monotonic() + LAST_WORDS_SECONDS
    for thread in threads:
        thread.join(max(0, deadline - time.monotonic()))
