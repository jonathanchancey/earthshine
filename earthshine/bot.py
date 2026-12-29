"""One Discord bot: which messages reach its agent, and what the agent may do."""

import asyncio
import base64
import contextlib
import logging
import random
from collections.abc import Callable, Coroutine, Mapping, Sequence
from pathlib import Path
from typing import Any

from earthshine import messages
from earthshine.config import BotConfig
from earthshine.config import Channel as Rule
from earthshine.gateway import CATCH_UP_SECONDS, Gateway, Line, Refused, settled
from earthshine.ledger import Channel, Ledger, Message, now_ms
from earthshine.messages import MediaRef, Record

MAX_FILES = 10
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_MEDIA_BYTES = 3 * 1024 * 1024

log = logging.getLogger(__name__)


class Signal:
    """Wakes everyone who is waiting. Look at the state first, then wait: nothing
    else runs in between, so no change is missed."""

    def __init__(self) -> None:
        self._event = asyncio.Event()

    def give(self) -> None:
        self._event.set()
        self._event = asyncio.Event()

    async def wait(self, seconds: float | None = None) -> None:
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                await self._event.wait()


class Bot:
    def __init__(self, config: BotConfig, ledger: Ledger, api: str) -> None:
        self.config = config
        self.name = config.name
        self.ledger = ledger
        self.gateway = Gateway(config.token, api, self._hear, self._listens)
        self.published = Signal()
        # Called with a channel's id once the bot has spoken or reacted there.
        self.on_answered: list[Callable[[str], None]] = []
        self._held = Signal()
        self._work: set[asyncio.Task[Any]] = set()
        # Positions reached while catching up, kept back until that is done.
        self._ahead: dict[str, str] = {}
        self._catching_up = 0

    async def run(self) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self.gateway.run())
            tasks.create_task(self._release())

    def _start[T](self, work: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        """Run `work` to its end, whether or not anyone still waits for it."""
        task = asyncio.create_task(work)
        self._work.add(task)
        task.add_done_callback(self._work.discard)
        return task

    async def _ask(self, op: str, /, **fields: object) -> Any:  # noqa: ANN401
        return await settled(self._start(self.gateway.ask(op, **fields)))

    # -- what arrives -----------------------------------------------------

    def _hear(self, line: Line) -> None:
        match line["type"]:
            case "status":
                log.info("%s is %s", self.name, line["state"])
                if line["state"] == "online":
                    self._start(self._catch_up())
            case "fatal":
                log.error("%s stopped: %s", self.name, line["detail"])
            case "message":
                self._message(line["message"])
            case "reaction":
                self._reaction(line["reaction"])
            case "typing":
                self.ledger.someone_typing(self.name, line["channel_id"])
                self._held.give()

    async def _catch_up(self) -> None:
        """Fetch what was said while the bot was away. A live message arriving
        meanwhile must not move a position past ones still being fetched, or a
        crash here would lose them."""
        self._catching_up += 1
        try:
            channels = [
                {"channel_id": channel.id, "after": seen}
                for channel, seen in self.ledger.positions(self.name)
                if self._allowed(channel)
            ]
            if channels:
                ask = self.gateway.ask("catch_up", channels=channels)
                await settled(self._start(ask), CATCH_UP_SECONDS)
        except Refused as error:
            log.warning("%s could not catch up: %s", self.name, error)
        finally:
            self._catching_up -= 1
            if not self._catching_up:
                for channel, message in self._ahead.items():
                    self.ledger.seen(self.name, channel, message)
                self._ahead.clear()

    def _seen(self, channel: str, message: str) -> None:
        if self._catching_up:
            newest = max(int(self._ahead.get(channel, "0")), int(message))
            self._ahead[channel] = str(newest)
        else:
            self.ledger.seen(self.name, channel, message)

    def _rule(self, channel: str, parent: str | None) -> Rule | None:
        """How a server channel is listened to. A thread follows its channel."""
        return self.config.channels.get(channel) or self.config.channels.get(
            parent or ""
        )

    def _listens(self, channel: str, parent: str | None) -> bool:
        return self._rule(channel, parent) is not None

    def note(self, author: str, channel: Channel) -> str | None:
        """What the owner says about someone or, failing that, about the channel."""
        person = self.config.people.get(author)
        if person and person.note:
            return person.note
        rule = self._rule(channel.id, channel.parent)
        return rule.note if rule else None

    def _quiet_ms(self, *, dm: bool) -> int:
        """How long a channel must be quiet first. In a server it varies, so bots
        woken by one message start apart and the later one sees the earlier."""
        quiet = self.config.debounce_ms
        return quiet if dm or not quiet else quiet + 500 + random.randrange(2001)

    def _message(self, raw: Mapping[str, Any]) -> None:
        author, dm = raw["author"]["id"], raw["is_dm"]
        own = author == self.gateway.user_id
        rule = None if dm else self._rule(raw["channel_id"], raw["parent_id"])
        if dm and not own and not self.config.may_dm(author):
            username = messages.one_line(raw["author"].get("username") or author)
            self.ledger.refuse(self.name, author, username)
            return
        if not dm and rule is None:
            return
        with self.ledger.writing():
            channel = self._place(raw, peer=author if dm and not own else None)
            self._seen(channel.id, raw["id"])
            if own or (rule and rule.mentions_only and not raw["mentions_me"]):
                return
            record = self._record(raw, channel, live=True)
            record["mentions_bot"] = raw["mentions_me"]
            record["delivery"] = rule.deliver if rule else "interrupt"
            if note := self.note(author, channel):
                record["note"] = note
            sent = messages.milliseconds(raw["timestamp"]) or now_ms()
            self._hold(raw["id"], "message.received", channel, record, sent)

    def _reaction(self, raw: Mapping[str, Any]) -> None:
        dm = raw["guild_id"] is None
        yours = raw["message_author_id"] == self.gateway.user_id
        if dm:
            wanted = self.config.may_dm(raw["author"]["id"])
        else:
            rule = self._rule(raw["channel_id"], raw["parent_id"])
            wanted = rule is not None and (
                not rule.mentions_only
                or yours
                or self.ledger.has_event(self.name, raw["message_id"])
            )
        if not wanted:
            return
        with self.ledger.writing():
            channel = self._place(raw, peer=raw["author"]["id"] if dm else None)
            target = self.ledger.message(
                self.name,
                channel.id,
                raw["message_id"],
                author_id=raw["message_author_id"],
            )
            record = messages.reaction_record(raw, channel, target, yours=yours)
            # In a DM a reaction can be the whole answer. In a server it is not
            # worth waking anyone for.
            record["delivery"] = "interrupt" if dm else "quiet"
            self._hold(raw["id"], "reaction.added", channel, record, now_ms())

    def _hold(
        self, id: str, name: str, channel: Channel, record: Record, sent: int
    ) -> None:
        delay = self._quiet_ms(dm=record["dm"])
        self.ledger.hold(
            self.name, id, name, channel.id, record, sent=sent, delay_ms=delay
        )
        self._held.give()

    async def _release(self) -> None:
        """Publish each channel's events once it has gone quiet."""
        while True:
            due = self.ledger.next_due(self.name)
            wait = None if due is None else (due - now_ms()) / 1000
            if wait is not None and wait <= 0:
                self.ledger.release(self.name)
                self.published.give()
            else:
                await self._held.wait(wait)

    # -- records ----------------------------------------------------------

    def _place(self, raw: Mapping[str, Any], peer: str | None = None) -> Channel:
        return self.ledger.channel(
            self.name,
            raw["channel_id"],
            name=raw.get("channel_name"),
            server=raw.get("guild_name"),
            parent=raw.get("parent_id"),
            peer=peer,
        )

    def _record(
        self,
        raw: Mapping[str, Any],
        channel: Channel,
        *,
        live: bool = False,
        reveal: bool = False,
    ) -> Record:
        """The message as a record, numbered and remembered."""
        author = raw["author"]["id"]
        met = self.ledger.message(self.name, channel.id, raw["id"], author_id=author)
        answers = raw.get("reply_to")
        reply = self.ledger.message(self.name, channel.id, answers) if answers else None
        record = messages.message_record(
            raw,
            channel,
            met.number,
            instructs=self.config.instructs(author),
            reply_to=reply.number if reply else None,
            reveal=reveal,
        )
        # Only a live message carries the name someone goes by in the server.
        name = record["author"].get("name") or record["author"]["username"]
        self.ledger.message(
            self.name,
            channel.id,
            raw["id"],
            author=name if live else None,
            excerpt=messages.excerpt(record),
        )
        return record

    # -- finding what the agent names -------------------------------------

    def _configured(self) -> list[tuple[Channel, Rule]]:
        """The channels in the config, numbered, with the names Discord gives."""
        cache: Any = self.gateway.client.cache
        found = []
        with self.ledger.writing():
            for id, rule in self.config.channels.items():
                known = cache.channels.get(id) or {}
                server = cache.guilds.get(str(known.get("guild_id"))) or {}
                channel = self.ledger.channel(
                    self.name, id, name=known.get("name"), server=server.get("name")
                )
                found.append((channel, rule))
        return found

    def _allowed(self, channel: Channel) -> bool:
        if channel.peer is not None:
            return self.config.may_dm(channel.peer)
        return self._rule(channel.id, channel.parent) is not None

    def _channel(self, written: str) -> Channel:
        """The channel `written` names, if the bot may act there."""
        self._configured()
        found = self.ledger.find_channels(self.name, written)
        usable = [channel for channel in found if self._allowed(channel)]
        if len(usable) == 1:
            return usable[0]
        if usable:
            choices = " or ".join(
                f"{channel.handle} (#{channel.name} in {channel.server})"
                for channel in usable
            )
            raise Refused(f"{written} could be {choices}. use the handle", "ambiguous")
        raise Refused(
            f"no channel you can use is called {written}. `channels` lists them, "
            "and a dm has the handle its messages came with",
            "not_found",
        )

    def _found(self, channel: Channel, number: int) -> Message:
        if message := self.ledger.find_message(self.name, channel.id, number):
            return message
        raise Refused(
            f"there is no message {number} in {channel.handle}. numbers come from "
            "events, history and what you sent",
            "not_found",
        )

    def _known(self, channel: Channel, number: int) -> Message:
        message = self._found(channel, number)
        if message.deleted:
            raise Refused(f"message {number} was deleted", "not_found")
        return message

    async def _own(self, channel: Channel, number: int) -> Message:
        """A message this bot sent. A bot that manages messages could change
        anyone's, so this is not left to Discord."""
        message = self._known(channel, number)
        author = message.author_id
        if author is None:
            raw = await self._ask(
                "reveal", channel_id=channel.id, message_id=message.id
            )
            author = raw["author"]["id"]
        if author != self.gateway.user_id:
            raise Refused(f"message {number} was not sent by this bot", "denied")
        return message

    def _attachable(self, files: Sequence[str]) -> list[str]:
        """The files, if each is inside a folder the config opens. The agent may
        be allowed to read less than this process can."""
        if len(files) > MAX_FILES:
            raise Refused(f"discord takes at most {MAX_FILES} files", "invalid")
        found = []
        for written in files:
            path = Path(written).expanduser().resolve()
            if not any(path.is_relative_to(root) for root in self.config.attach_from):
                raise Refused(
                    f"{written} is not in a folder this bot may attach from. its "
                    "owner can add one to attach_from",
                    "denied",
                )
            if not path.is_file():
                raise Refused(f"{written} is not a file", "not_found")
            if path.stat().st_size > MAX_FILE_BYTES:
                raise Refused(f"{path.name} is over 10 MiB", "invalid")
            found.append(str(path))
        return found

    # -- what the agent does ----------------------------------------------

    async def _say(
        self, op: str, text: str, files: Sequence[str], peer: str | None, **to: object
    ) -> Record:
        if not text.strip() and not files:
            raise Refused("there is nothing to send. give text or files", "invalid")
        paths = self._attachable(files)

        async def post() -> Record:
            sent = await self.gateway.ask(op, content=text, files=paths, **to)
            return self._said(sent["channel_id"], sent["ids"], text, peer)

        return await settled(self._start(post()))

    def _said(
        self, channel_id: str, ids: Sequence[str], text: str, peer: str | None
    ) -> Record:
        me = self.gateway.user or {}
        first = messages.one_line(messages.hide_spoilers(text), messages.EXCERPT_LIMIT)
        with self.ledger.writing():
            channel = self.ledger.channel(self.name, channel_id, peer=peer)
            self._seen(channel_id, ids[-1])
            numbers = [
                self.ledger.message(
                    self.name,
                    channel_id,
                    id,
                    author_id=self.gateway.user_id,
                    author=me.get("username"),
                    excerpt=(first or None) if id == ids[0] else None,
                ).number
                for id in ids
            ]
        self._answered(channel_id)
        return {"channel": channel.handle, "messages": numbers}

    def _answered(self, channel_id: str) -> None:
        for answered in self.on_answered:
            answered(channel_id)

    async def send(
        self,
        channel: str,
        text: str = "",
        reply_to: int | None = None,
        files: Sequence[str] = (),
    ) -> Record:
        place = self._channel(channel)
        target = self._known(place, reply_to).id if reply_to is not None else None
        return await self._say(
            "send", text, files, None, channel_id=place.id, reply_to=target
        )

    async def dm(
        self, text: str = "", user: str = "owner", files: Sequence[str] = ()
    ) -> Record:
        user = self.config.owner if user == "owner" else user
        if not self.config.may_dm(user):
            raise Refused("this bot only dms its owner and people they allow", "denied")
        return await self._say("dm", text, files, user, user_id=user)

    async def history(
        self, channel: str, limit: int = 20, before: int | None = None
    ) -> Record:
        place = self._channel(channel)
        # Only a position, so a deleted message will do.
        start = self._found(place, before).id if before is not None else None
        found = await self._ask(
            "history", channel_id=place.id, limit=limit, before=start
        )
        with self.ledger.writing():
            rows = [self._record(raw, place) for raw in found]
        return {"channel": place.handle, "messages": rows}

    async def reveal(self, channel: str, message: int) -> Record:
        place = self._channel(channel)
        id = self._known(place, message).id
        raw = await self._ask("reveal", channel_id=place.id, message_id=id)
        with self.ledger.writing():
            return self._record(raw, place, reveal=True)

    async def react(self, channel: str, message: int, emoji: str) -> Record:
        place = self._channel(channel)
        target = self._known(place, message)
        # A custom emoji reads as <:name:id>, and Discord takes name:id.
        wanted = messages.EMOTES.sub(r"\2:\3", emoji.strip())
        await self._ask(
            "react", channel_id=place.id, message_id=target.id, emoji=wanted
        )
        self._answered(place.id)
        return {"channel": place.handle, "message": message}

    async def edit(self, channel: str, message: int, text: str) -> Record:
        place = self._channel(channel)
        target = await self._own(place, message)
        raw = await self._ask(
            "edit", channel_id=place.id, message_id=target.id, content=text
        )
        with self.ledger.writing():
            return self._record(raw, place)

    async def delete(self, channel: str, message: int) -> Record:
        place = self._channel(channel)
        target = await self._own(place, message)
        await self._ask("delete", channel_id=place.id, message_id=target.id)
        self.ledger.forget_text(self.name, place.id, target.id)
        return {"channel": place.handle, "message": message}

    async def media(self, ref: str) -> bytes:
        named = MediaRef.parse(ref)
        if named is None:
            raise Refused("use a ref from an event or history", "invalid")
        where: dict[str, object] = {"kind": "emote", "asset_id": named.id}
        if named.channel:
            place = self._channel(named.channel)
            message = self._known(place, named.number)
            where |= {
                "kind": named.kind,
                "channel_id": place.id,
                "message_id": message.id,
            }
        else:
            where["animated"] = named.kind == "animated"
        data, offset = b"", 0
        while offset is not None:
            page = await self._ask("media", offset=offset, **where)
            data += base64.b64decode(page["data"])
            offset = page["next_offset"]
            if len(data) > MAX_MEDIA_BYTES:
                raise Refused("that file is over 3 MiB, too big to show", "invalid")
        return data

    async def channels(self) -> Record:
        """The channels in the config, whether or not anyone has spoken there."""
        return {
            "channels": [
                {
                    "channel": channel.handle,
                    "name": channel.name,
                    "server": channel.server,
                    "deliver": rule.deliver,
                    "mentions_only": rule.mentions_only,
                    "note": rule.note,
                }
                for channel, rule in self._configured()
            ]
        }

    async def status(self) -> Record:
        user = self.gateway.user or {}
        return {
            "bot": self.name,
            "state": self.gateway.state,
            "detail": self.gateway.detail,
            "username": user.get("username"),
            "id": self.gateway.user_id,
        }

    async def typing(self, channel_id: str) -> None:
        """Show the bot typing for about ten seconds. Nobody waits on this, so a
        failure is only noted."""
        try:
            await self._ask("typing", channel_id=channel_id)
        except Refused as error:
            log.info("%s could not show typing: %s", self.name, error)
