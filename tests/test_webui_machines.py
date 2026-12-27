"""Linking machines in the dashboard, and signing a browser in from the tray."""

from __future__ import annotations

import base64
import json
from ipaddress import IPv4Address
from pathlib import Path
from typing import Any

import pytest

from tests.test_webui import NODE
from tests.test_webui_dashboard import elements, show, text
from tests.test_webui_environments import MAC, fleet, machines, status

pytestmark = pytest.mark.skipif(NODE is None, reason="needs Node.js")

HERE = "c" * 64
ASKING = "d" * 64
HOSTILE = "<img src=x onerror=alert(1)>"
TAILSCALE = str(IPv4Address(0x64656667))
SIGN_IN = "S" * 24
SECRET = "page-secret-" + "s" * 30
SESSION = "session-token-" + "t" * 30
TYPED = "typed-token-" + "a" * 20

OPEN_SETTINGS = ["click", "about-open"]
CLOSE_PAIRING = ["click", "pairing-close"]
CONFIRM = ["click", "confirm-ok"]
CANCEL = ["click", "confirm-cancel"]


def links(**more: Any) -> dict[str, Any]:
    return {
        "enabled": True,
        "name": "Spark",
        "listener": None,
        "inviting_s": None,
        "dashboards": [],
        "targets": [],
        "addresses": ["192.0.2.5", TAILSCALE],
        "port": 7435,
        **more,
    }


def target(reason: str | None = None, **more: Any) -> dict[str, Any]:
    return {
        "fingerprint": MAC,
        "name": "Mac",
        "access": "control",
        "address": "192.0.2.9:7435",
        "dashboard_fingerprint": HERE,
        "known": True,
        "trouble": reason,
        **more,
    }


def dashboard(access: str | None, **more: Any) -> dict[str, Any]:
    return {
        "fingerprint": ASKING,
        "name": "Laptop",
        "access": access,
        "expires_in_s": None if access else 240,
        "seen_s": None,
        **more,
    }


def invitation(**more: Any) -> str:
    fields = {"host": "192.0.2.9", "port": 7435, "fingerprint": MAC, "name": "Mac", **more}
    packed = base64.urlsafe_b64encode(json.dumps(fields).encode()).decode().rstrip("=")
    return f"ballast-link-{packed}"


def words(page: dict[str, Any], area: str) -> str:
    return text(page["areas"][area])


def offered(page: dict[str, Any], *areas: str) -> list[tuple[str, str | None]]:
    return [
        (e["attrs"]["data-machine"], e["attrs"].get("data-id"))
        for e in elements(page, *areas)
        if "data-machine" in e["attrs"]
    ]


def buttons(page: dict[str, Any], area: str) -> list[str]:
    return [text(e) for e in elements(page, area) if e["tag"] == "BUTTON"]


def key_shown(page: dict[str, Any], area: str) -> list[str]:
    return [text(e) for e in elements(page, area) if e["tag"] == "CODE"]


def sent(result: dict[str, Any]) -> list[tuple[str, str, Any]]:
    return [(c["method"], c["path"], c["body"]) for c in result["calls"]]


def settings(tmp_path: Path, *steps: Any, **given: Any) -> dict[str, Any]:
    given.setdefault("links", links())
    return show(tmp_path, steps=[OPEN_SETTINGS, *steps], **given)


def test_a_machine_alone_offers_both_ways_to_link(tmp_path: Path) -> None:
    page = settings(tmp_path)["seen"][-1]
    assert [action for action, _ in offered(page, "machines")] == ["add", "share", "open-map"]
    assert ("add", None) in offered(page, "environments")


@pytest.mark.parametrize(
    ("given", "says"),
    [
        ({"environments": machines(access="read")[:1]}, "needs full control"),
        ({"links": {"enabled": False, "reason": "missing_extra"}}, "not installed"),
        ({"links": {"enabled": False, "reason": "off"}}, "switched off"),
        ({"links": {"enabled": False, "reason": "unavailable"}}, "not available"),
    ],
)
def test_no_machine_is_added_without_control_or_without_links(
    tmp_path: Path, given: dict[str, Any], says: str
) -> None:
    result = settings(tmp_path, **given)
    page = result["seen"][-1]
    assert says in words(page, "machines")
    assert offered(page, "machines", "environments", "requests") == []
    if "environments" in given:
        assert "links" not in result["gets"]


REASONS = [
    ("not_running", "Not running", False),
    ("unreachable", "Can't be reached", False),
    ("one_way", "Blocked from here", False),
    ("slow", "Too slow", False),
    ("refused", "Access revoked", True),
    ("changed", "Identity changed", True),
    ("waiting", "Waiting for approval", False),
    ("failed", "Link broken", True),
    (None, "Offline", False),
]


