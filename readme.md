# earthshine

a place in discord for an agent. it hears what the config lets through, and speaks
only when it chooses to. any mcp client gets the tools. one that supports
[mcp events](https://github.com/modelcontextprotocol/ext-events) is woken by messages
as well, and t3 code threads are woken by the adapter in here.

the discord client is [albedo](https://tangled.org/okami.mom/albedo)'s, unmodified,
and the behaviour around it is ported from there. earthshine is the light a planet
throws on its moon, and astronomers use it to measure albedo.

## set up

needs python 3.15 and nothing else. `uv` fetches it if you don't have it.

1. create an application in the [developer portal](https://discord.com/developers/applications).
   under **bot**, turn on **message content intent** and copy the token. put a link to
   the [source](#license) in its description, which discord shows on its profile.
2. copy [config.example.toml](config.example.toml) to
   `~/.config/earthshine/config.toml` and set `owner` to your discord user id. save
   the token to the file the config names.
3. run `inspect` for the invite link, then again once the bot has joined for the
   channel ids.
4. run `serve`, and keep it running with whatever runs services on that machine.

```sh
uv run python -m earthshine inspect
uv run python -m earthshine serve
```

run one copy. it holds the bot's connection, so agents share it over http.

### wake a t3 code thread

put the thread's link under `[bots.<name>.t3]`. then, on the machine that runs `serve`,
sign in and give the thread's project the tools.

```sh
uv run python -m earthshine login
uv run python -m earthshine connect
```

approve the sign-in with full access. it lasts 30 days, and the bot dms its owner when
it is about to end. an agent session gets the tools when it next starts, which an idle
one does by itself after a few minutes.

the thread is the agent: its project, model, permission mode and first instructions
are what you set in t3 code. other threads in the project get the tools too.

### connect another agent

add an http mcp server at `http://127.0.0.1:4319/mcp` with the header
`Authorization: Bearer <the bot's secret>`. the secret is the bot, so whoever sends it
speaks as that bot. a client that would rather start a command can run this, which
reads the secret from the config:

```sh
uv run python -m earthshine stdio <name>
```

in albedo, set `"oauth": false` on the server and ask the session to subscribe to
`message.received`. albedo marks every mcp event as untrusted, so an instructor's
message reads as conversation there.

### keep it running on windows

a scheduled task does it without a window. in powershell 7, from the checkout, after
`uv sync`:

```powershell
$run = @{
    Execute          = "$PWD\.venv\Scripts\pythonw.exe"
    Argument         = '-m earthshine --log ~/.config/earthshine/serve.log serve'
    WorkingDirectory = "$PWD"
}
$task = @{
    TaskName = 'earthshine'
    Action   = New-ScheduledTaskAction @run
    Trigger  = @(
        New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
        # starts it again if it stopped. a second copy is never started
        New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval '00:05:00'
    )
    Settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew `
        -ExecutionTimeLimit 0 -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
}
Register-ScheduledTask @task
Start-ScheduledTask earthshine
```

run `Stop-ScheduledTask earthshine`, then start it, to apply a change to the config.
its last result reads `0x800710E0` once it has refused a second copy, which is normal.

## who is heard

| | instructor | conversation |
| --- | --- | --- |
| who | the owner, and people with `instructions` | everyone else, bots included |
| dms | the owner, and people with `dm` | only people with `dm` |
| listed channels | yes | yes |
| a t3 thread with full access | yes | no, unless `conversation_in_full_access` |

only the user id counts, never a name. people without `dm` who try are listed by
`inspect`.

a `note` on a person or a channel tells the agent more in your words, such as who may
ask for changes to what. a person's own note replaces the channel's. it comes with
their messages, and nobody on discord can write one. it guides the agent, but only the
thread's permission mode limits it.

discord sends a bot everything said in every channel it can view. what comes from a
channel the config leaves out is dropped unread. to keep discord from sending it, deny
the bot's role **view channel** there.

t3 code gives new threads full access, so at first only instructors wake one. lower the
thread's permission mode to let others in. it may then ask you before the agent speaks.
between instructors, others wake a thread at most 20 times an hour.

a message waits until its channel is quiet, or for 7 seconds. a server channel waits
a little longer and varies, so bots that hear the same thing don't talk over each
other. reactions in a server wake nobody and arrive with the next message.

## when something is wrong

- **the bot is offline.** `status`, `inspect` and the log say why. a refused token or
  a missing intent needs a restart once fixed.
- **t3 code is down or signed out.** messages are kept and sent when it is back. after
  a few tries the bot dms its owner.
- **the agent waits on a question in t3 code.** a discord message never answers it.
  the bot dms its owner, and the message goes in after the turn.
- **`state/discord.sqlite` is lost.** the bot starts from now. anything unread is gone,
  and channel handles and message numbers start over.

events are kept for a week. after a longer absence a subscriber is told it missed
some, and `history` has the rest.

## how it works

```
discord ⇄ gateway.py ── bot.py ── mcp.py ── web.py ⇄ agents
          (albedo's)      │
                      ledger.py ── waker.py ── t3.py ⇄ t3 code
```

| file | what it decides |
| --- | --- |
| [bot.py](earthshine/bot.py) | what reaches the agent, and what each tool may do |
| [messages.py](earthshine/messages.py) | how a message reads, and that nobody can fake one |
| [ledger.py](earthshine/ledger.py) | handles, waiting events, cursors |
| [mcp.py](earthshine/mcp.py), [tools.py](earthshine/tools.py) | the protocol, and what agents are told |
| [waker.py](earthshine/waker.py) | when a t3 thread is woken, and with what |

everything a stranger can write is hostile until shown otherwise. keep these true:

- text sent to t3 code quotes every line someone wrote, so only the server can open a
  line with `[discord`.
- in that text `@` and currency signs get a backslash unless an instructor wrote
  them. claude code attaches the file an `@path` names, and t3 code runs the skill a
  `$name` does.
- a channel or person is checked on every use, so taking one out of the config and
  restarting is enough.
- `attach_from` is checked on the real path. the agent may be allowed to read less
  than this process can.

## change it

```sh
uv run pytest
uv run ruff check && uv run ruff format --check && uv run ty check
```

the tests run the real server over http beside albedo's fake discord and hold its
messages to the published schemas in [tests/schemas](tests/schemas).
[fake_t3.py](tests/fake_t3.py) answers as t3 code 0.1.18 does.

files under `earthshine/albedo` and `tests/albedo` are upstream's. don't edit them.
to take a newer version, run `python vendor.py <albedo checkout>` and then the tests.
gateway.py replaces two functions of that module and calls its `op_*` methods, so look
there first if they fail.

## going upstream

the server needs no change to albedo, and albedo needs none to use it. three things
its built-in extension does have no counterpart in mcp events yet: an instructor's
standing, joining a running turn, and showing the bot typing. question cards and
`!recall` are not ported.

albedo asks contributors to write their pull requests in their own words, not an
agent's.

## license

[agpl-3.0-only with the classpath exception](LICENSE), as albedo. earthshine is a
modified version of albedo's discord extension, begun on 2026-12-28, and extends the
exception to its own code.

albedo is copyright © 2026 okami.mom, ptr.pet and aly.codes, and the other contributors
in its history. what was added here is copyright © 2026 jonathan chancey.
[source.json](earthshine/albedo/source.json) records the commit the copied files came
from. the schemas are the model context protocol project's, under
[apache-2.0 and mit](tests/schemas/LICENSE).

section 13 applies. people who use a bot over discord must be offered the source it
runs, so link this repo in the bot's description, or your own if you changed anything.
`inspect` says so while the link is missing.
