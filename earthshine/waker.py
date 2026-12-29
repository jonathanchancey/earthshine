"""Wakes a T3 Code thread when its bot hears something.

T3 cannot subscribe to another server's events, so this carries them over. One
bot serves one long-lived thread: the events since the last wake become a letter,
the letter is sent as a message, and the bot shows itself typing until it answers,
the turn ends, or it has plainly gone on with other work.
"""

import asyncio
import dataclasses
import functools
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from earthshine import messages
from earthshine.bot import Bot
from earthshine.config import Wake
from earthshine.gateway import Refused
from earthshine.ledger import Event, Letter
from earthshine.t3 import T3, SignedOut, T3Error, Unreachable

CLOSING = (
    "[from discord. answer there with the discord tools, if at all: what you write "
    "in this thread stays in t3 code]"
)
MAX_EVENTS = 200
# T3 takes 120,000 characters in a message.
MAX_LETTER = 100_000
# Refusals of one message, where any other may still be taken.
FAULTS = {"thread_not_sendable", "invalid_request", "failed", "-32602"}
# Discord shows typing for about ten seconds after each request.
TYPING_MS = 7000
# A turn can run for hours, and may choose to leave a message unanswered.
TYPING_SECONDS = 120.0
RETRY_SECONDS = (1, 2, 5, 15, 30, 60)
WARN_DAYS = 3
HOUR = 3600.0

WORKING = {"preparing", "starting", "running"}
FINISHED = {"idle", "completed", "failed", "interrupted", "cancelled", "rolled_back"}

log = logging.getLogger(__name__)


