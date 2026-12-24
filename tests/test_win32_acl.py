"""Token files on Windows: who may open them, judged from the text form of the access list."""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ballastd import hostos, win32_acl
from ballastd.envfile import EnvFileError, read_env_file
from ballastd.win32 import Win32Error
from ballastd.win32_acl import FileAccess, problem
from tests import windows_fakes

ME = "S-1-5-21-1111111111-2222222222-3333333333-1001"
OTHER = "S-1-5-21-1111111111-2222222222-3333333333-1002"
PRIVATE = f"O:{ME}D:PAI(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;{ME})"
SECRET = "synthetic-token-0123456789"  # noqa: S105


@pytest.mark.parametrize(
    "sddl",
    [
        PRIVATE,
        f"O:BAD:(A;ID;FA;;;SY)(A;ID;FA;;;{ME})",
        f"O:{ME}D:P(A;;0x1200a9;;;{ME})",
        f"O:{ME}D:P(D;;FA;;;WD)(A;;FA;;;{ME})",
        f"O:{ME}D:P(A;;FR;;;OW)",
    ],
)
def test_files_only_this_user_can_open_are_private(sddl: str) -> None:
    assert problem(sddl, ME) is None


@pytest.mark.parametrize(
    ("sddl", "reason"),
    [
        (f"O:{OTHER}D:P(A;;FA;;;{ME})", "owned by"),
        (f"O:{ME}D:P(A;;FA;;;{ME})(A;;FR;;;WD)", "accessible to WD"),
        (f"O:{ME}D:P(A;;FA;;;{ME})(A;ID;0x1200a9;;;BU)", "accessible to BU"),
        (f"O:{ME}D:P(A;;FA;;;{OTHER})", "accessible to"),
        (f"O:{ME}D:P(XA;;FR;;;WD;(Member_of {{BA}}))", "no access list"),
        (f"O:{ME}D:P(OA;;FR;;;{ME})", "cannot judge"),
        (f"O:{ME}D:P(A;;FR;guid;;{ME})", "cannot judge"),
        (f"O:{ME}D:NO_ACCESS_CONTROL", "no access list"),
        (f"O:{ME}D:P", "no access list"),
        (f"O:{ME}", "no access list"),
        (f"D:P(A;;FA;;;{ME})", "no access list"),
        (f"{PRIVATE}trailing", "no access list"),
        (f"{PRIVATE}\n", "no access list"),
        ("", "no access list"),
    ],
)
def test_everything_else_is_refused(sddl: str, reason: str) -> None:
    found = problem(sddl, ME)
    assert found is not None
    assert reason in found


def test_the_built_in_administrator_is_known_by_its_abbreviation() -> None:
    sddl = "O:LAD:P(A;;FA;;;SY)(A;;FA;;;LA)"
    assert problem(sddl, "S-1-5-21-1111111111-2222222222-3333333333-500") is None
    assert problem(sddl, ME) is not None


class FakeWindows:
    """Stands in for ``kernel32`` and ``advapi32``; counts what is not freed again."""

    def __init__(self, sddl: str = PRIVATE, code: int = 0) -> None:
        self.texts = {name: ctypes.create_unicode_buffer(name) for name in (ME, sddl)}
        self.sddl = sddl
        self.code = code
        self.held = 0

        def local_free(_pointer: Any) -> None:
            self.held -= 1

        def token(_token: Any, _kind: int, buffer: Any, _size: int, needed: Any) -> int:
            needed._obj.value = 44
            if buffer is None:
                return 0
            buffer[0] = 0x5150
            return 1

        def give(name: str, target: Any) -> int:
            self.held += 1
            target._obj.value = ctypes.addressof(self.texts[name])
            return 1

        def security(*arguments: Any) -> int:
            assert arguments[0] in (7, "links")
            assert arguments[1:3] == (1, 5)
            if not self.code:
                self.held += 1
                arguments[-1]._obj.value = 0x1234
            return self.code

        self.LocalFree = local_free
        self.GetTokenInformation = token
        self.ConvertSidToStringSidW = lambda _sid, text: give(ME, text)
        self.GetSecurityInfo = security
        self.GetNamedSecurityInfoW = security
        self.ConvertSecurityDescriptorToStringSecurityDescriptorW = lambda _d, _r, _i, text, _n: (
            give(self.sddl, text)
        )


