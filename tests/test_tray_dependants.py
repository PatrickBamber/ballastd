"""The tray names dependants before a stop or eviction, and a broken redraw stops nothing."""

from __future__ import annotations

import logging

import pytest

from ballastd.tray.app import TrayApp
from ballastd.tray.view import Evict, Stop, build_menu, confirmation
from tests.test_tray import (
    FakeDesktop,
    FakeSession,
    actions,
    finish,
    healthy,
    last_actions,
    status,
    texts,
    workload,
)


@pytest.mark.parametrize("kind", [Stop, Evict])
@pytest.mark.parametrize("users", [[], ["w-2"], ["w-2", "w-3"]])
def test_the_confirmation_names_the_dependants(
    kind: type[Stop] | type[Evict], users: list[str]
) -> None:
    menu = build_menu(healthy(status(workloads=[workload(dependants=users)])), dashboard=None)
    action = next(a for a in actions(menu) if isinstance(a, kind))
    text = confirmation(action).text
    if users:
        assert text.endswith(f" Still in use by: {', '.join(users)}.")
    else:
        assert "in use" not in text


def test_a_pinned_workload_warns_about_both() -> None:
    text = confirmation(Evict("w-1", "agent", pinned=True, dependants=("w-2",))).text
    assert "never to be evicted automatically" in text
    assert "Still in use by: w-2." in text


@pytest.mark.parametrize(
    "action",
    [Evict("w-1", "agent"), Stop("w-1", "lease-w-1", "agent")],
    ids=["evict", "stop"],
)
def test_the_action_runs_although_working_cannot_be_drawn(
    action: Stop | Evict, caplog: pytest.LogCaptureFixture
) -> None:
    desktop, session = FakeDesktop(), FakeSession()
    tray = TrayApp(desktop, lambda: session)
    tray.refresh()
    desktop.failures = 1
    with caplog.at_level(logging.WARNING):
        desktop.click(action)
        finish()
    assert desktop.failures == 0
    assert session.performed == [action]
    assert desktop.notices == ["done"]
    assert "cannot update the tray: RuntimeError" in caplog.text
    assert "cannot draw this" not in caplog.text
    assert "Working\u2026" not in texts(desktop.shown[-1])
    assert "done" in texts(desktop.shown[-1])


def test_a_desktop_that_stays_broken_still_runs_and_reports_the_action() -> None:
    desktop, session = FakeDesktop(), FakeSession()
    tray = TrayApp(desktop, lambda: session)
    tray.refresh()
    desktop.failures = 100
    desktop.click(Evict("w-1", "agent"))
    finish()
    assert session.performed == [Evict("w-1", "agent")]
    assert desktop.notices == ["done"]
    desktop.failures = 0
    tray.refresh()
    desktop.click(Evict("w-1", "agent"))
    finish()
    assert len(session.performed) == 2
    assert Evict("w-1", "agent") in last_actions(desktop)