@pytest.mark.parametrize(("reason", "state", "pair"), REASONS)
def test_an_offline_machine_says_why_in_the_overview(
    tmp_path: Path, reason: str | None, state: str, pair: bool
) -> None:
    peers = {MAC: {"reason": reason} if reason else {"offline": True}}
    (page,) = show(tmp_path, **fleet(peers=peers, links=links()))["seen"]
    row = page["areas"]["fleet"]["children"][1]
    assert state in text(row)
    assert (("pair-again", MAC) in offered(page, "fleet")) is pair
    assert ("machines", MAC) in offered(page, "fleet")


@pytest.mark.parametrize(("reason", "state", "pair"), [r for r in REASONS if r[0]])
def test_the_table_of_machines_says_why_and_how_to_mend_it(
    tmp_path: Path, reason: str, state: str, pair: bool
) -> None:
    result = settings(tmp_path, links=links(targets=[target(reason)]))
    page = result["seen"][-1]
    table = words(page, "machines")
    assert state in table
    assert ("None yet" in table) is (reason == "waiting")
    again = next(
        e for e in elements(page, "machines") if e["attrs"].get("data-machine") == "pair-again"
    )
    assert (again["attrs"].get("class") == "primary") is pair


def test_a_reachable_machine_is_online_and_an_unasked_one_is_checking(tmp_path: Path) -> None:
    shown = [target(), target(fingerprint=ASKING, name="PC", access="read", known=False)]
    page = settings(tmp_path, links=links(targets=shown))["seen"][-1]
    table = words(page, "machines")
    assert "Online" in table
    assert "Checking" in table
    assert "View only" in table


@pytest.mark.parametrize(
    ("action", "call"),
    [
        ("allow-read", ("POST", f"links/dashboards/{ASKING}/approve", {"access": "read"})),
        ("allow-control", ("POST", f"links/dashboards/{ASKING}/approve", {"access": "control"})),
        ("refuse", ("POST", f"links/dashboards/{ASKING}/refuse", None)),
    ],
)
def test_a_request_is_answered_after_the_keys_are_compared(
    tmp_path: Path, action: str, call: tuple[str, str, Any]
) -> None:
    result = show(
        tmp_path,
        links=links(dashboards=[dashboard(None)]),
        steps=[["machine", ["requests", "review"]], ["machine", ["pairing-body", action]]],
    )
    banner, compare, done = result["seen"]
    assert "Laptop asks to see this machine" in words(banner, "requests")
    assert compare["pairing"]["open"]
    assert key_shown(compare, "pairing-body") == [ASKING]
    assert sent(result) == [call]
    if action == "refuse":
        assert not done["pairing"]["open"]
    else:
        assert done["pairing"]["title"] == "Linked"


@pytest.mark.parametrize(
    ("given", "step", "call"),
    [
        (
            {"dashboards": [dashboard("control")]},
            "revoke",
            ("DELETE", f"links/dashboards/{ASKING}", None),
        ),
        ({"targets": [target()]}, "disconnect", ("DELETE", f"links/targets/{MAC}", None)),
    ],
)
@pytest.mark.parametrize("agreed", [True, False])
def test_access_is_taken_away_only_after_a_confirmation(
    tmp_path: Path,
    given: dict[str, Any],
    step: str,
    call: tuple[str, str, Any],
    agreed: bool,
) -> None:
    result = settings(
        tmp_path,
        ["machine", ["machines", step]],
        CONFIRM if agreed else CANCEL,
        links=links(**given),
    )
    asked = result["seen"][-2]["dialog"]
    assert asked["open"]
    assert sent(result) == ([call] if agreed else [])


def test_limiting_to_viewing_needs_no_question(tmp_path: Path) -> None:
    result = settings(
        tmp_path,
        ["machine", ["machines", "allow-read"]],
        links=links(dashboards=[dashboard("control")]),
    )
    assert not result["seen"][-1]["dialog"]["open"]
    assert sent(result) == [("POST", f"links/dashboards/{ASKING}/approve", {"access": "read"})]


@pytest.mark.parametrize("agreed", [True, False])
def test_full_control_is_given_to_a_viewer_only_after_a_confirmation(
    tmp_path: Path, agreed: bool
) -> None:
    result = settings(
        tmp_path,
        ["machine", ["machines", "allow-control"]],
        CONFIRM if agreed else CANCEL,
        links=links(dashboards=[dashboard("read")]),
    )
    assert "full control" in result["seen"][-2]["dialog"]["title"]
    call = ("POST", f"links/dashboards/{ASKING}/approve", {"access": "control"})
    assert sent(result) == ([call] if agreed else [])


