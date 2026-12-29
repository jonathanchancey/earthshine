"""The config file: which bots run, who each one listens to, and where."""

import os
import secrets
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import unquote

VERSION = "0.2.0"
# People who use a bot must be offered the source it runs, by the license. A changed
# copy names its own.
SOURCE = "https://github.com/jonathanchancey/earthshine"
DEFAULT_PATH = Path("~/.config/earthshine/config.toml")
DEFAULT_T3_URL = "http://127.0.0.1:3773/mcp"
DISCORD_API = "https://discord.com/api/v10"
# Past this a held message is released, however long people keep typing.
MAX_HOLD_MS = 7000

type Delivery = Literal["interrupt", "after"]
REQUIRED = sentinel("REQUIRED")


class ConfigError(Exception):
    """The config file cannot be used as written."""


@dataclass(frozen=True)
class Person:
    dm: bool
    instructions: bool
    # What the owner tells the agent about them, on one line.
    note: str | None


@dataclass(frozen=True)
class Channel:
    deliver: Delivery
    mentions_only: bool
    note: str | None


@dataclass(frozen=True)
class Wake:
    """The T3 Code thread a bot wakes."""

    thread: str
    conversation_in_full_access: bool
    conversation_wakes_per_hour: int


@dataclass(frozen=True)
class BotConfig:
    name: str
    token: str
    secret: str
    owner: str
    people: Mapping[str, Person]
    channels: Mapping[str, Channel]
    debounce_ms: int
    attach_from: tuple[Path, ...]
    wake: Wake | None

    def instructs(self, user_id: str) -> bool:
        """Whether this person's messages count as the owner's own would."""
        person = self.people.get(user_id)
        return user_id == self.owner or (person is not None and person.instructions)

    def may_dm(self, user_id: str) -> bool:
        person = self.people.get(user_id)
        return user_id == self.owner or (person is not None and person.dm)


@dataclass(frozen=True)
class Config:
    path: Path
    host: str
    port: int
    state: Path
    discord_api: str
    t3_url: str
    bots: Mapping[str, BotConfig]


def is_snowflake(text: str) -> bool:
    """Discord ids are 17 to 20 digits."""
    return 17 <= len(text) <= 20 and text.isascii() and text.isdecimal()


class Table:
    """One TOML table, read key by key, so a misspelt key is an error."""

    def __init__(self, raw: object, *path: str) -> None:
        self.path = path
        self.where = ".".join(path) or "the config"
        if not isinstance(raw, dict):
            raise ConfigError(f"{self.where} must be a table")
        self.raw = dict(raw)

    def __enter__(self) -> Table:
        return self

    def __exit__(self, kind: type[BaseException] | None, *_: object) -> None:
        if kind is None and self.raw:
            raise ConfigError(f"{self.where} has an unknown key: {min(self.raw)}")

    def take[T](self, key: str, kind: type[T], default: T | REQUIRED = REQUIRED) -> T:
        value = self.raw.pop(key, default)
        if value is REQUIRED:
            raise ConfigError(f"{self.where} needs {key}")
        # A bool is an int to isinstance, and `port = true` is a mistake.
        if type(value) is not kind:
            raise ConfigError(f"{self.where}.{key} must be a {kind.__name__}")
        return value

    def table(self, key: str) -> Table:
        return Table(self.raw.pop(key, {}), *self.path, key)

    def snowflakes(self, key: str) -> dict[str, Table]:
        """A table whose keys are Discord ids."""
        inner = self.table(key)
        for name in inner.raw:
            if not is_snowflake(name):
                raise ConfigError(
                    f"{inner.where}: {name!r} is not a discord id. Turn on developer "
                    "mode in discord, then copy the id. names can change hands."
                )
        return {name: inner.table(name) for name in list(inner.raw)}


def _within(base: Path, written: str) -> Path:
    return base / Path(written).expanduser()


