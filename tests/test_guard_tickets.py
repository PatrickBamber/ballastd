"""Places for guarded launches: their queue and their budget."""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from ballastd.guard.model import HostReading, Level
from ballastd.guard.settings import GuardSettings
from ballastd.guard.tickets import TicketBook, Verdict
from ballastd.guard.wire import TicketRequest

SETTINGS = GuardSettings()
GIB = 2**30
S = 1_000_000_000


def ask(
    book: TicketBook,
    who: str,
    at_s: float = 1,
    *,
    config: GuardSettings = SETTINGS,
    level: Level | None = Level.NORMAL,
    available: int = 40 * GIB,
    owed: int = 0,
    **fields: object,
) -> Verdict:
    return book.request(
        TicketRequest.model_validate({"waiter": who * 16, **fields}),
        now_ns=int(at_s * S),
        settings=config,
        level=level,
        reading=HostReading(at_ns=0, total=64 * GIB, available=available),
        owed=owed,
    )


def test_first_come_first_served_and_a_silent_waiter_loses_its_place() -> None:
    book = TicketBook()
    config = GuardSettings(max_guarded=1)
    first = ask(book, "a", config=config)
    assert first.answer.admitted
    assert ask(book, "b", config=config).answer.position == 1
    assert ask(book, "c", config=config).answer.position == 2
    assert first.ticket is not None
    book.end(first.ticket.ticket_id)
    assert not ask(book, "c", 2, config=config).answer.admitted
    assert ask(book, "d", 2, config=config, waiting=False).answer.admitted is False
    assert ask(book, "b", 3, config=config).answer.admitted
    assert book.waiting == 1
    assert ask(book, "e", 20, config=config).answer.position == 1


def test_a_repeated_question_gets_the_same_ticket() -> None:
    book = TicketBook()
    first = ask(book, "a")
    assert first.answer.ticket is not None
    assert ask(book, "a", 2).answer.ticket == first.answer.ticket.model_copy(update={"age_s": 1.0})
    assert len(book.tickets) == 1


def test_workers_and_memory() -> None:
    book = TicketBook()
    got = ask(book, "a", workers=32).answer.ticket
    assert got is not None
    assert got.workers == 4
    assert got.memory_bytes == 4 * SETTINGS.worker_bytes
    low = ask(TicketBook(), "a", workers=4, available=int(0.15 * 64 * GIB) + GIB // 2 + 1)
    assert low.answer.ticket is not None
    assert low.answer.ticket.workers == 2
    tight = ask(TicketBook(), "a", available=10 * GIB, owed=GIB)
    assert not tight.answer.admitted


def test_never_fits_is_refused_without_a_place() -> None:
    book = TicketBook()
    answer = ask(book, "a", memory_bytes=40 * GIB).answer
    assert not answer.admitted
    assert answer.position is None
    assert "together" in str(answer.reason)
    assert book.waiting == 0


def test_unknown_pressure_runs_one_at_a_time_and_off_admits_all() -> None:
    book = TicketBook()
    assert ask(book, "a", level=None).answer.admitted
    assert not ask(book, "b", level=None).answer.admitted
    off = GuardSettings(admission=False, max_workers=2)
    got = ask(book, "c", config=off, level=Level.CRITICAL, workers=9).answer.ticket
    assert got is not None
    assert got.workers == 2


def test_a_ticket_ends_when_not_renewed() -> None:
    book = TicketBook()
    ask(book, "a")
    assert book.expire(20 * S, SETTINGS) == ()
    assert len(book.expire(40 * S, SETTINGS)) == 1


@settings(max_examples=60, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.sampled_from("abcdef"),
            st.integers(min_value=1, max_value=12),
            st.one_of(st.none(), st.integers(min_value=GIB, max_value=20 * GIB)),
        ),
        max_size=30,
    )
)
def test_budgets_are_never_exceeded(asked: list[tuple[str, int, int | None]]) -> None:
    config = GuardSettings(max_guarded=4, memory_budget_percent=40.0, worker_bytes=GIB)
    book = TicketBook()
    for index, (who, workers, memory) in enumerate(asked):
        ask(book, who, 1 + index / 10, config=config, workers=workers, memory_bytes=memory)
        held = book.tickets.values()
        assert len(held) <= config.max_guarded
        assert sum(each.workers or 0 for each in held) <= config.max_workers_total
        assert sum(each.memory_bytes for each in held) <= int(64 * GIB * 0.4)