def test_a_request_is_answered_in_settings_without_a_second_question(tmp_path: Path) -> None:
    result = settings(
        tmp_path,
        ["machine", ["machines", "allow-control"]],
        links=links(dashboards=[dashboard(None)]),
    )
    assert key_shown(result["seen"][-2], "machines") == [ASKING]
    call = ("POST", f"links/dashboards/{ASKING}/approve", {"access": "control"})
    assert sent(result) == [call]


def add(*steps: Any) -> list[Any]:
    return [["machine", ["environments", "add"]], *steps]


def test_a_pasted_invitation_is_shown_before_anything_is_sent(tmp_path: Path) -> None:
    pasted = invitation()
    wrapped = f"  {pasted[:20]}\n{pasted[20:]} "
    result = settings(tmp_path, *add(["fill", ["TEXTAREA", wrapped]]))
    page = result["seen"][-1]
    preview = words(page, "pairing-body")
    assert "Invitation from Mac at 192.0.2.9, port 7435" in preview
    assert key_shown(page, "pairing-body") == [MAC]
    name = next(e for e in elements(page, "pairing-body") if e["tag"] == "INPUT")
    assert name["attrs"]["required"] == ""
    assert sent(result) == []


@pytest.mark.parametrize(
    "broken",
    [
        "nonsense",
        "ballast-link-",
        "ballast-link-!!!!",
        "ballast-link-aGVsbG8",
        invitation(fingerprint="short"),
        invitation(host=""),
        invitation()[:40],
    ],
)
def test_a_broken_invitation_is_not_previewed(tmp_path: Path, broken: str) -> None:
    page = settings(tmp_path, *add(["fill", ["TEXTAREA", broken]]))["seen"][-1]
    assert "not a whole invitation" in words(page, "pairing-body")
    assert key_shown(page, "pairing-body") == []


def test_a_refusal_of_the_daemon_stays_in_the_form(tmp_path: Path) -> None:
    refused = {"error": {"code": "link_refused", "message": "that is not an invitation"}}
    result = settings(
        tmp_path,
        *add(["fill", ["TEXTAREA", "nonsense"]], ["submitPairing", None]),
        replies=[[409, refused]],
    )
    page = result["seen"][-1]
    assert page["pairing"]["title"] == "Add a machine"
    assert "That is not an invitation" in words(page, "pairing-body")


CONNECTED = {"fingerprint": MAC, "dashboard_fingerprint": HERE, "expires_in_s": 300}


def connecting(*steps: Any) -> list[Any]:
    return add(["fill", ["TEXTAREA", invitation()]], ["submitPairing", None], *steps)


def test_adding_waits_for_approval_and_then_is_linked(tmp_path: Path) -> None:
    result = settings(
        tmp_path,
        *connecting(
            ["peerBecomes", [MAC, {"reason": None}]],
            ["elapse", 2],
            ["tap", ["pairing-body", "Open Mac"]],
        ),
        environments=machines(),
        peers={MAC: {"reason": "waiting"}},
        replies=[[201, CONNECTED]],
    )
    *_, waiting, _, linked, opened = result["seen"]
    assert sent(result) == [
        ("POST", "links/targets", {"invitation": invitation(), "name": "Mac", "replace": False})
    ]
    assert key_shown(waiting, "pairing-body") == [HERE]
    assert "Waiting for approval" in words(waiting, "pairing-body")
    assert linked["pairing"]["title"] == "Mac is linked"
    assert "full control" in words(linked, "pairing-body")
    assert not opened["pairing"]["open"]
    assert opened["machine"].startswith("Mac")


def test_an_approval_that_never_comes_expires_and_can_be_tried_again(tmp_path: Path) -> None:
    result = settings(
        tmp_path,
        *connecting(
            ["elapse", 301],
            ["elapse", 2],
            ["tap", ["pairing-body", "Try again"]],
            ["fill", ["TEXTAREA", invitation()]],
            ["submitPairing", None],
        ),
        peers={},
        replies=[[201, CONNECTED], [201, CONNECTED]],
    )
    *_, expired, later, again, _, _ = result["seen"]
    assert expired["pairing"]["title"] == "The approval did not come in time"
    assert later["pairing"]["title"] == expired["pairing"]["title"]
    assert again["pairing"]["title"] == "Pair Mac again"
    assert [body["replace"] for _, _, body in sent(result)] == [False, True]


def test_pairing_again_says_so_to_the_daemon(tmp_path: Path) -> None:
    result = settings(
        tmp_path,
        ["machine", ["machines", "pair-again"]],
        ["fill", ["TEXTAREA", invitation()]],
        ["submitPairing", None],
        links=links(targets=[target("refused")]),
        environments=machines(),
        peers={MAC: {"reason": "refused"}},
        replies=[[201, CONNECTED]],
    )
    ((_, path, body),) = sent(result)
    assert path == "links/targets"
    assert body["replace"] is True
    assert body["name"] == "Mac"