def _secret(table: Table, key: str, base: Path, *, create: bool = False) -> str:
    """A secret named by `{ file = … }` or `{ env = … }`, never written inline."""
    if isinstance(table.raw.get(key), str):
        raise ConfigError(
            f"{table.where}.{key}: keep the value out of this file. "
            'use { file = "path" } or { env = "NAME" }'
        )
    if key not in table.raw:
        raise ConfigError(f"{table.where} needs {key}")
    with table.table(key) as source:
        if "env" in source.raw:
            name = source.take("env", str)
            value, origin = os.environ.get(name, ""), f"${name}"
        else:
            path = _within(base, source.take("file", str))
            if create and not path.exists():
                write_private(path, secrets.token_urlsafe(32) + "\n")
            value, origin = path.read_text("utf-8") if path.exists() else "", str(path)
    if not value.strip():
        raise ConfigError(f"{table.where}.{key}: {origin} is missing or empty")
    return value.strip()


def write_private(path: Path, text: str) -> None:
    """Replace `path` with a file only this user can read."""
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_name(f"{path.name}.{secrets.token_hex(4)}")
    descriptor = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(text)
    draft.replace(path)


def _note(table: Table) -> str | None:
    return " ".join(table.take("note", str, default="").split()) or None


def _person(table: Table) -> Person:
    with table:
        dm = table.take("dm", bool, default=True)
        instructions = table.take("instructions", bool, default=False)
        return Person(dm, instructions, _note(table))


def _channel(table: Table) -> Channel:
    with table:
        mentions_only = table.take("mentions_only", bool, default=False)
        note = _note(table)
        match table.take("deliver", str, default="after"):
            case "interrupt" | "after" as deliver:
                return Channel(deliver, mentions_only, note)
        raise ConfigError(f'{table.where}.deliver is "interrupt" or "after"')


def _wake(table: Table) -> Wake | None:
    with table:
        if not table.raw:
            return None
        # A link ends in the id, percent-encoded.
        link = table.take("thread", str).strip().rstrip("/")
        return Wake(
            unquote(link.rpartition("/")[2]),
            table.take("conversation_in_full_access", bool, default=False),
            table.take("conversation_wakes_per_hour", int, default=20),
        )


def _bot(name: str, table: Table, base: Path) -> BotConfig:
    with table:
        owner = table.take("owner", str)
        if not is_snowflake(owner):
            raise ConfigError(f"{table.where}.owner must be your discord user id")
        debounce_ms = table.take("debounce_ms", int, default=1500)
        if not 0 <= debounce_ms <= MAX_HOLD_MS:
            raise ConfigError(f"{table.where}.debounce_ms is 0 to {MAX_HOLD_MS}")
        secret = _secret(table, "secret", base, create=True)
        if len(secret) < 32:
            raise ConfigError(f"{table.where}.secret needs at least 32 characters")
        people = table.snowflakes("people")
        channels = table.snowflakes("channels")
        return BotConfig(
            name=name,
            token=_secret(table, "token", base),
            secret=secret,
            owner=owner,
            people={user: _person(entry) for user, entry in people.items()},
            channels={id: _channel(entry) for id, entry in channels.items()},
            debounce_ms=debounce_ms,
            attach_from=tuple(
                _within(base, str(folder)).resolve()
                for folder in table.take("attach_from", list, default=[])
            ),
            wake=_wake(table.table("t3")),
        )


def load(path: Path) -> Config:
    """Read and check the config. Relative paths start from its own folder."""
    path = path.expanduser().resolve()
    try:
        raw = tomllib.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"there is no config at {path}") from None
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"{path}: {error}") from None
    base = path.parent
    with Table(raw) as top:
        with top.table("server") as server:
            host = server.take("host", str, default="127.0.0.1")
            port = server.take("port", int, default=4319)
            state = _within(base, server.take("state", str, default="state"))
            discord_api = server.take("discord_api", str, default=DISCORD_API)
        with top.table("t3") as t3:
            t3_url = t3.take("url", str, default=DEFAULT_T3_URL)
        bots = top.table("bots")
        loaded = {name: _bot(name, bots.table(name), base) for name in list(bots.raw)}
    if not loaded:
        raise ConfigError(f"{path} configures no bots")
    for field in ("token", "secret"):
        if len({getattr(bot, field) for bot in loaded.values()}) < len(loaded):
            raise ConfigError(f"two bots share one {field}")
    return Config(path, host, port, state, discord_api, t3_url, loaded)
