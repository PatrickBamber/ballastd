"""Programs by name: what is added up, what is left out, what a name may say."""

from __future__ import annotations

import subprocess
import sys
from typing import Any

import pytest

from ballastd.errors import ProbeError
from ballastd.probes import ProgramList, ProgramProbe, safe_name
from ballastd.probes.programs import REDACTED, parse_programs
from tests.fake_mac import FakeMac, done

PRIVATE = ("jdoe", "Janes-MacBook", "Janes-MacBook.local")


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("T3 Code (Nightly) Helper (Renderer)", "T3 Code (Nightly) Helper (Renderer)"),
        ("/Applications/T3 Code (Nightly).app/Contents/MacOS/T3 Code", "T3 Code"),
        ("/opt/homebrew/opt/python@3.12/bin/python3.12", "python3.12"),
        ("llama-server", "llama-server"),
        ("com.apple.Virtualization.VirtualMachine", "com.apple.Virtualization.VirtualMachine"),
        ("chrome_crashpad_handler", "chrome_crashpad_handler"),
        ("C:\\Tools\\worker.exe", "worker.exe"),
        ("-zsh", "zsh"),
        ("nginx: worker process", "nginx"),
        ("/srv/Jane: Work/tool", "tool"),
        ("Caf\u00e9", "Caf\u00e9"),
        ("sshd: jdoe@ttys000", "sshd"),
        ("bad\x1b\nname", "badname"),
        ("x" * 60, "x" * 48),
    ],
)
def test_readable_names(text: str, shown: str) -> None:
    assert safe_name(text, PRIVATE) == shown


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "/",
        "/srv/jdoe/",
        "someone@example.org",
        "jdoe",
        "agent of JDoe",
        "Janes-MacBook",
        "proxy 192.0.2.7",
        "peer 2001:db8::1",
        "::1",
        "0123456789abcdef0123456789abcdef",
        "01234567-89ab-cdef-0123-456789abcdef",
        "dGhpcyBpcyBhIHNlY3JldCB0b2tlbjE",
        "sk-proj-abcdefgh1234",
        "API_KEY=hunter2",
        "server --token hunter2",
        "x" * 50 + " 192.0.2.7",
    ],
)
def test_personal_or_secret_names_are_redacted(text: str) -> None:
    assert safe_name(text, PRIVATE) == REDACTED


def test_the_names_of_this_machine_are_private_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("ballastd.probes.programs._own_names", lambda: frozenset({"jdoe"}))
    assert safe_name("jdoe helper") == REDACTED


def listing(*rows: tuple[int, int, int, int, str]) -> str:
    return "".join(f"{p:>5} {pp:>5} {g:>5} {kib:>8} {name}\n" for p, pp, g, kib, name in rows)


ROWS = listing(
    (0, 0, 0, 10, "kernel_task"),
    (1, 0, 1, 10, "/sbin/launchd"),
    (50, 1, 50, 100, "/bin/zsh"),
    (60, 50, 50, 500, "/usr/local/bin/ballast"),
    (61, 60, 61, 900, "/bin/ps"),
    (70, 1, 70, 200, "/usr/bin/model"),
    (71, 70, 71, 300, "/usr/bin/model worker"),
    (80, 1, 70, 400, "grouped"),
    (90, 1, 90, 2000, "/Applications/My App.app/Contents/MacOS/My App"),
    (91, 90, 90, 3000, "/Applications/My App.app/Contents/MacOS/My App"),
    (95, 1, 95, 40, "held"),
    (96, 95, 96, 40, "held child"),
    (97, 98, 97, 1, "looped"),
    (98, 97, 97, 1, "looped"),
)


def programs(text: str = ROWS, managed: tuple[int, ...] = ()) -> list[tuple[str, int, int]]:
    probe = ProgramList(FakeMac(ps=done(text)), own_pid=60)
    assert isinstance(probe, ProgramProbe)
    return [(p.name, p.rss_bytes // 1024, p.processes) for p in probe.read_programs(managed)]


def test_sums_by_name_and_leaves_out_what_is_counted_elsewhere() -> None:
    assert programs(managed=(70, 95)) == [
        ("My App", 5000, 2),
        ("zsh", 100, 1),
        ("kernel_task", 10, 1),
        ("launchd", 10, 1),
        ("looped", 2, 2),
    ]


def test_every_safe_name_is_accepted_as_a_program_name() -> None:
    text = listing(
        (10, 1, 10, 3, "/opt/T3 Code (Nightly) Helper (Renderer)"),
        (11, 1, 11, 2, "Caf\u00e9"),
        (12, 1, 12, 1, "someone@example.org"),
    )
    assert programs(text) == [
        ("T3 Code (Nightly) Helper (Renderer)", 3, 1),
        ("Caf\u00e9", 2, 1),
        (REDACTED, 1, 1),
    ]


def test_a_cycle_in_a_left_out_tree_ends() -> None:
    assert "looped" not in [name for name, _, _ in programs(managed=(97,))]


def test_nothing_left_is_not_an_error() -> None:
    assert programs(listing((60, 1, 60, 5, "ballast"))) == []


def test_only_the_command_name_is_asked_for() -> None:
    host = FakeMac(ps=done(ROWS))
    ProgramList(host, own_pid=60).read_programs()
    (argv,) = host.calls
    assert argv == [
        "/bin/ps",
        "-A",
        *("-o", "pid=", "-o", "ppid=", "-o", "pgid=", "-o", "rss=", "-o", "comm="),
    ]


@pytest.mark.parametrize(
    "text",
    ["", "\n", "1 0 1\n", "x 0 1 10 a\n", "1 0 1 -5 a\n", "1 0 1 1 a\n1 0 1 1 b\n"],
)
def test_malformed_or_empty_listing(text: str) -> None:
    with pytest.raises(ProbeError):
        parse_programs(text)


def test_a_failed_ps_is_an_error() -> None:
    with pytest.raises(ProbeError):
        ProgramList(FakeMac(ps=done(ROWS, rc=1))).read_programs()

    def broken(*_: Any, **__: Any) -> subprocess.CompletedProcess[str]:
        raise OSError("gone")

    with pytest.raises(ProbeError):
        ProgramList(broken).read_programs()


@pytest.mark.skipif(sys.platform != "darwin", reason="needs a real Mac")
def test_real_programs() -> None:
    found = ProgramList().read_programs()
    assert found
    assert all(p.processes > 0 and len(p.name) <= 48 for p in found)


def test_a_process_without_a_name_does_not_hide_the_others() -> None:
    assert programs("10 1 10 2048\n11 1 11 1024 node\n") == [
        (REDACTED, 2048, 1),
        ("node", 1024, 1),
    ]


def test_hidden_names_are_not_added_up_unless_the_command_is_the_same() -> None:
    text = "10 1 10 300 a@b\n11 1 11 200 c@d\n12 1 12 100 a@b\n"
    assert programs(text) == [(REDACTED, 400, 2), (REDACTED, 200, 1)]