def test_the_invitation_of_another_machine_replaces_nothing(tmp_path: Path) -> None:
    result = settings(
        tmp_path,
        ["machine", ["machines", "pair-again"]],
        ["fill", ["TEXTAREA", invitation(fingerprint=HERE)]],
        ["submitPairing", None],
        links=links(targets=[target("changed")]),
        environments=machines(),
        peers={MAC: {"reason": "changed"}},
        replies=[[201, CONNECTED]],
    )
    assert "This key is not the one Mac had" in words(result["seen"][-2], "pairing-body")
    ((_, _, body),) = sent(result)
    assert body["replace"] is False


@pytest.mark.parametrize(
    ("reason", "title"),
    [
        ("refused", "Mac no longer lets this dashboard in"),
        ("changed", "Another ballastd answers where Mac was"),
        ("unreachable", "Approve it on the other computer"),
    ],
)
def test_waiting_ends_only_when_no_approval_can_come(
    tmp_path: Path, reason: str, title: str
) -> None:
    result = settings(
        tmp_path,
        *connecting(["peerBecomes", [MAC, {"reason": reason}]], ["elapse", 2]),
        environments=machines(),
        peers={MAC: {"reason": "waiting"}},
        replies=[[201, CONNECTED]],
    )
    page = result["seen"][-1]
    assert page["pairing"]["title"] == title
    assert ("Can't reach Mac" in words(page, "pairing-body")) is (reason == "unreachable")


INVITED = {"invitation": invitation(name="Spark"), "fingerprint": HERE, "expires_in_s": 300}


def sharing(*steps: Any) -> list[Any]:
    return [["machine", ["machines", "share"]], *steps]


def test_sharing_offers_the_tailscale_address_first_and_sends_what_was_chosen(
    tmp_path: Path,
) -> None:
    result = settings(
        tmp_path,
        *sharing(
            ["tap", ["pairing-body", "192.0.2.5 · this network"]],
            ["submitPairing", None],
        ),
        replies=[[201, INVITED]],
    )
    _, _, asked, _, invited = result["seen"]
    assert buttons(asked, "pairing-body")[:2] == [
        f"{TAILSCALE} · Tailscale",
        "192.0.2.5 · this network",
    ]
    assert sent(result) == [("POST", "links/invitation", {"host": "192.0.2.5", "port": 7435})]
    assert invited["pairing"]["title"] == "Paste this on the other computer"
    assert key_shown(invited, "pairing-body") == [HERE]
    assert "Machine fingerprint (public)" in words(invited, "pairing-body")
    assert "Key of this machine" not in words(invited, "pairing-body")


def test_an_open_listener_keeps_its_address(tmp_path: Path) -> None:
    listener = {"host": "198.51.100.7", "port": 9000, "fingerprint": HERE, "open": True}
    result = settings(
        tmp_path,
        *sharing(["submitPairing", None]),
        links=links(listener=listener),
        replies=[[201, INVITED]],
    )
    assert sent(result) == [("POST", "links/invitation", {"host": "198.51.100.7", "port": 9000})]


def test_without_a_token_sharing_says_how_to_make_one(tmp_path: Path) -> None:
    result = settings(tmp_path, *sharing(), links=links(may_share=False))
    page = result["seen"][-1]
    assert page["pairing"]["title"] == "Set a token first"
    assert "ballast service install --create-tokens" in words(page, "pairing-body")
    assert sent(result) == []


def test_an_expired_invitation_is_not_replaced_by_itself(tmp_path: Path) -> None:
    result = settings(
        tmp_path,
        *sharing(
            ["submitPairing", None],
            ["elapse", 301],
            ["tap", ["pairing-body", "New invitation"]],
        ),
        replies=[[201, INVITED]],
    )
    assert result["seen"][-2]["pairing"]["title"] == "The invitation has expired"
    assert result["seen"][-1]["pairing"]["title"] == "Share this machine"
    assert [method for method, _, _ in sent(result)] == ["POST"]


def test_closing_the_invitation_withdraws_it_and_stops_looking(tmp_path: Path) -> None:
    result = settings(
        tmp_path,
        *sharing(["submitPairing", None], CLOSE_PAIRING, ["elapse", 2], ["elapse", 400]),
        replies=[[201, INVITED]],
    )
    assert [(method, path) for method, path, _ in sent(result)] == [
        ("POST", "links/invitation"),
        ("DELETE", "links/invitation"),
    ]
    assert not result["seen"][-1]["pairing"]["open"]


