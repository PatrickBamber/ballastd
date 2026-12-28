"""Pairing a phone from the dashboard, and the page that the phone then opens."""

from __future__ import annotations

import json
import re
import subprocess
from hashlib import sha256
from ipaddress import IPv4Address
from pathlib import Path
from typing import Any

import pytest

from tests.test_webui import NODE, web_text
from tests.test_webui_dashboard import elements, show, text
from tests.test_webui_environments import MAC, machines

pytestmark = pytest.mark.skipif(NODE is None, reason="needs Node.js")

CODE = "Q" * 24
SECRET = "page-secret-" + "s" * 30
SESSION = "session-token-" + "t" * 30
BEARER = "typed-token-" + "a" * 20
TAILNET = f"http://{IPv4Address(0x64656667)}:7433/ui#pair={CODE}"
LOCAL = f"http://192.0.2.5:7433/ui#pair={CODE}"
OTHER = f"http://192.0.2.6:7433/ui#pair={CODE}"
PAIR_AGAIN = "On your computer, open Settings and choose Pair phone for a new code."

OPEN = [["click", "about-open"], ["click", "phone-open"]]
CLOSE = ["click", "phone-close"]
TICK = ["elapse", 2]

CLAIMED = [200, {"number": "123456", "secret": SECRET}]
WAITING = [202, {"state": "waiting"}]
APPROVED = [200, {"state": "approved", "token": SESSION}]

PICTURES = {
    "hello world": "851bd1031e2539fc5e015f26d9096341dd6514602a440a5806dd968b7c1c2355",
    "h\u00e9llo \u2713 \u00fcnicode \u65e5\u672c": (
        "bdfcea71d40bb197b3f431b9bb523372880be6f5e509cf9d98a8c4d09bf457fe"
    ),
    "x": "1968f60e7135599755aeeb18939e54436e46a69149498f605bb1e4851f6b9fd0",
    "x" * 152: "05776ce767bdb1a4a404252de39d3032d7d7ce80b71848a6277de518cd31cff3",
    "x" * 213: "f8a692e420006d88c10e55f6fb2f048c68ad07db0d7c3f134adf4ff3fc04aae2",
}
CAPACITY = (14, 26, 42, 62, 84, 106, 122, 152, 180, 213)

QR_SCRIPT = """
class Node {
  constructor(tag) { this.tag = tag; this.attrs = {}; this.children = []; }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  append(...nodes) { this.children.push(...nodes); }
}
globalThis.document = { createElementNS: (_, tag) => new Node(tag) };
const { readFileSync } = await import("node:fs");
const { qrMatrix, qrPicture } = await import(process.argv[1]);
const made = JSON.parse(readFileSync(0, "utf-8")).map((value) => {
  try {
    const rows = qrMatrix(value).map((row) => row.map(Number).join(""));
    return { rows, picture: qrPicture(value) };
  } catch (error) {
    return { error: error.name };
  }
});
process.stdout.write(JSON.stringify(made));
"""


def qr(*values: str) -> list[dict[str, Any]]:
    assert NODE is not None
    script = Path(__file__).parents[1] / "src" / "ballastd" / "web" / "qr.js"
    done = subprocess.run(
        [NODE, "--input-type=module", "-e", QR_SCRIPT, script.as_uri()],
        input=json.dumps(values),
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=True,
    )
    made: list[dict[str, Any]] = json.loads(done.stdout)
    return made


def test_the_matrices_are_those_that_a_decoder_has_read() -> None:
    for made, expected in zip(qr(*PICTURES), PICTURES.values(), strict=True):
        assert sha256("\n".join(made["rows"]).encode()).hexdigest() == expected


def test_the_smallest_version_is_used_and_it_has_its_finders() -> None:
    values = [("y" * count) for most in CAPACITY[:-1] for count in (most, most + 1)]
    finder = ["1111111", "1000001", "1011101", "1011101", "1011101", "1000001", "1111111"]
    versions = [v for n in range(1, 10) for v in (n, n + 1)]
    for made, version in zip(qr(*values), versions, strict=True):
        rows = made["rows"]
        size = 17 + 4 * version
        assert [len(row) for row in rows] == [size] * size
        for top, left in ((0, 0), (0, size - 7), (size - 7, 0)):
            assert [row[left : left + 7] for row in rows[top : top + 7]] == finder
        timing = "".join("10"[at % 2] for at in range(8, size - 8))
        assert rows[6][8 : size - 8] == timing


def test_a_text_that_does_not_fit_is_refused() -> None:
    assert qr("z" * 214, "\u65e5" * 72) == [{"error": "RangeError"}] * 2


