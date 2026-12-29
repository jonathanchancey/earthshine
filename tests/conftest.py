from collections.abc import Iterator
from pathlib import Path

import pytest
from discord_fake_support import FakeDiscord
from support import Server, fake_discord


@pytest.fixture
def fake() -> Iterator[FakeDiscord]:
    with fake_discord() as discord:
        yield discord


@pytest.fixture
def server(tmp_path: Path, fake: FakeDiscord) -> Iterator[Server]:
    running = Server(tmp_path, fake)
    yield running
    running.stop()