def test_asks_windows_and_frees_what_it_was_given() -> None:
    windows = FakeWindows()
    access = FileAccess(load=lambda _name: windows, error=lambda: 5)
    assert access.user() == ME
    assert access.sddl(7) == PRIVATE
    assert access.sddl("links") == PRIVATE
    assert access.problem(7) is None
    assert windows.held == 0


def test_a_refused_question_is_an_error() -> None:
    windows = FakeWindows(code=5)
    with pytest.raises(Win32Error):
        FileAccess(load=lambda _name: windows).problem(7)
    assert windows.held == 0


def test_the_handle_of_the_open_file_is_judged(monkeypatch: pytest.MonkeyPatch) -> None:
    windows = FakeWindows(f"O:{ME}D:P(A;;FA;;;WD)")
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(get_osfhandle={3: 7}.__getitem__))
    monkeypatch.setattr(win32_acl, "FileAccess", lambda: FileAccess(load=lambda _name: windows))
    assert hostos.windows_access_problem(3, "a test") == "is accessible to WD"
    assert hostos.windows_access_problem(Path("links"), "a test") == "is accessible to WD"


@pytest.mark.parametrize("console", [True, False])
def test_nul_is_not_a_keyboard_on_windows(monkeypatch: pytest.MonkeyPatch, console: bool) -> None:
    def console_mode(handle: Any, _mode: Any) -> int:
        assert handle.value == 7
        return int(console)

    kernel32 = SimpleNamespace(GetConsoleMode=console_mode)
    monkeypatch.setattr(ctypes, "WinDLL", lambda _name: kernel32, raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True, fileno=lambda: 3))
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(get_osfhandle={3: 7}.__getitem__))
    assert hostos.at_keyboard() is console


@pytest.fixture
def token_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "ballastd.env"
    path.write_text(f"BALLASTD_READ_TOKEN={SECRET}\n")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "msvcrt", windows_fakes.FakeMsvcrt())
    return path


def answer(monkeypatch: pytest.MonkeyPatch, found: str | None) -> None:
    monkeypatch.setattr(hostos, "windows_access_problem", lambda _fd, _feature: found)


def test_a_private_token_file_is_read(token_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    answer(monkeypatch, None)
    assert read_env_file(token_file, {"BALLASTD_READ_TOKEN"}) == {"BALLASTD_READ_TOKEN": SECRET}


def test_a_token_file_others_can_open_is_refused(
    token_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer(monkeypatch, "is accessible to WD")
    with pytest.raises(EnvFileError, match="accessible to WD") as caught:
        read_env_file(token_file, {"BALLASTD_READ_TOKEN"})
    assert SECRET not in str(caught.value)


def test_unknown_access_rights_are_refused(
    token_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_fd: int, _feature: str) -> str | None:
        raise Win32Error("GetSecurityInfo", 5)

    monkeypatch.setattr(hostos, "windows_access_problem", fail)
    with pytest.raises(EnvFileError, match="access rights cannot be read"):
        read_env_file(token_file, {"BALLASTD_READ_TOKEN"})


def test_a_link_to_a_token_file_is_refused(
    token_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer(monkeypatch, None)
    link = token_file.with_name("link.env")
    try:
        link.symlink_to(token_file)
    except OSError:
        pytest.skip("this user may not make symbolic links")
    with pytest.raises(EnvFileError, match="symbolic link"):
        read_env_file(link, {"BALLASTD_READ_TOKEN"})
