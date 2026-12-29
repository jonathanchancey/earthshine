"""What has to survive a restart, in one SQLite file.

A channel the bot meets gets a short handle and a message a number, so an agent
reads "message 12 in c3" and never handles a snowflake. An event waits in `held`
until its channel goes quiet, then moves to `events`, whose rowid is the order
every subscriber sees.
"""

import contextlib
import json
import re
import secrets
import sqlite3
import time
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from earthshine.config import MAX_HOLD_MS

# Older events are dropped. A cursor from before them is answered as a gap.
KEEP_EVENTS_MS = 7 * 24 * 60 * 60 * 1000
KEEP_REQUESTS = 50

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY, value TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS channels (
  bot TEXT NOT NULL, id TEXT NOT NULL, handle INTEGER NOT NULL,
  name TEXT, server TEXT, parent TEXT, peer TEXT, last_seen TEXT,
  PRIMARY KEY (bot, id), UNIQUE (bot, handle)
) STRICT;
CREATE TABLE IF NOT EXISTS messages (
  bot TEXT NOT NULL, channel TEXT NOT NULL, number INTEGER NOT NULL,
  id TEXT NOT NULL, author_id TEXT, author TEXT, excerpt TEXT,
  deleted INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (bot, channel, number), UNIQUE (bot, channel, id)
) STRICT;
CREATE TABLE IF NOT EXISTS requests (
  bot TEXT NOT NULL, user_id TEXT NOT NULL, username TEXT NOT NULL,
  last_at INTEGER NOT NULL, count INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (bot, user_id)
) STRICT;
CREATE TABLE IF NOT EXISTS held (
  id INTEGER PRIMARY KEY, bot TEXT NOT NULL, event_id TEXT NOT NULL,
  name TEXT NOT NULL, channel TEXT NOT NULL, data TEXT NOT NULL,
  sent INTEGER NOT NULL, at INTEGER NOT NULL, due INTEGER NOT NULL,
  UNIQUE (bot, event_id)
) STRICT;
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, bot TEXT NOT NULL,
  event_id TEXT NOT NULL, name TEXT NOT NULL, channel TEXT NOT NULL,
  data TEXT NOT NULL, sent INTEGER NOT NULL, at INTEGER NOT NULL,
  UNIQUE (bot, event_id)
) STRICT;
CREATE TABLE IF NOT EXISTS letters (
  bot TEXT PRIMARY KEY, taken INTEGER NOT NULL,
  id TEXT, upto INTEGER, text TEXT, mode TEXT, channels TEXT
) STRICT;
"""


def now_ms() -> int:
    return time.time_ns() // 1_000_000


@dataclass(frozen=True)
class Channel:
    id: str
    handle: str
    name: str | None
    server: str | None
    # The channel a thread is in, and the person a DM is with.
    parent: str | None
    peer: str | None


@dataclass(frozen=True)
class Message:
    id: str
    number: int
    author_id: str | None
    author: str | None
    excerpt: str | None
    deleted: bool


@dataclass(frozen=True)
class Event:
    seq: int
    event_id: str
    name: str
    channel: str
    data: dict[str, Any]
    # When it happened, which is not when it was heard of after an absence.
    sent: int


@dataclass(frozen=True)
class Page:
    events: list[Event]
    # The positions before the first of these events and after the last.
    start: str
    cursor: str
    truncated: bool
    more: bool


@dataclass(frozen=True)
class Letter:
    """Events written up for a T3 Code thread and not yet known to have arrived.
    Its id and text are fixed before the first attempt, so a retry is the same
    send to T3 and never a second message."""

    id: str
    upto: int
    text: str
    mode: str
    channels: list[str]


def _channel(row: sqlite3.Row) -> Channel:
    names = (row["name"], row["server"], row["parent"], row["peer"])
    return Channel(row["id"], f"c{row['handle']}", *names)


def _message(row: sqlite3.Row) -> Message:
    deleted = bool(row["deleted"])
    known = (row["author_id"], row["author"], row["excerpt"])
    return Message(row["id"], row["number"], *known, deleted)


def _event(row: sqlite3.Row) -> Event:
    data = json.loads(row["data"])
    where = (row["event_id"], row["name"], row["channel"])
    return Event(row["seq"], *where, data, row["sent"])


class Ledger:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, autocommit=True)
        path.chmod(0o600)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode = WAL")
        # A power cut can undo the last moments, positions and events together.
        self.db.execute("PRAGMA synchronous = NORMAL")
        self.db.executescript(SCHEMA)
        # Names this file, so a cursor outlives a restart but not a new database.
        self.db.execute(
            "INSERT OR IGNORE INTO meta VALUES ('epoch', ?)", (secrets.token_hex(4),)
        )
        (self.epoch,) = self.one("SELECT value FROM meta WHERE key = 'epoch'")

    def close(self) -> None:
        self.db.close()

    @contextlib.contextmanager
    def writing(self) -> Generator[None]:
        """Everything inside commits together or not at all."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def one(self, sql: str, *values: object) -> Any:  # noqa: ANN401
        return self.db.execute(sql, values).fetchone()

    def all(self, sql: str, *values: object) -> list[sqlite3.Row]:
        return self.db.execute(sql, values).fetchall()

    # -- names ------------------------------------------------------------

    def channel(
        self,
        bot: str,
        id: str,
        *,
        name: str | None = None,
        server: str | None = None,
        parent: str | None = None,
        peer: str | None = None,
    ) -> Channel:
        """The channel, given the next handle if it is new. What is learnt of it
        is kept until something newer is."""
        return _channel(
            self.one(
                """INSERT INTO channels (bot, id, handle, name, server, parent, peer)
                VALUES (?1, ?2, (SELECT coalesce(max(handle), 0) + 1 FROM channels
                WHERE bot = ?1), ?3, ?4, ?5, ?6) ON CONFLICT (bot, id) DO UPDATE SET
                name = coalesce(excluded.name, name),
                server = coalesce(excluded.server, server),
                parent = coalesce(excluded.parent, parent),
                peer = coalesce(excluded.peer, peer) RETURNING *""",
                bot,
                id,
                name,
                server,
                parent,
                peer,
            )
        )

    def find_channels(self, bot: str, written: str) -> list[Channel]:
        """The channels `written` could mean: a handle (c3), an id, a name
        (general, #general), or a name in one server (Server/general)."""
        text = written.strip()
        if re.fullmatch(r"[cC]\d{1,9}", text):
            handle = int(text[1:])
            rows = self.all(
                "SELECT * FROM channels WHERE bot = ? AND handle = ?", bot, handle
            )
        else:
            server, slash, name = text.rpartition("/")
            rows = self.all(
                """SELECT * FROM channels WHERE bot = ?1 AND (id = ?2
                OR lower(name) = lower(?3) AND (?4 = '' OR lower(server) = lower(?5)))
                ORDER BY handle""",
                bot,
                text,
                name.removeprefix("#"),
                slash,
                server,
            )
        return [_channel(row) for row in rows]

    def message(
        self,
        bot: str,
        channel: str,
        id: str,
        *,
        author_id: str | None = None,
        author: str | None = None,
        excerpt: str | None = None,
    ) -> Message:
        """The message, given the channel's next number if it is new."""
        return _message(
            self.one(
                """INSERT INTO messages (bot, channel, number, id, author_id, author,
                excerpt) VALUES (?1, ?2, (SELECT coalesce(max(number), 0) + 1 FROM
                messages WHERE bot = ?1 AND channel = ?2), ?3, ?4, ?5, ?6)
                ON CONFLICT (bot, channel, id) DO UPDATE SET
                author_id = coalesce(excluded.author_id, author_id),
                author = coalesce(excluded.author, author),
                excerpt = CASE WHEN deleted = 0
                  THEN coalesce(excluded.excerpt, excerpt) END RETURNING *""",
                bot,
                channel,
                id,
                author_id,
                author,
                excerpt,
            )
        )

    def find_message(self, bot: str, channel: str, number: int) -> Message | None:
        row = self.one(
            "SELECT * FROM messages WHERE bot = ? AND channel = ? AND number = ?",
            bot,
            channel,
            number,
        )
        return _message(row) if row else None

    def forget_text(self, bot: str, channel: str, id: str) -> None:
        """Mark a message deleted. Its number is never given to another."""
        self.db.execute(
            """UPDATE messages SET deleted = 1, excerpt = NULL
            WHERE bot = ? AND channel = ? AND id = ?""",
            (bot, channel, id),
        )

    # -- where reading left off -------------------------------------------

    def seen(self, bot: str, channel: str, message: str) -> None:
        """Move a known channel's position forward, never back."""
        self.db.execute(
            """UPDATE channels SET last_seen = ?3 WHERE bot = ?1 AND id = ?2 AND
            (last_seen IS NULL OR CAST(last_seen AS INTEGER) < CAST(?3 AS INTEGER))""",
            (bot, channel, message),
        )

    def positions(self, bot: str) -> list[tuple[Channel, str]]:
        """Each channel something was read in, and the last message read there."""
        rows = self.all(
            """SELECT * FROM channels WHERE bot = ? AND last_seen IS NOT NULL
            ORDER BY handle""",
            bot,
        )
        return [(_channel(row), row["last_seen"]) for row in rows]

    # -- people turned away -----------------------------------------------

    def refuse(self, bot: str, user_id: str, username: str) -> None:
        """Note who tried to DM the bot, so its owner can let them in."""
        self.db.execute(
            """INSERT INTO requests (bot, user_id, username, last_at)
            VALUES (?, ?, ?, ?) ON CONFLICT (bot, user_id) DO UPDATE SET
            username = excluded.username, last_at = excluded.last_at,
            count = count + 1""",
            (bot, user_id, username, now_ms()),
        )
        self.db.execute(
            """DELETE FROM requests WHERE bot = ?1 AND user_id NOT IN (SELECT user_id
            FROM requests WHERE bot = ?1 ORDER BY last_at DESC LIMIT ?2)""",
            (bot, KEEP_REQUESTS),
        )

    def requests(self, bot: str) -> list[sqlite3.Row]:
        return self.all(
            "SELECT * FROM requests WHERE bot = ? ORDER BY last_at DESC", bot
        )

    # -- events -----------------------------------------------------------

    def hold(
        self,
        bot: str,
        event_id: str,
        name: str,
        channel: str,
        data: dict[str, Any],
        *,
        sent: int,
        delay_ms: int,
    ) -> bool:
        """Keep an event back until its channel has been quiet for `delay_ms`.
        A new one restarts the wait for everything held there, up to the cap.
        False when the event is already known."""
        if self.has_event(bot, event_id):
            return False
        now = now_ms()
        self.db.execute(
            """INSERT INTO held (bot, event_id, name, channel, data, sent, at, due)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (bot, event_id, name, channel, json.dumps(data), sent, now, now),
        )
        self.db.execute(
            "UPDATE held SET due = min(?, at + ?) WHERE bot = ? AND channel = ?",
            (now + delay_ms, MAX_HOLD_MS, bot, channel),
        )
        return True

    def someone_typing(self, bot: str, channel: str) -> None:
        """Hold what is still waiting there to the cap. It never reopens a wait
        that is over."""
        self.db.execute(
            "UPDATE held SET due = at + ? WHERE bot = ? AND channel = ? AND due > ?",
            (MAX_HOLD_MS, bot, channel, now_ms()),
        )

    def next_due(self, bot: str) -> int | None:
        return self.one("SELECT min(due) FROM held WHERE bot = ?", bot)[0]

    def release(self, bot: str) -> int:
        """Publish every channel whose wait is over, whole, in the order its
        events came. Returns how many there were."""
        now = now_ms()
        due = """bot = ?1 AND channel IN
            (SELECT channel FROM held WHERE bot = ?1 AND due <= ?2)"""
        with self.writing():
            released = self.db.execute(
                f"""INSERT INTO events (bot, event_id, name, channel, data, sent, at)
                SELECT bot, event_id, name, channel, data, sent, at FROM held
                WHERE {due} ORDER BY id""",  # noqa: S608
                (bot, now),
            ).rowcount
            self.db.execute(f"DELETE FROM held WHERE {due}", (bot, now))  # noqa: S608
            self.db.execute("DELETE FROM events WHERE at < ?", (now - KEEP_EVENTS_MS,))
        return released

    def has_event(self, bot: str, event_id: str) -> bool:
        row = self.one(
            """SELECT 1 FROM events WHERE bot = ?1 AND event_id = ?2 UNION ALL
            SELECT 1 FROM held WHERE bot = ?1 AND event_id = ?2""",
            bot,
            event_id,
        )
        return row is not None

    def head(self) -> int:
        """The newest position, kept even after its event is dropped."""
        row = self.one("SELECT seq FROM sqlite_sequence WHERE name = 'events'")
        return row[0] if row else 0

    def after(
        self, bot: str, seq: int, limit: int, name: str = "", oldest: int = 0
    ) -> list[Event]:
        """Events past `seq` in order, of one type and no older than asked."""
        rows = self.all(
            """SELECT * FROM events WHERE bot = ?1 AND seq > ?2 AND
            ?4 IN ('', name) AND sent >= ?5 ORDER BY seq LIMIT ?3""",
            bot,
            seq,
            limit,
            name,
            oldest,
        )
        return [_event(row) for row in rows]

    def cursor(self, seq: int) -> str:
        return f"{self.epoch}.{seq}"

    def page(
        self,
        bot: str,
        name: str,
        cursor: str | None,
        *,
        limit: int,
        max_age_ms: int | None = None,
    ) -> Page:
        """What a subscriber at `cursor` has not seen. No cursor means from now."""
        head = self.head()
        now = self.cursor(head)
        if cursor is None:
            return Page([], now, now, truncated=False, more=False)
        epoch, _, written = cursor.rpartition(".")
        if epoch != self.epoch or not written.isdecimal() or int(written) > head:
            return Page([], now, now, truncated=True, more=False)
        oldest = 0 if max_age_ms is None else now_ms() - max_age_ms
        too_old = self.one(
            """SELECT count(*) FROM events
            WHERE bot = ? AND name = ? AND seq > ? AND sent < ?""",
            bot,
            name,
            int(written),
            oldest,
        )[0]
        kept_from = (self.one("SELECT min(seq) FROM events")[0] or head + 1) - 1
        start = max(int(written), kept_from)
        found = self.after(bot, start, limit + 1, name, oldest)
        more = len(found) > limit
        reached = found[limit - 1].seq if more else head
        return Page(
            found[:limit],
            self.cursor(start),
            self.cursor(reached),
            truncated=start > int(written) or bool(too_old),
            more=more,
        )

    # -- the T3 Code thread's position ------------------------------------

    def taken(self, bot: str) -> int:
        """The last event written up for the thread. A new bot starts from now."""
        self.db.execute(
            "INSERT OR IGNORE INTO letters (bot, taken) VALUES (?, ?)",
            (bot, self.head()),
        )
        return self.one("SELECT taken FROM letters WHERE bot = ?", bot)[0]

    def pending(self, bot: str) -> Letter | None:
        row = self.one("SELECT * FROM letters WHERE bot = ? AND id IS NOT NULL", bot)
        if row is None:
            return None
        channels = json.loads(row["channels"])
        return Letter(row["id"], row["upto"], row["text"], row["mode"], channels)

    def write_letter(self, bot: str, letter: Letter) -> None:
        self.db.execute(
            """UPDATE letters SET id = ?, upto = ?, text = ?, mode = ?, channels = ?
            WHERE bot = ?""",
            (
                letter.id,
                letter.upto,
                letter.text,
                letter.mode,
                json.dumps(letter.channels),
                bot,
            ),
        )

    def settle(self, bot: str, upto: int) -> None:
        """The thread has everything up to here."""
        self.db.execute(
            """UPDATE letters SET taken = ?, id = NULL, upto = NULL, text = NULL,
            mode = NULL, channels = NULL WHERE bot = ?""",
            (upto, bot),
        )
