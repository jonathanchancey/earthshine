"""The commands, as someone at a terminal gets them."""

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from discord_fake_support import FakeDiscord
from support import (
    CONFIG,
    EVE,
    FRIEND,
    GENERAL,
    IGNORED,
    OWNER,
    QUIET,
    STRANGER,
    Server,
    eventually,
    free_port,
)

from earthshine import __main__ as cli
from earthshine.config import SOURCE

ROOT = Path(__file__).parents[1]


def command(monkeypatch: pytest.MonkeyPatch, *arguments: str) -> int:
    monkeypatch.setattr(sys, "argv", ["earthshine", *arguments])
    return cli.main()


def test_inspect_shows_what_the_config_needs(
    server: Server,
    fake: FakeDiscord,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    at = server.now()
    fake.post(fake.dm_channel(STRANGER), "let me in", EVE)
    fake.post(GENERAL, "marker")
    server.heard(at)
    path = str(server.folder / "config.toml")
    assert command(monkeypatch, "--config", path, "inspect") == 0
    shown = capsys.readouterr().out
    assert "  @ivy\n" in shown
    assert f"client_id={fake.application_id}&scope=bot&permissions=" in shown
    assert f"    {GENERAL}  #general  interrupt\n" in shown
    assert f"    {QUIET}  #workshop  after, mentions only\n" in shown
    assert f"    {IGNORED}  #elsewhere  ignored\n" in shown
    assert f"    {STRANGER}  @eve  1x, last " in shown
    assert "let me in" not in shown
    assert fake.token not in shown
    # The license asks for this, so it is asked for until it is there.
    offer = f"add {SOURCE} to the description"
    assert offer in shown
    monkeypatch.setattr(fake, "description", f"news. source: {SOURCE}")
    assert command(monkeypatch, "--config", path, "inspect") == 0
    assert offer not in capsys.readouterr().out


def test_a_mistake_is_one_line_and_a_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "config.toml"
    assert command(monkeypatch, "--config", str(path), "serve") == 1
    assert capsys.readouterr().err == f"earthshine: there is no config at {path}\n"


def test_a_service_without_a_terminal_has_a_log(tmp_path: Path) -> None:
    log = tmp_path / "logs" / "serve.log"
    options = ["--config", str(tmp_path / "none.toml"), "--log", str(log)]
    # As pythonw starts it: there is no stdout or stderr at all.
    quiet = "import sys; sys.stdout = sys.stderr = None; import runpy; "
    quiet += f"sys.argv = ['', *{options!r}, 'serve']; "
    quiet += "runpy.run_module('earthshine', run_name='__main__')"
    done = subprocess.run([sys.executable, "-c", quiet], cwd=ROOT, check=False)
    assert done.returncode == 1
    assert "there is no config at" in log.read_text("utf-8")


@pytest.mark.skipif(os.name != "posix", reason="windows has no SIGTERM to send")
def test_serve_is_one_process_that_stops_when_told(
    tmp_path: Path, fake: FakeDiscord
) -> None:
    port = free_port()
    (tmp_path / "token").write_text(fake.token)
    text = CONFIG.format(
        port=port, api=fake.api_url, owner=OWNER, friend=FRIEND, general=GENERAL,
        quiet=QUIET, debounce=0, bot="", rest="",
    )  # fmt: skip
    (tmp_path / "config.toml").write_text(text)
    serve = [sys.executable, "-m", "earthshine", "--config", "config.toml", "serve"]
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    # A shell starts a background job deaf to interrupts, and it must still stop.
    ignoring = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        first = subprocess.Popen(serve, cwd=tmp_path, env=env, stderr=subprocess.PIPE)
    finally:
        signal.signal(signal.SIGINT, ignoring)
    try:
        eventually(lambda: fake.identifies, "bot online")
        second = subprocess.run(
            serve,
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert second.returncode == 1
        assert "address already in use" in second.stderr.lower()
        assert len(fake.identifies) == 1
    finally:
        first.send_signal(signal.SIGTERM)
    _, said = first.communicate(timeout=20)
    assert first.returncode == 0, said
    assert b"Traceback" not in said
    # Nothing that opens a door is ever logged.
    secret = (tmp_path / "secret").read_bytes().strip()
    assert secret not in said
    assert json.dumps(fake.token).encode() not in said