def test_a_request_that_arrives_is_reviewed_and_the_invitation_is_left(tmp_path: Path) -> None:
    result = settings(
        tmp_path,
        *sharing(
            ["submitPairing", None],
            ["linksBecome", {"dashboards": [dashboard(None)]}],
            ["elapse", 2],
            CLOSE_PAIRING,
        ),
        replies=[[201, INVITED]],
    )
    reviewed = result["seen"][-2]
    assert reviewed["pairing"]["title"] == "Is this your dashboard?"
    assert key_shown(reviewed, "pairing-body") == [ASKING]
    assert [method for method, _, _ in sent(result)] == ["POST"]


def test_a_closed_add_dialog_asks_nothing_more(tmp_path: Path) -> None:
    steps = connecting(CLOSE_PAIRING)
    given: dict[str, Any] = {"peers": {}, "replies": [[201, CONNECTED]]}
    closed = settings(tmp_path, *steps, **given)
    later = settings(tmp_path, *steps, ["elapse", 2], ["elapse", 2], **given)
    asked = f"environments/{MAC}/status"
    assert closed["gets"].count(asked) == 1
    assert later["gets"].count(asked) == 1
    assert [method for method, _, _ in sent(later)] == ["POST"]


def test_linking_is_about_the_local_daemon_whichever_machine_is_shown(tmp_path: Path) -> None:
    result = show(
        tmp_path,
        **fleet(
            ["select", MAC],
            OPEN_SETTINGS,
            ["machine", ["machines", "revoke"]],
            CONFIRM,
            *sharing(["submitPairing", None], CLOSE_PAIRING),
            links=links(dashboards=[dashboard("read")], targets=[target()]),
            replies=[[200, {}], [201, INVITED]],
        ),
    )
    assert [path for _, path, _ in sent(result)] == [
        f"links/dashboards/{ASKING}",
        "links/invitation",
        "links/invitation",
    ]
    assert "links" in result["gets"]
    assert not [p for p in result["gets"] if p.startswith("environments/") and "links" in p]


def test_names_of_dashboards_and_machines_stay_text(tmp_path: Path) -> None:
    result = settings(
        tmp_path,
        ["machine", ["requests", "review"]],
        links=links(
            dashboards=[
                dashboard(None, name=HOSTILE),
                dashboard("read", fingerprint=HERE, name=HOSTILE),
            ],
            targets=[target(name=HOSTILE)],
        ),
    )
    page = result["seen"][-1]
    assert not [e for e in elements(page) if e["tag"] == "IMG"]
    for area in ("requests", "machines", "pairing-body"):
        assert HOSTILE in words(page, area)


CLAIMED = [200, {"number": "123456", "secret": SECRET}]
WAITING = [202, {"state": "waiting"}]
APPROVED = [200, {"state": "approved", "token": SESSION}]


def signing(tmp_path: Path, *steps: Any, **given: Any) -> dict[str, Any]:
    given.setdefault("replies", [CLAIMED, WAITING, APPROVED])
    return show(tmp_path, hash=f"#sign-in={SIGN_IN}", steps=list(steps), **given)


def test_signing_in_shows_the_number_and_then_uses_the_session(tmp_path: Path) -> None:
    result = signing(tmp_path, ["elapse", 1])
    waiting, done = result["seen"]
    assert waiting["address"] == "/ui"
    assert waiting["signing"] == {"hidden": False, "number": "123 456"}
    assert waiting["login"]["hidden"]
    assert waiting["token"] is None
    assert done["token"] == SESSION
    assert done["signing"]["hidden"]
    assert done["access"].startswith("Full control")
    assert sent(result) == [
        ("POST", "sign-in/claim", {"id": SIGN_IN}),
        ("POST", "sign-in/redeem", {"id": SIGN_IN, "secret": SECRET}),
        ("POST", "sign-in/redeem", {"id": SIGN_IN, "secret": SECRET}),
    ]
    assert [c["token"] for c in result["calls"]] == [None, None, None]
    for secret in (SECRET, SESSION):
        assert not [p for p in result["gets"] if secret in p]
        assert secret not in (done["address"] or "")
        assert secret not in json.dumps(done["areas"])


@pytest.mark.parametrize("fragment", ["", "#sign-in=short", f"#sign-in={SIGN_IN}/x", "#other"])
def test_only_a_well_formed_fragment_signs_in(tmp_path: Path, fragment: str) -> None:
    result = show(tmp_path, hash=fragment)
    assert result["calls"] == []
    assert result["seen"][0]["address"] is None


@pytest.mark.parametrize(
    "replies",
    [
        [[409, {"error": {"message": "this sign-in has expired"}}]],
        [CLAIMED, [409, {"error": {"message": "this sign-in has expired"}}]],
    ],
)
def test_a_refused_sign_in_ends_at_the_login_panel(tmp_path: Path, replies: list[Any]) -> None:
    page = signing(tmp_path, replies=replies)["seen"][-1]
    assert page["login"]["hidden"] is False
    assert page["login"]["error"] == "this sign-in has expired"
    assert page["signing"]["hidden"]
    assert page["token"] is None


