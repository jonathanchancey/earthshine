"""The config is strict: what it does not understand, it refuses."""

import os
import re
import stat
from pathlib import Path

import pytest
from support import FRIEND, OWNER, STRANGER

from earthshine.config import Config, ConfigError, load

BOT = f"""
[bots.ivy]
token = {{ env = "IVY_TOKEN" }}
secret = {{ file = "ivy.secret" }}
owner = "{OWNER}"
"""


@pytest.fixture(autouse=True)
def token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IVY_TOKEN", "a.b.c")


def loaded(folder: Path, text: str) -> Config:
    path = folder / "config.toml"
    path.write_text(text)
    return load(path)


def test_a_small_config_gets_safe_defaults(tmp_path: Path) -> None:
    config = loaded(tmp_path, BOT)
    bot = config.bots["ivy"]
    assert (config.host, config.port) == ("127.0.0.1", 4319)
    assert config.state == tmp_path.resolve() / "state"
    assert not bot.channels
    assert not bot.attach_from
    assert bot.wake is None


def test_a_missing_secret_is_made_for_this_user_alone(tmp_path: Path) -> None:
    secret = loaded(tmp_path, BOT).bots["ivy"].secret
    path = tmp_path / "ivy.secret"
    assert len(secret) >= 32
    assert loaded(tmp_path, BOT).bots["ivy"].secret == secret
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_note_is_one_line(tmp_path: Path) -> None:
    text = '"""\n  helps with\n\n  the parser """'
    config = f'{BOT}\n[bots.ivy.people]\n"{FRIEND}" = {{ note = {text} }}'
    config += f'\n[bots.ivy.channels]\n"{STRANGER}" = {{ note = " " }}'
    bot = loaded(tmp_path, config).bots["ivy"]
    assert bot.people[FRIEND].note == "helps with the parser"
    assert bot.channels[STRANGER].note is None


def test_standing_follows_the_id(tmp_path: Path) -> None:
    people = f'[bots.ivy.people]\n"{FRIEND}" = {{ dm = false, instructions = true }}'
    bot = loaded(tmp_path, f"{BOT}\n{people}").bots["ivy"]
    assert (bot.instructs(OWNER), bot.may_dm(OWNER)) == (True, True)
    assert (bot.instructs(FRIEND), bot.may_dm(FRIEND)) == (True, False)
    assert (bot.instructs(STRANGER), bot.may_dm(STRANGER)) == (False, False)


@pytest.mark.parametrize(
    ("text", "complaint"),
    [
        ("", "configures no bots"),
        (BOT.replace('{ env = "IVY_TOKEN" }', '"a.b.c"'), "keep the value out"),
        (BOT.replace("IVY_TOKEN", "NOT_SET"), r"\$NOT_SET is missing or empty"),
        (BOT.replace(OWNER, "kim"), "discord user id"),
        (f"{BOT}\nownr = 1", "bots.ivy has an unknown key: ownr"),
        (f"{BOT}\ndebounce_ms = 9000", "0 to 7000"),
        (
            f'{BOT}\n[bots.ivy.channels]\ngeneral = {{ deliver = "after" }}',
            "not a disc",
        ),
        (
            f'{BOT}\n[bots.ivy.channels]\n"{OWNER}" = {{ deliver = "now" }}',
            "deliver is",
        ),
        (
            f'{BOT}\n[bots.ivy.people]\n"{FRIEND}" = {{ dms = true }}',
            "unknown key: dms",
        ),
        (f"{BOT}\n[bots.ivy.t3]\nthread = 4", "thread must be a str"),
        (f"[server]\nport = true\n{BOT}", "port must be a int"),
        (f"{BOT}\n{BOT.replace('ivy]', 'sedge]')}", "two bots share one token"),
        ("[bots", "config.toml"),
    ],
)
def test_a_mistake_is_named(tmp_path: Path, text: str, complaint: str) -> None:
    with pytest.raises(ConfigError, match=complaint):
        loaded(tmp_path, text)


@pytest.mark.parametrize(
    "written",
    [
        "mcp:1234",
        "https://app.t3.codes/threads/an-environment/mcp%3A1234",
        "t3-thread://v2/an-environment/mcp:1234/",
    ],
)
def test_a_thread_is_named_by_link_or_id(tmp_path: Path, written: str) -> None:
    text = f'{BOT}\n[bots.ivy.t3]\nthread = "{written}"'
    wake = loaded(tmp_path, text).bots["ivy"].wake
    assert wake is not None
    assert wake.thread == "mcp:1234"


def test_the_example_is_a_config(tmp_path: Path) -> None:
    (tmp_path / "ivy.token").write_text("a.b.c")
    example = (Path(__file__).parents[1] / "config.example.toml").read_text("utf-8")
    assert loaded(tmp_path, example).bots["ivy"].wake is None
    # The part about T3 Code is there to be switched on.
    example = re.sub(r"^# (?=\[bots.ivy.t3\]|thread|conv)", "", example, flags=re.M)
    bot = loaded(tmp_path, example).bots["ivy"]
    people = list(bot.people.values())
    assert [person.instructions for person in people] == [False, True, False]
    assert [bool(person.note) for person in people] == [False, False, True]
    assert [rule.deliver for rule in bot.channels.values()] == ["interrupt", "after"]
    assert bot.wake is not None
    assert (bot.wake.thread, bot.wake.conversation_wakes_per_hour) == ("thread", 20)


def test_a_short_secret_is_refused(tmp_path: Path) -> None:
    (tmp_path / "ivy.secret").write_text("hunter2")
    with pytest.raises(ConfigError, match="at least 32"):
        loaded(tmp_path, BOT)