def test_the_picture_draws_the_matrix_with_a_quiet_zone_and_names_no_text() -> None:
    (made,) = qr(LOCAL)
    rows, picture = made["rows"], made["picture"]
    size = len(rows) + 8
    assert picture["attrs"] == {
        "class": "qr",
        "viewBox": f"0 0 {size} {size}",
        "role": "img",
        "aria-label": "QR code for your phone",
    }
    paper, ink = picture["children"]
    assert paper["attrs"] == {"class": "qr-paper", "width": str(size), "height": str(size)}
    assert ink["attrs"]["shape-rendering"] == "crispEdges"
    drawn = {(int(x), int(y)) for x, y in re.findall(r"M(\d+) (\d+)h1v1h-1z", ink["attrs"]["d"])}
    assert drawn == {
        (x + 4, y + 4) for y, row in enumerate(rows) for x, on in enumerate(row) if on == "1"
    }


def made(*addresses: tuple[str, str], access: str = "read") -> list[Any]:
    listed = addresses or ((LOCAL, "local"),)
    found = {
        "id": CODE,
        "access": access,
        "expires_in_s": 120,
        "addresses": [{"url": url, "network": network} for url, network in listed],
    }
    return [201, found]


def state(name: str, left: float = 100) -> list[Any]:
    return [200, {"state": name, "expires_in_s": left}]


def dashboard(tmp_path: Path, *steps: Any, **given: Any) -> dict[str, Any]:
    given.setdefault("replies", [made()])
    return show(tmp_path, steps=[*OPEN, *steps], **given)


def words(page: dict[str, Any]) -> str:
    return text(page["areas"]["phone-body"])


def tags(page: dict[str, Any], tag: str) -> list[dict[str, Any]]:
    return [e for e in elements(page, "phone-body") if e["tag"] == tag]


def buttons(page: dict[str, Any]) -> list[str]:
    return [text(e) for e in tags(page, "BUTTON")]


def drawn(page: dict[str, Any]) -> str:
    return "".join(e["attrs"]["d"] for e in tags(page, "PATH") if "shape-rendering" in e["attrs"])


def sent(result: dict[str, Any]) -> list[tuple[str, str]]:
    return [(c["method"], c["path"]) for c in result["calls"]]


BEGIN = ("POST", "phone-pairing")
WITHDRAW = ("DELETE", f"phone-pairing/{CODE}")


def test_a_code_is_shown_for_viewing_with_the_steps(tmp_path: Path) -> None:
    result = dashboard(tmp_path)
    page = result["seen"][-1]
    assert sent(result) == [BEGIN]
    assert result["calls"][0]["body"] == {"access": "read"}
    assert page["phone"] == {"open": True, "title": "Pair your phone"}
    assert drawn(page)
    said = words(page)
    for part in (
        "2 min 0 s left",
        "6-digit number",
        "This network can read along",
        "No tray icon there?",
    ):
        assert part in said
    assert buttons(page) == ["View only", "Full control"]


def test_full_control_makes_a_new_code_and_withdraws_the_old(tmp_path: Path) -> None:
    result = dashboard(
        tmp_path,
        ["tap", ["phone-body", "Full control"]],
        replies=[made(), [200, {}], made(access="control")],
    )
    assert sent(result) == [BEGIN, WITHDRAW, BEGIN]
    bodies = [c["body"] for c in result["calls"] if c["method"] == "POST"]
    assert bodies == [{"access": "read"}, {"access": "control"}]


def test_a_read_only_user_is_offered_no_control(tmp_path: Path) -> None:
    page = dashboard(tmp_path, environments=machines(access="read")[:1])["seen"][-1]
    assert buttons(page) == ["View only"]


def test_a_remote_machine_on_screen_still_pairs_with_this_computer(tmp_path: Path) -> None:
    result = show(
        tmp_path,
        environments=machines(),
        view="list",
        peers={MAC: {}},
        replies=[made()],
        steps=[["tap", ["environments", "Mac"]], *OPEN, TICK],
    )
    assert sent(result) == [BEGIN]
    assert f"phone-pairing/{CODE}" in result["gets"]
    assert not [path for path in result["gets"] if "environments/" in path and "phone" in path]


def test_chips_switch_the_picture_and_say_what_each_network_needs(tmp_path: Path) -> None:
    listed = [(TAILNET, "tailscale"), (LOCAL, "local"), (OTHER, "local")]
    result = dashboard(
        tmp_path,
        ["tap", ["phone-body", "This network 2"]],
        replies=[made(*listed)],
    )
    before, after = result["seen"][-2:]
    assert buttons(before)[2:] == ["Tailscale", "This network 1", "This network 2"]
    assert "Your phone needs Tailscale too." in words(before)
    assert "can read along" in words(after)
    assert drawn(before) != drawn(after)