def test_a_token_can_be_used_instead_and_a_late_approval_is_ignored(tmp_path: Path) -> None:
    result = signing(tmp_path, ["click", "signing-cancel"], ["elapse", 1])
    assert [c["path"] for c in result["calls"]] == ["sign-in/claim", "sign-in/redeem"]
    for page in result["seen"][1:]:
        assert page["login"]["hidden"] is False
        assert page["signing"]["hidden"]
        assert page["token"] is None


@pytest.mark.parametrize("signed_in", [True, False])
def test_clearing_the_token_ends_only_a_session_of_a_sign_in(
    tmp_path: Path, signed_in: bool
) -> None:
    clear = ["click", "clear-token"]
    if signed_in:
        result = signing(tmp_path, ["elapse", 1], clear)
    else:
        result = show(tmp_path, steps=[["login", TYPED], clear])
    ends = [c for c in result["calls"] if c["path"] == "sign-in/end"]
    assert [c["token"] for c in ends] == ([f"Bearer {SESSION}"] if signed_in else [])
    assert result["seen"][-1]["token"] is None


@pytest.mark.parametrize("signed_in", [True, False])
def test_a_session_that_ended_says_how_to_get_back(tmp_path: Path, signed_in: bool) -> None:
    if signed_in:
        result = signing(tmp_path, ["elapse", 1], ["expire", None])
    else:
        result = show(tmp_path, steps=[["login", TYPED], ["expire", None]])
    page = result["seen"][-1]
    assert page["login"]["hidden"] is False
    assert ("tray" in page["login"]["error"]) is signed_in
    assert page["token"] is None


@pytest.mark.parametrize(
    ("host", "local"), [("127.0.0.1:7433", True), ("spark.example:7433", False)]
)
def test_the_login_panel_says_which_daemon_it_is(tmp_path: Path, host: str, local: bool) -> None:
    (page,) = signing(tmp_path, host=host, replies=[[409, {}]])["seen"]
    assert host in page["login"]["where"]
    assert ("computer you are using now" in page["login"]["where"]) is local


FAR = "e" * 64
OFFER = "p-" + "1" * 16
INTRODUCTION = "p-" + "2" * 16


def listening() -> dict[str, Any]:
    return {"host": "192.0.2.5", "port": 7435, "fingerprint": HERE, "open": True}


