"""What the owner needs to write the config: ids, permissions and who asked."""

import contextlib
from collections.abc import Iterator
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

from earthshine.config import SOURCE, BotConfig, Config
from earthshine.gateway import albedo_discord
from earthshine.ledger import Ledger
from earthshine.messages import one_line
from earthshine.t3 import T3

# View channels, send messages (threads too), read history, react, attach files.
PERMISSIONS = 1 << 10 | 1 << 11 | 1 << 38 | 1 << 16 | 1 << 6 | 1 << 15
# The message content intent, granted outright or for a bot in few servers.
CONTENT_FLAGS = 1 << 18 | 1 << 19
LISTED = (0, 2, 5, 15)

type Json = dict[str, Any]


def _channel(bot: BotConfig, channel: Json) -> str:
    rule = bot.channels.get(channel["id"])
    heard = "ignored"
    if rule:
        heard = rule.deliver + (", mentions only" if rule.mentions_only else "")
    return f"    {channel['id']}  #{one_line(channel['name'])}  {heard}"


async def _connection(bot: BotConfig, api: str) -> list[str]:
    """What Discord says about the bot, by its token alone."""
    rest = albedo_discord.Rest(api, bot.token, None)
    me = await rest.call("GET", "/users/@me")
    application = await rest.call("GET", "/applications/@me")
    query = {
        "client_id": application["id"],
        "scope": "bot",
        "permissions": PERMISSIONS,
    }
    lines = [
        f"  @{me['username']}",
        f"  invite: https://discord.com/oauth2/authorize?{urlencode(query)}",
    ]
    if not application.get("flags", 0) & CONTENT_FLAGS:
        lines.append(
            "  the message content intent is off. turn it on under bot in the "
            "discord developer portal, or the bot cannot connect"
        )
    if SOURCE not in application.get("description", ""):
        lines.append(
            "  its profile does not say where its source is, and the license wants "
            f"people offered it. add {SOURCE} to the description in the developer "
            "portal"
        )
    for guild in await rest.call("GET", "/users/@me/guilds"):
        lines.append(f"  {one_line(guild['name'])}")
        channels = await rest.call("GET", f"/guilds/{guild['id']}/channels")
        lines += [_channel(bot, c) for c in channels if c["type"] in LISTED]
    return lines


def _turned_away(ledger: Ledger, bot: BotConfig) -> Iterator[str]:
    asked = [row for row in ledger.requests(bot.name) if not bot.may_dm(row["user_id"])]
    if asked:
        yield "  tried to dm this bot. usernames change, so check the id:"
    for row in asked:
        last = f"{datetime.fromtimestamp(row['last_at'] / 1000):%Y-%m-%d %H:%M}"  # noqa: DTZ006
        yield f"    {row['user_id']}  @{row['username']}  {row['count']}x, last {last}"


async def describe(config: Config, t3: T3) -> list[str]:
    lines: list[str] = []
    with contextlib.closing(Ledger(config.state / "discord.sqlite")) as ledger:
        for bot in config.bots.values():
            lines.append(bot.name)
            try:
                lines += await _connection(bot, config.discord_api)
            except (albedo_discord.RestError, OSError) as error:
                lines.append(f"  discord: {error}")
            lines += _turned_away(ledger, bot)
            if bot.wake:
                lines.append(f"  wakes t3 code thread {bot.wake.thread}")
    if any(bot.wake for bot in config.bots.values()):
        days = t3.days_left()
        left = "no" if days is None else f"yes, for {days:.0f} more days"
        lines.append(f"signed in to t3 code: {left}")
    return lines
