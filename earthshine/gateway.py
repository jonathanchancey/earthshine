"""Runs albedo's Discord client, unmodified, inside this process.

Upstream starts `albedo_discord.py` as a child and talks to it in JSON lines.
Its reader needs a pipe Windows cannot give it, and everything else it does
lives in one class, so this drives that class directly. The lines it would have
printed go to `hear`, and a command is a call to its `op_*` method.
"""

import asyncio
import logging
import sys
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path
from typing import Any, override

# The vendored modules import each other by name, as they do upstream.
sys.path.insert(0, str(Path(__file__).with_name("albedo")))

import albedo_discord

# How long an agent waits on Discord before it is told the outcome is unknown.
REQUEST_SECONDS = 15.0
CATCH_UP_SECONDS = 60.0

log = logging.getLogger(__name__)

type Line = dict[str, Any]
type Hear = Callable[[Line], None]
# Whether a server channel is listened to, by its id and the one its thread is in.
type Listens = Callable[[str, str | None], bool]

# Each bot runs in its own context, so the module's one `emit` reaches its owner.
_hear: ContextVar[Hear] = ContextVar("hear")


def _emit(line: Line) -> None:
    _hear.get()(line)


def _log(text: str) -> None:
    log.warning(text)


# The one place this reaches into upstream: its two ways out of the module.
setattr(albedo_discord, "emit", _emit)  # noqa: B010
setattr(albedo_discord, "log", _log)  # noqa: B010


class Refused(Exception):
    """An operation that did not happen, in words the agent can act on."""

    def __init__(self, message: str, code: str = "refused") -> None:
        super().__init__(message)
        self.code = code


# Everything else keeps the client's picture of the server right.
SAID = {"MESSAGE_CREATE", "MESSAGE_REACTION_ADD", "TYPING_START"}


class _Client(albedo_discord.Bot):
    """Albedo's client, deaf to channels the config leaves out. Discord sends a bot
    whatever happens in every channel it can view, and this drops the rest before
    any of it is read."""

    def __init__(self, token: str, api: str, listens: Listens) -> None:
        super().__init__(token, api, None)
        self._listens = listens

    @override
    async def dispatch(self, name: str, data: dict[str, Any]) -> bool:
        if name in SAID:
            channel = str(data["channel_id"])
            known = self.cache.channels.get(channel) or {}
            thread = known.get("type") in albedo_discord.THREAD_TYPES
            parent = str(known["parent_id"]) if thread else None
            dm = not known and not data.get("guild_id")
            if not dm and not self._listens(channel, parent):
                return False
        return await super().dispatch(name, data)


class Gateway:
    """One bot's connection to Discord."""

    def __init__(self, token: str, api: str, hear: Hear, listens: Listens) -> None:
        self.client = _Client(token, api, listens)
        self.hear = hear
        self.state = "connecting"
        self.detail: str | None = None

    @property
    def user(self) -> Line | None:
        return self.client.user

    @property
    def user_id(self) -> str | None:
        return str(self.client.user["id"]) if self.client.user else None

    async def run(self) -> None:
        """Stay connected until Discord refuses the bot for good. The client
        reconnects by itself, so this returns only when that is pointless."""
        with _hear.set(self._line):
            await self.client.run_gateway()

    def _line(self, line: Line) -> None:
        if line["type"] == "status":
            self.state, self.detail = line["state"], line["detail"]
        elif line["type"] == "fatal":
            self.state, self.detail = "failed", line["detail"]
        # An error here would read as a broken connection and reconnect forever.
        try:
            self.hear(line)
        except Exception:
            log.exception("a %s event was not handled", line["type"])

    async def ask(self, op: str, /, **fields: object) -> Any:  # noqa: ANN401
        """One operation's result. The client raises for its own failures."""
        if self.state != "online":
            detail = f": {self.detail}" if self.detail else ""
            raise Refused(f"the bot is not online ({self.state}{detail})", "offline")
        with _hear.set(self._line):
            return await getattr(self.client, f"op_{op}")(fields)


async def settled[T](work: asyncio.Task[T], seconds: float = REQUEST_SECONDS) -> T:
    """The outcome of `work`, which carries on if the wait runs out: Discord may
    have taken a message whose answer is late, and it still has to be recorded."""
    done, _ = await asyncio.wait({work}, timeout=seconds)
    if not done:
        raise Refused(
            f"discord did not answer within {seconds:.0f}s, so this may still "
            "happen. check history before trying again",
            "unknown",
        )
    try:
        return work.result()
    except (albedo_discord.RestError, OSError, ValueError) as error:
        raise Refused(str(error), "discord") from error