def modern(**more: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {"may_share": True, "proposals": [], "introducible": []}
    return links(**{**fields, **more})


def paired(**more: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {"two_way": False, "offer": "none", "routes": [], "dashboard": None}
    return target(**{**fields, **more})


def proposal(identifier: str, kind: str, **more: Any) -> dict[str, Any]:
    return {
        "id": identifier,
        "kind": kind,
        "from_name": "Studio" if kind == "offer" else "Mac",
        "name": "Studio" if kind == "offer" else "Tower",
        "fingerprint": FAR,
        "access": "control" if kind == "offer" else None,
        "expires_in_s": 3600,
        "state": "waiting",
        **more,
    }


@pytest.mark.parametrize(
    ("ticked", "extra"),
    [
        (True, {"share_back": "read", "address": {"host": TAILSCALE, "port": 7435}}),
        (False, {"share_back": None}),
    ],
)
def test_connecting_lets_the_other_machine_see_this_one_too(
    tmp_path: Path, ticked: bool, extra: dict[str, Any]
) -> None:
    result = settings(
        tmp_path,
        *add(
            ["fill", ["TEXTAREA", invitation()]],
            ["check", ["pairing-body", ticked]],
            ["submitPairing", None],
        ),
        links=modern(),
        environments=machines(),
        peers={MAC: {"reason": "waiting"}},
        replies=[[201, CONNECTED]],
    )
    assert "Let that machine see this one too" in words(result["seen"][2], "pairing-body")
    base = {"invitation": invitation(), "name": "Mac", "replace": False}
    assert sent(result) == [("POST", "links/targets", {**base, **extra})]


def test_an_open_listener_needs_no_address_to_share_back(tmp_path: Path) -> None:
    result = settings(
        tmp_path,
        *connecting(),
        links=modern(listener=listening()),
        replies=[[201, CONNECTED]],
    )
    ((_, _, body),) = sent(result)
    assert body["share_back"] == "read"
    assert "address" not in body


def test_without_a_token_nothing_is_shared_back(tmp_path: Path) -> None:
    result = settings(
        tmp_path, *connecting(), links=modern(may_share=False), replies=[[201, CONNECTED]]
    )
    page = result["seen"][2]
    assert "Needs a token here first" in words(page, "pairing-body")
    ((_, _, body),) = sent(result)
    assert body["share_back"] is None


SHARE_BACK = ["machine", ["machines", "two-way"]]


@pytest.mark.parametrize(
    ("reply", "says"),
    [
        ([200, {"state": "done"}], "Mac can see this machine too."),
        ([200, {"state": "pending"}], "Approve it on Mac."),
        ([200, {"state": "needs_update"}], "needs ballastd 0.5.3"),
        (
            [409, {"error": {"code": "link_refused", "message": "the other machine said no"}}],
            "The other machine said no",
        ),
    ],
)
def test_a_one_way_link_is_made_two_way_after_one_confirmation(
    tmp_path: Path, reply: list[Any], says: str
) -> None:
    result = settings(
        tmp_path,
        SHARE_BACK,
        ["submitPairing", None],
        links=modern(listener=listening(), targets=[paired()]),
        replies=[reply],
    )
    _, opened, asked, answered = result["seen"]
    assert "One-way" in words(opened, "machines")
    assert asked["pairing"] == {"open": True, "title": "Make it two-way"}
    assert "start, stop and evict workloads on it" in words(asked, "pairing-body")
    assert says in words(answered, "pairing-body")
    assert sent(result) == [("POST", f"links/targets/{MAC}/share-back", {"access": "control"})]


@pytest.mark.parametrize(
    ("given", "offers"),
    [
        (paired(), True),
        (paired(offer="needs_update"), True),
        (paired(offer="pending"), False),
        (paired(two_way=True, offer="done"), False),
    ],
)
def test_only_a_one_way_link_can_be_made_two_way(
    tmp_path: Path, given: dict[str, Any], offers: bool
) -> None:
    page = settings(tmp_path, links=modern(targets=[given]))["seen"][-1]
    assert (("two-way", MAC) in offered(page, "machines")) is offers


@pytest.mark.parametrize(
    ("kind", "button", "path", "body"),
    [
        ("introduction", {"data-value": "read"}, "approve", {"access": "read"}),
        (
            "introduction",
            {"data-value": "control"},
            "approve",
            {"access": "control"},
        ),
        ("introduction", {"data-machine": "proposal-refuse"}, "refuse", None),
        ("offer", {"data-machine": "proposal-approve"}, "approve", {}),
        ("offer", {"data-machine": "proposal-refuse"}, "refuse", None),
    ],
)
def test_a_suggested_link_shows_the_key_and_waits_for_the_user(
    tmp_path: Path, kind: str, button: dict[str, str], path: str, body: Any
) -> None:
    identifier = OFFER if kind == "offer" else INTRODUCTION
    result = show(
        tmp_path,
        links=modern(proposals=[proposal(identifier, kind)]),
        steps=[["hit", ["requests", button]]],
    )
    before = result["seen"][0]
    assert key_shown(before, "requests") == [FAR]
    listening = {"host": "192.0.2.5", "port": 7435, "fingerprint": HERE, "open": True}
    given = modern(proposals=[proposal(identifier, kind)], listener=listening)
    (own,) = show(tmp_path, links=given)["seen"]
    assert key_shown(own, "requests") == [FAR, HERE]
    assert ("Mac suggests linking Tower" in words(before, "requests")) is (kind == "introduction")
    assert sent(result) == [("POST", f"links/proposals/{identifier}/{path}", body)]


@pytest.mark.parametrize(
    ("kind", "says"),
    [("introduction", "Tower still has to approve too"), ("offer", "Adding Studio")],
)
def test_an_approved_suggestion_can_only_be_withdrawn(tmp_path: Path, kind: str, says: str) -> None:
    approved = proposal(INTRODUCTION, kind, state="approved")
    page = show(tmp_path, links=modern(proposals=[approved]))["seen"][-1]
    assert says in words(page, "requests")
    assert buttons(page, "requests") == ["Withdraw"]


def fleet_of_two(**more: Any) -> dict[str, Any]:
    pair = {"a": MAC, "b": FAR, "a_name": "Mac", "b_name": "Tower"}
    return fleet(links=modern(introducible=[pair]), view=None, **more)


def test_the_whole_fleet_is_connected_only_when_confirmed(tmp_path: Path) -> None:
    failed = {"sent": [MAC], "failed": [{"fingerprint": FAR, "reason": "needs_update"}]}
    result = show(
        tmp_path,
        **fleet_of_two(
            steps=[["machine", ["fleet-bar", "fleet"]], ["submitPairing", None]],
            replies=[[200, failed]],
        ),
    )
    _, asked, answered = result["seen"]
    assert asked["pairing"]["title"] == "Connect the whole fleet"
    assert "Each machine still has to approve" in words(asked, "pairing-body")
    assert answered["pairing"]["title"] == "Now approve on each machine"
    assert "Tower: needs ballastd 0.5.3" in words(answered, "pairing-body")
    assert sent(result) == [("POST", "links/introductions", {"a": MAC, "b": FAR})]


def test_a_pair_that_is_not_ticked_is_not_introduced(tmp_path: Path) -> None:
    result = show(
        tmp_path,
        **fleet_of_two(
            steps=[
                ["machine", ["fleet-bar", "fleet"]],
                ["check", ["pairing-body", False]],
                ["submitPairing", None],
            ]
        ),
    )
    assert "Choose at least one pair." in words(result["seen"][-1], "pairing-body")
    assert sent(result) == []


@pytest.mark.parametrize(("told", "says"), [(True, "Unlinked Mac."), (False, "could not be told")])
@pytest.mark.parametrize("agreed", [True, False])
def test_unlinking_ends_both_directions_after_a_confirmation(
    tmp_path: Path, told: bool, says: str, agreed: bool
) -> None:
    introduced = dashboard("read", name="Tower", machine=FAR, introduced_by="Mac")
    result = settings(
        tmp_path,
        ["machine", ["machines", "unlink"]],
        CONFIRM if agreed else CANCEL,
        links=modern(targets=[paired(two_way=True)], dashboards=[introduced]),
        replies=[[200, {"state": "unlinked", "told": told}]],
        environments=machines(),
        peers={MAC: {"status": status("Mac")}},
    )
    asked = result["seen"][-2]["dialog"]
    assert "no longer sees this one" in asked["text"]
    assert asked["groups"][0]["items"] == [["Tower"]]
    assert sent(result) == ([("DELETE", f"links/machines/{MAC}", None)] if agreed else [])
    assert (says in words(result["seen"][-1], "about-notices")) is agreed


def test_names_in_suggested_links_stay_text(tmp_path: Path) -> None:
    hostile = proposal(INTRODUCTION, "introduction", name=HOSTILE, from_name=HOSTILE)
    pair = {"a": MAC, "b": FAR, "a_name": HOSTILE, "b_name": HOSTILE}
    result = show(
        tmp_path,
        **fleet(
            links=modern(proposals=[hostile], introducible=[pair]),
            view=None,
            steps=[["machine", ["fleet-bar", "fleet"]]],
        ),
    )
    page = result["seen"][-1]
    assert not [e for e in elements(page) if e["tag"] == "IMG"]
    for area in ("requests", "pairing-body"):
        assert HOSTILE in words(page, area)


@pytest.mark.parametrize(
    ("told", "untied", "warned"),
    [(False, 2, True), (False, 0, False), (True, 2, False)],
)
def test_access_that_may_remain_after_unlinking_is_said(
    tmp_path: Path, told: bool, untied: int, warned: bool
) -> None:
    result = settings(
        tmp_path,
        ["machine", ["machines", "unlink"]],
        CONFIRM,
        links=modern(targets=[paired(two_way=True)]),
        replies=[[200, {"state": "unlinked", "told": told, "untied": untied}]],
        environments=machines(),
        peers={MAC: {"status": status("Mac")}},
    )
    said = words(result["seen"][-1], "about-notices")
    assert ("may still have access" in said) is warned
    assert ('check "Can see this machine" and revoke its key' in said) is warned


def test_a_closed_dialog_suggests_no_more_links(tmp_path: Path) -> None:
    pairs = [
        {"a": MAC, "b": other, "a_name": "Mac", "b_name": other[:4]} for other in (FAR, "9" * 64)
    ]
    steps = [
        ["machine", ["fleet-bar", "fleet"]],
        ["submitThenClose", None],
    ]
    sent_ok: dict[str, Any] = {"sent": [], "failed": []}
    given = fleet(
        links=modern(introducible=pairs), view=None, steps=steps, replies=[[200, sent_ok]] * 2
    )
    result = show(tmp_path, **given)
    assert result["seen"][-1]["pairing"]["open"] is False
    assert len(sent(result)) == 1


def test_the_button_says_what_the_other_machine_may_do(tmp_path: Path) -> None:
    steps = [
        ["click", "about-open"],
        ["machine", ["machines", "two-way"]],
        ["tap", ["pairing-body", "Full control"]],
        ["tap", ["pairing-body", "View only"]],
    ]
    listening = {"host": "192.0.2.5", "port": 7435, "fingerprint": HERE, "open": True}
    given = modern(targets=[paired(access="read")], listener=listening)
    seen = show(tmp_path, links=given, steps=steps)["seen"]
    says = [buttons(page, "pairing-body")[-1].split(" ")[-3] for page in seen[2:]]
    assert says == ["see", "control", "see"]