def test_the_states_of_a_code_up_to_a_paired_phone(tmp_path: Path) -> None:
    looks = [state("waiting"), state("claimed", 90), state("approved", 80), state("paired", 70)]
    result = dashboard(tmp_path, TICK, TICK, TICK, TICK, CLOSE, looks=looks)
    _, _, _, waiting, claimed, agreed, done, closed = result["seen"]
    assert drawn(waiting)
    assert "Compare the number on the phone with the one in the tray" in words(claimed)
    assert not drawn(claimed)
    assert "1 min 30 s left" in words(claimed) or "1 min 29 s left" in words(claimed)
    assert "Waiting for the phone" in words(agreed)
    assert "signed in" not in words(agreed)
    assert "Your phone is signed in" in words(done)
    assert buttons(done) == ["Done"]
    assert not closed["phone"]["open"]
    assert sent(result) == [BEGIN]


def test_closing_takes_back_a_code_that_was_approved_but_never_used(tmp_path: Path) -> None:
    result = dashboard(tmp_path, TICK, CLOSE, looks=[state("approved", 80)])
    assert "Waiting for the phone" in words(result["seen"][-2])
    assert sent(result) == [BEGIN, WITHDRAW]


@pytest.mark.parametrize(
    "given",
    [
        {"looks": [[409, {"error": {"code": "sign_in_refused", "message": "gone"}}]]},
        {"looks": [state("waiting", 1)]},
    ],
)
def test_an_expired_or_refused_code_offers_a_new_one(tmp_path: Path, given: dict[str, Any]) -> None:
    result = dashboard(
        tmp_path,
        TICK,
        TICK,
        ["tap", ["phone-body", "New code"]],
        replies=[made(), made()],
        **given,
    )
    over, again = result["seen"][-2:]
    assert "This code has expired or was refused" in words(over)
    assert not drawn(over)
    assert drawn(again)
    assert sent(result) == [BEGIN, BEGIN]


def refused(status: int, code: str, message: str) -> list[Any]:
    return [status, {"error": {"code": code, "message": message}}]


def test_a_daemon_on_this_computer_only_explains_and_shows_no_code(tmp_path: Path) -> None:
    result = dashboard(tmp_path, replies=[refused(409, "phone_unreachable", "no")])
    page = result["seen"][-1]
    assert page["phone"]["title"] == "A phone cannot reach this ballastd"
    said = words(page)
    assert "this computer only" in said
    assert "nothing was changed" in said.lower()
    assert "host under [api] in ballastd.toml" in said
    assert not drawn(page)
    assert buttons(page) == ["Close"]


@pytest.mark.parametrize(
    "reply",
    [
        refused(403, "forbidden", "a read-only dashboard cannot give a phone full control"),
        refused(429, "too_many_attempts", "too many attempts: wait a minute and try again"),
        refused(409, "sign_in_refused", "only a signed-in dashboard of this daemon can pair"),
    ],
)
def test_another_error_is_shown_as_it_is(tmp_path: Path, reply: list[Any]) -> None:
    page = dashboard(tmp_path, replies=[reply])["seen"][-1]
    message = reply[1]["error"]["message"]
    assert message in words(page)
    assert "Try again" in buttons(page)
    assert ("Protect ballastd with a token\u2026" in words(page)) is ("signed-in" in message)


@pytest.mark.parametrize(
    "leave",
    [
        [CLOSE],
        [["dismiss", "phone"]],
        [["click", "clear-token"]],
        [["expire", None]],
    ],
)
def test_leaving_withdraws_the_code_and_wipes_the_picture(tmp_path: Path, leave: list[Any]) -> None:
    result = show(tmp_path, replies=[made()], steps=[["login", BEARER], *OPEN, *leave])
    page = result["seen"][-1]
    assert not page["phone"]["open"]
    assert page["areas"]["phone-body"]["children"] == []
    (withdrawn,) = [c for c in result["calls"] if c["method"] == "DELETE"]
    assert withdrawn["path"] == WITHDRAW[1]
    assert withdrawn["token"] == f"Bearer {BEARER}"


def test_a_code_that_arrives_after_closing_is_withdrawn(tmp_path: Path) -> None:
    result = show(
        tmp_path, replies=[made()], steps=[["delay", None], *OPEN, CLOSE, ["arrive", None]]
    )
    assert sent(result) == [BEGIN, WITHDRAW]
    assert result["seen"][-1]["areas"]["phone-body"]["children"] == []


