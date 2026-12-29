"""The command line: `python -m earthshine [--config PATH] [--log PATH] serve`."""

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
import webbrowser
from collections.abc import Callable
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from earthshine import web
from earthshine.bot import Bot
from earthshine.config import DEFAULT_PATH, Config, ConfigError, load
from earthshine.inspection import describe
from earthshine.ledger import Ledger
from earthshine.mcp import Endpoint
from earthshine.stdio import pipe
from earthshine.t3 import T3, SignedOut, T3Error, Unreachable, sign_in
from earthshine.waker import Waker

CLOSE_SECONDS = 2.0
RESTART_SECONDS = 60
LOG_BYTES = 1_000_000
ROOT = Path(__file__).resolve().parents[1]

log = logging.getLogger("earthshine")


def _t3(config: Config) -> T3:
    return T3(config.t3_url, config.state / "t3.json")


async def _keep_waking(waker: Waker) -> None:
    """A surprise from T3 Code must not take Discord down with it."""
    while True:
        try:
            await waker.run()
        except Exception:
            log.exception("waking %s's thread failed", waker.bot.name)
            await asyncio.sleep(RESTART_SECONDS)


async def run(config: Config) -> None:
    ledger = Ledger(config.state / "discord.sqlite")
    bots = [Bot(bot, ledger, config.discord_api) for bot in config.bots.values()]
    endpoint = Endpoint(bots)
    # First, so a second copy stops here instead of answering everyone twice.
    server = await web.listen(endpoint.handle, config.host, config.port)
    log.info("listening on http://%s:%d/mcp", config.host, config.port)
    try:
        async with asyncio.TaskGroup() as tasks:
            for bot in bots:
                tasks.create_task(bot.run())
                if bot.config.wake:
                    waker = Waker(bot, bot.config.wake, _t3(config))
                    tasks.create_task(_keep_waking(waker))
    finally:
        endpoint.close()
        server.close()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(server.wait_closed(), CLOSE_SECONDS)
        ledger.close()


def serve(config: Config) -> None:
    # asyncio stops cleanly for an interrupt, so a service manager sends one too. A
    # background job starts out ignoring them.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, lambda *_: signal.raise_signal(signal.SIGINT))
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run(config))


def inspect(config: Config) -> None:
    for line in asyncio.run(describe(config, _t3(config))):
        print(line)


def _show(url: str) -> None:
    print(f"approve this in a browser on this machine:\n\n{url}\n", flush=True)
    webbrowser.open(url)


def login(config: Config) -> None:
    ends = sign_in(config.t3_url, config.state / "t3.json", _show)
    print(f"signed in to t3 code until {datetime.fromtimestamp(ends):%Y-%m-%d}")  # noqa: DTZ006


def _started_by_t3(config: Config, bot: str) -> dict[str, object]:
    """How T3 Code reaches this server: over stdio, since it shows a key it was
    given to every agent that asks which servers there are."""
    return {
        "command": sys.executable,
        "args": ["-m", "earthshine", "--config", str(config.path), "stdio", bot],
        "env": {"PYTHONPATH": str(ROOT)},
    }


async def _connect(config: Config) -> None:
    t3 = _t3(config)
    for bot in config.bots.values():
        if not bot.wake:
            continue
        seen = await t3.call("t3_thread_read", threadId=bot.wake.thread, limit=1)
        name = f"discord-{bot.name}"
        await t3.call(
            "t3_mcp_server_update",
            projectId=seen["thread"]["projectId"],
            name=name,
            server=_started_by_t3(config, bot.name),
        )
        print(f"added {name} to the project of {bot.name}'s thread")


def connect(config: Config) -> None:
    asyncio.run(_connect(config))
    print("an agent session gets the tools when it next starts")


def stdio(config: Config, bot: str) -> None:
    if bot not in config.bots:
        raise ConfigError(f"{config.path} has no bot called {bot}")
    pipe(config, config.bots[bot])


COMMANDS: dict[str, tuple[Callable[..., None], str]] = {
    "serve": (serve, "run the bots and the mcp server"),
    "inspect": (inspect, "show what each bot can see, with the ids for the config"),
    "login": (login, "let the bots wake t3 code threads"),
    "connect": (connect, "give those threads their bot's tools"),
    "stdio": (stdio, "serve one bot over stdio, through a running `serve`"),
}


def _log_to(path: Path | None) -> None:
    """Log to the terminal, or to a file for a service that has none."""
    handlers: list[logging.Handler] | None = None
    if path:
        path = path.expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        handlers = [
            RotatingFileHandler(
                path, maxBytes=LOG_BYTES, backupCount=1, encoding="utf-8"
            )
        ]
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(message)s", handlers=handlers
    )


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m earthshine")
    parser.add_argument("--config", type=Path, default=DEFAULT_PATH)
    parser.add_argument("--log", type=Path, help="log to this file")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, (_, text) in COMMANDS.items():
        command = commands.add_parser(name, help=text, description=text)
        if name == "stdio":
            command.add_argument("bot")
    arguments = parser.parse_args()
    named = [arguments.bot] if arguments.command == "stdio" else []
    _log_to(arguments.log)
    try:
        COMMANDS[arguments.command][0](load(arguments.config), *named)
    except (ConfigError, T3Error, Unreachable, SignedOut, OSError) as error:
        if arguments.log:
            log.error("%s", error)  # noqa: TRY400  # the reason is enough
        print(f"earthshine: {error}", file=sys.stderr)
        return 1
    except Exception:
        log.exception("earthshine stopped")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
