"""Names, waiting and replay, without Discord."""

from collections.abc import Callable
from pathlib import Path

import pytest

from earthshine import ledger as module
from earthshine.ledger import Ledger

GENERAL, OTHER = "3" * 18, "4" * 18
START = 1_800_000_000_000


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[int], None]:
    now = [START]
    monkeypatch.setattr(module, "now_ms", lambda: now[0])

    def advance(by_ms: int) -> None:
        now[0] += by_ms

    return advance


@pytest.fixture
def ledger(tmp_path: Path) -> Ledger:
    return Ledger(tmp_path / "x.sqlite")


def hold(ledger: Ledger, id: str, channel: str = GENERAL, delay: int = 1500) -> bool:
    now = module.now_ms()
    data = {"id": id}
    return ledger.hold("ivy", id, "m", channel, data, sent=now, delay_ms=delay)


def released(ledger: Ledger) -> list[str]:
    before = ledger.head()
    ledger.release("ivy")
    return [event.event_id for event in ledger.after("ivy", before, 100)]


def test_names_are_short_and_stay_put(ledger: Ledger) -> None:
    first = ledger.channel("ivy", GENERAL, name="general", server="Workshop")
    second = ledger.channel("ivy", OTHER, name="general", server="Elsewhere")
    assert (first.handle, second.handle) == ("c1", "c2")
    assert ledger.channel("sedge", OTHER).handle == "c1"
    assert ledger.channel("ivy", GENERAL).name == "general"

    def found(written: str) -> list[str]:
        return [channel.handle for channel in ledger.find_channels("ivy", written)]

    assert found("c1") == found("C1") == found(GENERAL) == ["c1"]
    assert found("general") == found("#General") == ["c1", "c2"]
    assert found("workshop/#general") == ["c1"]
    assert found("nowhere") == found("c9") == found("") == []


def test_a_number_is_never_reused(ledger: Ledger) -> None:
    one = ledger.message("ivy", GENERAL, "11", author="kim", excerpt="hi")
    ledger.forget_text("ivy", GENERAL, "11")
    assert ledger.message("ivy", GENERAL, "12").number == one.number + 1
    again = ledger.message("ivy", GENERAL, "11", excerpt="hi")
    assert (again.number, again.deleted, again.excerpt) == (one.number, True, None)


def test_a_burst_waits_for_quiet_and_arrives_in_order(
    ledger: Ledger, clock: Callable[[int], None]
) -> None:
    hold(ledger, "a")
    clock(1000)
    hold(ledger, "b")
    clock(1000)
    assert released(ledger) == []
    clock(500)
    assert released(ledger) == ["a", "b"]
    assert not hold(ledger, "a")


def test_a_long_conversation_cannot_hold_forever(
    ledger: Ledger, clock: Callable[[int], None]
) -> None:
    for n in range(7):
        hold(ledger, str(n))
        clock(1000)
    assert released(ledger) == [str(n) for n in range(7)]


def test_typing_extends_a_wait_but_never_reopens_one(
    ledger: Ledger, clock: Callable[[int], None]
) -> None:
    hold(ledger, "a")
    hold(ledger, "b", OTHER)
    clock(1400)
    ledger.someone_typing("ivy", GENERAL)
    clock(200)
    ledger.someone_typing("ivy", OTHER)
    assert released(ledger) == ["b"]
    clock(5400)
    assert released(ledger) == ["a"]


def test_a_position_only_moves_forward(ledger: Ledger) -> None:
    ledger.channel("ivy", GENERAL)
    ledger.seen("ivy", GENERAL, "1000")
    ledger.seen("ivy", GENERAL, "999")
    assert [seen for _, seen in ledger.positions("ivy")] == ["1000"]


def test_a_cursor_replays_what_came_after(ledger: Ledger) -> None:
    start = ledger.page("ivy", "m", None, limit=2)
    assert not start.events
    for n in range(5):
        hold(ledger, str(n), delay=0)
    released(ledger)
    first = ledger.page("ivy", "m", start.cursor, limit=2)
    assert [event.event_id for event in first.events] == ["0", "1"]
    assert (first.start, first.more, first.truncated) == (start.cursor, True, False)
    second = ledger.page("ivy", "m", first.cursor, limit=9)
    assert [event.event_id for event in second.events] == ["2", "3", "4"]
    assert not second.more
    assert not ledger.page("ivy", "m", second.cursor, limit=9).events
    # Another bot and another type see nothing, and move on all the same.
    for bot, name in (("sedge", "m"), ("ivy", "r")):
        page = ledger.page(bot, name, start.cursor, limit=9)
        assert (page.events, page.cursor) == ([], second.cursor)


def test_a_cursor_it_cannot_serve_is_a_gap(
    ledger: Ledger, clock: Callable[[int], None], tmp_path: Path
) -> None:
    hold(ledger, "old", delay=0)
    released(ledger)
    beginning = ledger.cursor(0)
    clock(module.KEEP_EVENTS_MS + 1)
    hold(ledger, "new", delay=0)
    released(ledger)
    page = ledger.page("ivy", "m", beginning, limit=9)
    assert ([e.event_id for e in page.events], page.truncated) == (["new"], True)
    another = Ledger(tmp_path / "another.sqlite")
    for cursor in (page.cursor, "", "x", f"{another.epoch}.99", f"{another.epoch}.-1"):
        reset = another.page("ivy", "m", cursor, limit=9)
        assert (reset.truncated, reset.cursor) == (True, another.cursor(0))


def test_an_age_limit_skips_old_events_and_says_so(
    ledger: Ledger, clock: Callable[[int], None]
) -> None:
    beginning = ledger.cursor(0)
    hold(ledger, "old", delay=0)
    clock(10_000)
    hold(ledger, "new", delay=0)
    released(ledger)
    page = ledger.page("ivy", "m", beginning, limit=9, max_age_ms=5000)
    assert ([e.event_id for e in page.events], page.truncated) == (["new"], True)
    page = ledger.page("ivy", "m", beginning, limit=9, max_age_ms=60_000)
    assert ([e.event_id for e in page.events], page.truncated) == (
        ["old", "new"],
        False,
    )


def test_a_failed_write_leaves_nothing_behind(ledger: Ledger) -> None:
    with pytest.raises(RuntimeError), ledger.writing():
        ledger.channel("ivy", GENERAL)
        raise RuntimeError
    assert ledger.find_channels("ivy", GENERAL) == []
    assert ledger.channel("ivy", OTHER).handle == "c1"


def test_everything_survives_a_restart(ledger: Ledger, tmp_path: Path) -> None:
    hold(ledger, "waiting", delay=0)
    ledger.channel("ivy", GENERAL, name="general")
    cursor = ledger.cursor(ledger.head())
    ledger.close()
    again = Ledger(tmp_path / "x.sqlite")
    assert again.find_channels("ivy", "general")
    again.release("ivy")
    page = again.page("ivy", "m", cursor, limit=9)
    assert [event.event_id for event in page.events] == ["waiting"]