def test_neither_the_id_nor_an_address_is_written_into_the_page(tmp_path: Path) -> None:
    listed = [(TAILNET, "tailscale"), (LOCAL, "local")]
    result = dashboard(tmp_path, TICK, TICK, replies=[made(*listed)], looks=[state("claimed")])
    for page in result["seen"]:
        written = json.dumps(page["areas"]) + json.dumps(page["phone"]) + str(page["stored"])
        for secret in (CODE, "#pair", "/ui"):
            assert secret not in written


def phone(tmp_path: Path, *steps: Any, **given: Any) -> dict[str, Any]:
    given.setdefault("replies", [CLAIMED, WAITING, APPROVED])
    return show(tmp_path, hash=f"#pair={CODE}", steps=list(steps), **given)


def test_the_phone_shows_the_number_then_that_it_is_signed_in(tmp_path: Path) -> None:
    result = phone(tmp_path, ["elapse", 1], ["elapse", 2], firstVisit=True)
    waiting, approved, inside = result["seen"]
    assert waiting["address"] == "/ui"
    assert waiting["signing"] == {"hidden": False, "number": "123 456"}
    assert waiting["signedIn"] == {
        "wait": True,
        "done": False,
        "tray": False,
        "cancel": "Cancel",
        "way": False,
        "advanced": False,
    }
    assert approved["signedIn"]["done"]
    assert not approved["signing"]["hidden"]
    assert not approved["tour"]["open"]
    assert approved["token"] is None
    assert inside["signing"]["hidden"]
    assert inside["token"] == SESSION
    assert inside["stored"]["ballastd.signed-in"] == "phone"
    assert result["calls"][0]["body"] == {"id": CODE}


@pytest.mark.parametrize("fragment", ["#pair=short", f"#pair={CODE}/x", f"#phone={CODE}"])
def test_a_malformed_code_signs_nothing_in(tmp_path: Path, fragment: str) -> None:
    result = show(tmp_path, hash=fragment)
    assert result["calls"] == []
    assert result["seen"][0]["address"] is None


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (
            refused(409, "sign_in_refused", "gone"),
            f"This code has expired or was used already. {PAIR_AGAIN}",
        ),
        (refused(429, "too_many_attempts", "wait a minute"), "Wait a minute."),
        (refused(503, "stopping", "is it running?"), f"Is it running? {PAIR_AGAIN}"),
    ],
)
def test_a_refused_phone_is_told_how_to_get_a_new_code(
    tmp_path: Path, reply: list[Any], expected: str
) -> None:
    page = phone(tmp_path, replies=[reply])["seen"][-1]
    assert page["login"] == {**page["login"], "hidden": False, "error": expected}
    assert not page["signedIn"]["way"]
    assert page["focus"] == "login-title"


def test_cancelling_on_the_phone_ends_at_the_login_panel(tmp_path: Path) -> None:
    page = phone(tmp_path, ["click", "signing-cancel"], ["elapse", 1])["seen"][-1]
    assert page["login"]["error"] == PAIR_AGAIN
    assert not page["signedIn"]["advanced"]
    assert page["token"] is None


def test_an_ended_session_of_a_phone_says_to_pair_again(tmp_path: Path) -> None:
    page = phone(tmp_path, ["elapse", 1], ["elapse", 2], ["expire", None])["seen"][-1]
    error = page["login"]["error"]
    assert PAIR_AGAIN in error
    assert "from the tray" not in error


def test_using_a_token_instead_opens_the_field(tmp_path: Path) -> None:
    result = show(
        tmp_path,
        hash=f"#sign-in={CODE}",
        replies=[CLAIMED, WAITING],
        steps=[["click", "signing-cancel"]],
    )
    waiting, page = result["seen"]
    assert waiting["signedIn"]["tray"]
    assert page["signedIn"]["advanced"]
    assert page["focus"] == "token"


def test_every_new_element_is_in_the_page_and_errors_are_outside_the_fold() -> None:
    index = web_text("index.html")
    ids = set(re.findall(r'id="([^"]+)"', index))
    used = {
        name
        for script in ("app.js", "phone.js")
        for name in re.findall(r'\$\("([a-z][a-z-]*)"\)', web_text(script))
    }
    used |= {"login-advanced", "unlock-advanced", "token", "control-token"}
    assert used - ids == set()
    for fold in re.findall(r"<details.*?</details>", index, re.DOTALL):
        assert "login-error" not in fold
        assert "unlock-error" not in fold