class Waker:
    def __init__(self, bot: Bot, wake: Wake, t3: T3) -> None:
        self.bot = bot
        self.wake = wake
        self.t3 = t3
        # Channels each running turn has yet to answer in, and when to stop typing
        # there, by run.
        self._turns: dict[str, dict[str, float]] = {}
        self._watching: set[asyncio.Task[None]] = set()
        # When a message from someone who is not an instructor last woke the thread.
        self._wakes: deque[float] = deque()
        # What the owner was told, until a letter arrives again.
        self._told: set[str] = set()
        # Channels told that a turn failed, until one succeeds.
        self._failed: set[str] = set()
        self._warned = False
        bot.on_answered.append(self._answered)

    async def run(self) -> None:
        while True:
            letter = self.bot.ledger.pending(self.bot.name) or await self._next_letter()
            await self._deliver(letter)

    # -- writing the letter -----------------------------------------------

    async def _next_letter(self) -> Letter:
        """Wait until something should wake the thread, and write it up."""
        ledger, name = self.bot.ledger, self.bot.name
        while True:
            events = self._unread()
            wakes = [e for e in events if e.data["delivery"] != "quiet"]
            pause = None
            if wakes:
                trusted = any(self._trusted(event) for event in wakes)
                pause = 0 if trusted else self._pause()
            if pause != 0:
                await self.bot.published.wait(pause)
            elif letter := await self._write(events):
                ledger.write_letter(name, letter)
                return letter
            else:
                ledger.settle(name, events[-1].seq)

    def _unread(self) -> list[Event]:
        """What the thread has not had. Of a long pile, what instructors said and
        the newest of the rest, so nobody else can bury them."""
        ledger, name = self.bot.ledger, self.bot.name
        events = ledger.after(name, ledger.taken(name), -1)
        for event in events:
            # The config may have changed since it was heard.
            if "standing" in event.data:
                trusted = self._trusted(event)
                event.data["standing"] = messages.standing(instructs=trusted)
                channel = ledger.channel(name, event.channel)
                author = event.data["author"]["id"]
                event.data["note"] = self.bot.note(author, channel)
        newest = len(events) - MAX_EVENTS
        return [e for at, e in enumerate(events) if at >= newest or self._trusted(e)]

    def _trusted(self, event: Event) -> bool:
        return self.bot.config.instructs(event.data["author"]["id"])

    def _pause(self) -> float:
        """How long until people who are not instructors may wake the thread again.
        Two bots answering each other would otherwise never stop."""
        now = time.monotonic()
        while self._wakes and now - self._wakes[0] >= HOUR:
            self._wakes.popleft()
        if len(self._wakes) < self.wake.conversation_wakes_per_hour:
            return 0
        return HOUR - (now - self._wakes[0]) if self._wakes else HOUR

    async def _write(self, events: Sequence[Event]) -> Letter | None:
        """The letter for these events, or None when none of them may wake the
        thread."""
        kept = [event for event in events if self._trusted(event)]
        if len(kept) < len(events) and await self._takes_conversation():
            kept = list(events)
        delivery = {event.data["delivery"] for event in kept}
        if not delivery - {"quiet"}:
            return None
        blocks: list[str] = []
        noted: set[str] = set()
        for event in kept:
            if note := event.data.get("note"):
                # Once in a letter is enough.
                event.data["note"] = None if note in noted else note
                noted.add(note)
            block = messages.written(event)
            # Measured as sent: quoting and escaping can triple what was said.
            if blocks and sum(map(len, blocks)) + len(block) > MAX_LETTER:
                break
            blocks.append(block)
        whole = len(blocks) == len(kept)
        kept = kept[: len(blocks)]
        if not any(self._trusted(event) for event in kept):
            self._wakes.append(time.monotonic())
        upto = events[-1].seq if whole else kept[-1].seq
        return Letter(
            id=f"discord-{self.bot.ledger.cursor(upto)}",
            upto=upto,
            text="\n\n".join([*blocks, CLOSING]),
            mode="auto" if "interrupt" in delivery else "queue",
            channels=list(dict.fromkeys(event.channel for event in kept)),
        )

    async def _takes_conversation(self) -> bool:
        """Whether words from people who are not instructors may reach the thread.
        One with full access could act on them with nobody to stop it."""
        if self.wake.conversation_in_full_access:
            return True
        thread = await self._until_answered(self._thread)
        if thread["runtimeMode"] != "full-access":
            return True
        log.warning(
            "%s left out messages from people who are not instructors: its thread "
            "has full access. lower its permission mode, or set "
            "conversation_in_full_access",
            self.bot.name,
        )
        return False

    # -- sending it -------------------------------------------------------

    async def _until_answered(
        self, ask: Callable[[], Awaitable[dict[str, Any]]]
    ) -> dict[str, Any]:
        """What T3 Code answers, however long it takes to be there and willing."""
        attempt = 0
        while True:
            try:
                return await ask()
            except SignedOut:
                problem = (
                    "t3 code needs you to sign in again. run "
                    "`python -m earthshine login` where this bot runs"
                )
            except Unreachable as error:
                problem = f"t3 code is not answering: {error}"
            except T3Error as error:
                if error.code in FAULTS:
                    raise
                problem = f"t3 code refused: {error}"
            log.warning("%s: %s", self.bot.name, problem)
            # A restart of T3 Code is not worth a message.
            if attempt >= 3:
                await self._tell_owner(f"{problem}\n-# your messages are kept")
            await asyncio.sleep(RETRY_SECONDS[min(attempt, len(RETRY_SECONDS) - 1)])
            attempt += 1

    async def _deliver(self, letter: Letter) -> None:
        """Send the letter. The same id and text make a repeat the same send."""
        ledger, name = self.bot.ledger, self.bot.name
        send = functools.partial(
            self.t3.call,
            "t3_thread_send",
            threadId=self.wake.thread,
            message=letter.text,
            mode=letter.mode,
            clientRequestId=f"{letter.id}-{letter.mode}",
        )
        try:
            sent = await self._until_answered(send)
        except T3Error as error:
            if error.code == "thread_not_sendable" and letter.mode != "queue":
                # The turn waits on a question, which no message may answer or
                # break into. Queued, it is read once that is settled.
                ledger.write_letter(name, dataclasses.replace(letter, mode="queue"))
                return
            # Trying again would hold up everything said since.
            log.warning("%s dropped a letter: %s", name, error)
            ledger.settle(name, letter.upto)
            await self._tell_owner(f"t3 code would not take a message: {error}")
            return
        ledger.settle(name, letter.upto)
        self._told.clear()
        log.info("%s woke its thread (%s)", name, sent["delivery"])
        self._follow(str(sent["runId"]), str(sent["status"]), letter.channels)
        days = self.t3.days_left()
        if days is not None and days < WARN_DAYS and not self._warned:
            self._warned = True
            await self._tell_owner(
                "the t3 code sign-in ends in under three days. run "
                "`python -m earthshine login` where this bot runs"
            )

    # -- while the turn runs ----------------------------------------------

    def _answered(self, channel: str) -> None:
        for channels in self._turns.values():
            channels.pop(channel, None)

    def _follow(self, run: str, status: str, channels: Sequence[str]) -> None:
        until = dict.fromkeys(channels, time.monotonic() + TYPING_SECONDS)
        if run in self._turns:
            self._turns[run].update(until)
            return
        self._turns[run] = until
        task = asyncio.create_task(self._watch(run, status, channels[-1]))
        self._watching.add(task)
        task.add_done_callback(self._watching.discard)

    async def _watch(self, run: str, status: str, last: str) -> None:
        """See a turn through, and say so if it fails."""
        try:
            status = await self._ended(run, status)
        except (T3Error, Unreachable, SignedOut) as error:
            log.info("%s lost sight of a turn: %s", self.bot.name, error)
        finally:
            del self._turns[run]
        if status == "completed":
            self._failed.clear()
        elif status == "failed" and last not in self._failed:
            self._failed.add(last)
            await self._say(last, "the turn failed. the reason is in t3 code")

    async def _ended(self, run: str, status: str) -> str:
        """How the turn ended. The bot shows itself typing at first."""
        asked = False
        while status not in FINISHED:
            if status in WORKING and not asked:
                for channel, until in list(self._turns[run].items()):
                    if time.monotonic() < until:
                        await self.bot.typing(channel)
            seen = await self.t3.call(
                "t3_thread_wait",
                threadId=self.wake.thread,
                runId=run,
                timeoutMs=TYPING_MS,
            )
            status = str(seen["status"])
            # The wait says nothing of a question or approval in the way.
            asked = (
                status not in FINISHED and (await self._thread())["pendingRequestCount"]
            )
            if asked:
                await self._tell_owner("i need an answer from you in t3 code")
        return status

    async def _thread(self) -> dict[str, Any]:
        seen = await self.t3.call("t3_thread_read", threadId=self.wake.thread, limit=1)
        return seen["thread"]

    async def _tell_owner(self, text: str) -> None:
        """A small line in the owner's DM, once until things work again."""
        text = text[:500]
        if text in self._told:
            return
        self._told.add(text)
        try:
            await self.bot.dm(f"-# {text}")
        except Refused as error:
            log.warning("%s could not tell its owner: %s", self.bot.name, error)

    async def _say(self, channel: str, text: str) -> None:
        try:
            await self.bot.send(channel, f"-# {text}")
        except Refused as error:
            log.warning("%s could not say a turn failed: %s", self.bot.name, error)
