"""The memory guard parts of the dashboard in real browsers, against a real ``ballast serve``.

The daemon measures this host and reads a made-up recorder log. The whole module is skipped
without Playwright, its browser binaries, or a ``process`` driver that runs here. With
``BALLASTD_SCREENSHOTS`` naming a directory outside the repository, each case saves pictures.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from tests.flight_fixture import line, panic_log, write_log
from tests.ports import free_port

ROOT = Path(__file__).resolve().parent.parent
READ = "test-read-token-000000000000"
MUTATE = "test-mutate-token-0000000000"
CREDIT = "Built by Patrick Bamber"
GIB = 2**30
FLOOR = "commit_floor_bytes"
FLOOR_INPUT = f"#adv-{FLOOR}"
SECTIONS = ("live-section", "recorder-section", "advanced-settings")
HOSTILE_USER = "somebodyprivate"
HOSTILE = (
    HOSTILE_USER,
    "--api-key",
    "sk-hostile-0000",
    "192.0.2.77",
    "<img src=x onerror=alert(1)>",
)
HOSTILE_PROGRAMS = (
    f"/Users/{HOSTILE_USER}/bin/serve --api-key sk-hostile-0000",
    f"C:\\Users\\{HOSTILE_USER}\\tool.exe --host 192.0.2.77",
    "<img src=x onerror=alert(1)>",
)

CASES = (
    ("chromium", 1440, 900, False),
    ("chromium", 390, 844, True),
    ("chromium", 374, 832, True),
    ("chromium", 344, 882, True),
    ("chromium", 884, 717, True),
    ("chromium", 717, 884, True),
    ("chromium", 768, 1024, True),
    ("webkit", 390, 844, True),
    ("webkit", 768, 1024, True),
)

MEASURE = """
({ width, sections }) => {
  for (const animation of document.getAnimations()) {
    try { animation.finish(); } catch (error) { void error; }
  }
  const visible = (el) => {
    if (!el.checkVisibility({ visibilityProperty: true })) return false;
    if (el.closest(".sr, .live-hide")) return false;
    const head = el.closest("thead");
    if (head && getComputedStyle(head).clipPath !== "none") return false;
    const box = el.getBoundingClientRect();
    return box.width > 1 && box.height > 1;
  };
  const name = (el) => {
    const mark = el.id ? "#" + el.id : [...el.classList].map((each) => "." + each).join("");
    const text = (el.getAttribute("aria-label") || el.textContent || "").trim();
    return el.tagName.toLowerCase() + mark + " " + JSON.stringify(text.slice(0, 30));
  };
  const size = (box) => Math.round(box.width * 10) / 10 + "x" + Math.round(box.height * 10) / 10;
  const contained = (el, clips) => {
    let up = el.parentElement;
    while (up && up !== document.body && up !== document.documentElement) {
      if (clips.includes(getComputedStyle(up).overflowX)) return true;
      up = up.parentElement;
    }
    return false;
  };
  const roots = sections.map((id) => document.getElementById(id)).filter(Boolean);
  const inside = roots.flatMap((root) => [root, ...root.querySelectorAll("*")]).filter(visible);
  const overflow = [];
  const page = document.documentElement;
  if (page.scrollWidth > Math.min(width, innerWidth)) {
    overflow.push("document scrollWidth " + page.scrollWidth + ", innerWidth " + innerWidth);
  }
  const wide = [];
  const judge = (el, clips) => {
    const box = el.getBoundingClientRect();
    if (box.right <= width + 0.5 || contained(el, clips)) return;
    if (wide.some((outer) => outer.contains(el))) return;
    wide.push(el);
    overflow.push(name(el) + " right edge " + Math.round(box.right) + ", " + size(box));
  };
  for (const el of inside) judge(el, ["auto", "scroll"]);
  for (const el of [...document.body.querySelectorAll("*")].filter(visible)) {
    if (!roots.some((root) => root.contains(el))) {
      judge(el, ["auto", "scroll", "hidden", "clip"]);
    }
  }
  const small = [];
  const fonts = [];
  const wanted = "button, summary, select, input, a[href]";
  for (const el of inside.filter((each) => each.matches(wanted))) {
    if (el.matches("input[type=hidden]")) continue;
    const boxes = [el, ...(el.matches("input[type=checkbox]") ? el.labels : [])]
      .map((each) => each.getBoundingClientRect());
    if (!boxes.some((box) => box.width >= 43.5 && box.height >= 43.5)) {
      small.push(name(el) + " is " + size(boxes[0]));
    }
    if (el.matches("select, input:not([type=checkbox], [type=radio], [type=range])")) {
      const font = parseFloat(getComputedStyle(el).fontSize);
      if (font < 16) fonts.push(name(el) + " has font-size " + font + "px");
    }
  }
  const boxOf = (selector) => {
    const el = document.querySelector(selector);
    if (!el || !visible(el)) return null;
    const box = el.getBoundingClientRect();
    return { left: box.left, right: box.right, width: box.width, height: box.height };
  };
  const text = (selector) => document.querySelector(selector)?.innerText.trim() ?? null;
  return {
    overflow: overflow.slice(0, 10),
    small: [...new Set(small)],
    fonts: [...new Set(fonts)],
    sections: Object.fromEntries(sections.map((id) => [id, boxOf("#" + id) !== null])),
    ram: text("#live [data-key=memory] .live-value"),
    pressure: text("#live .live-level"),
    banner: text("#recorder .rec-banner"),
    run: text("#recorder .rec-run[aria-pressed=true]"),
    timeline: boxOf("#recorder .rec-svg"),
    endmark: boxOf("#recorder .rec-stopped text"),
    endword: document.querySelector("#recorder .rec-stopped text")?.textContent ?? null,
    events: text("#recorder section[data-key=events]"),
    inputs: [...document.querySelectorAll("#advanced-settings input")]
      .filter(visible).map((each) => {
      const box = each.getBoundingClientRect();
      return { id: each.id || each.getAttribute("aria-label"), left: box.left, right: box.right };
    }),
    coarse: matchMedia("(pointer: coarse)").matches,
  };
}
"""


@dataclass
class Daemon:
    url: str
    port: int
    state: Path
    home: Path
    env: dict[str, str]

    def call(
        self, method: str, path: str, token: str | None = MUTATE, body: Any = None
    ) -> tuple[int, Any]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        headers = {} if token is None else {"Authorization": f"Bearer {token}"}
        sent = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            sent = json.dumps(body)
        try:
            connection.request(method, path, body=sent, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
        finally:
            connection.close()

    def get(self, path: str) -> Any:
        status, found = self.call("GET", path)
        assert status == 200, (path, status, found)
        return found

    def floor(self) -> int:
        rows = self.get("/settings/advanced")["settings"]
        (value,) = [row["value"] for row in rows if row["name"] == FLOOR]
        return int(value)

    def reset_floor(self) -> None:
        status, found = self.call("POST", "/settings/advanced", body={FLOOR: None})
        assert status == 200, found


def seed(telemetry: Path) -> None:
    """The log of the fixture, and before it a short clean run full of things to hide."""
    now = time.time()
    panic_log(telemetry, now=now)
    at = now - 7200
    processes = [{"name": each, "count": 1, "rss_bytes": 3 * GIB} for each in HOSTILE_PROGRAMS]
    write_log(
        telemetry,
        [
            line("start", at, "older-boot", version="0.0.0"),
            line("programs", at + 1, "older-boot", processes=processes),
            line(
                "decision",
                at + 2,
                "older-boot",
                event="throttled",
                signals=[f"/home/{HOSTILE_USER}/secret"],
                reason=f"/home/{HOSTILE_USER}/run --api-key sk-hostile-0000",
                decision="--api-key",
            ),
            line("stop", at + 3, "older-boot"),
        ],
        "host.1.jsonl",
    )


def stop(process: subprocess.Popen[bytes]) -> None:
    with suppress(OSError):
        process.send_signal(getattr(signal, "CTRL_BREAK_EVENT", signal.SIGTERM))
    with suppress(subprocess.TimeoutExpired):
        process.wait(timeout=30)
    if process.poll() is None:
        process.kill()
        process.wait(timeout=30)


@pytest.fixture(scope="module")
def playwright() -> Iterator[Any]:
    api: Any = pytest.importorskip("playwright.sync_api")
    with api.sync_playwright() as running:
        yield running


@pytest.fixture(scope="module")
def browsers(playwright: Any) -> Iterator[Callable[[str], Any]]:
    opened: dict[str, Any] = {}

    def browser(engine: str) -> Any:
        if engine not in opened:
            kind = getattr(playwright, engine)
            if not Path(kind.executable_path).exists():
                pytest.skip(f"the {engine} browser is not installed")
            opened[engine] = kind.launch()
        return opened[engine]

    yield browser
    for each in opened.values():
        each.close()


@pytest.fixture(scope="module")
def daemon(playwright: Any, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Daemon]:
    home = tmp_path_factory.mktemp("guard-viewport")
    state = home / "state"
    config = home / "ballastd.toml"
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.upper().startswith(("BALLAST_", "BALLASTD_"))
    }
    env |= {
        "BALLASTD_READ_TOKEN": READ,
        "BALLASTD_MUTATE_TOKEN": MUTATE,
        "PYTHONUNBUFFERED": "1",
    }
    command = [sys.executable, "-m", "ballastd"]
    subprocess.run(
        [*command, "init", "--detect", "--state-dir", state.as_posix(), "-o", str(config)],
        cwd=home,
        env=env,
        check=True,
        capture_output=True,
        timeout=300,
    )
    text = config.read_text("utf-8")
    assert "\n[api]\n" in text
    config.write_text(text.replace("\n[api]\n", "\n[api]\nlinks = false\n", 1), "utf-8")
    seed(state / "telemetry")
    port = free_port()
    found = Daemon(f"http://127.0.0.1:{port}", port, state, home, env)
    log = home / "serve.log"
    with log.open("wb") as output:
        process = subprocess.Popen(
            [*command, "serve", "--config", str(config), "--port", str(port)],
            cwd=home,
            env=env,
            stdout=output,
            stderr=output,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
    try:
        deadline = time.monotonic() + 120
        while True:
            with suppress(OSError, http.client.HTTPException):
                if found.call("GET", "/health", None)[0] == 200:
                    break
            if process.poll() is not None:
                said = log.read_text("utf-8", errors="replace")[-2000:]
                if "platform_unsupported" in said:
                    pytest.skip(f"the process driver cannot run here: {said[-300:]}")
                pytest.fail(f"the daemon ended:\n{said}")
            assert time.monotonic() < deadline, "the daemon did not answer within 120 s"
            time.sleep(0.25)
        yield found
    finally:
        stop(process)


def open_page(
    browser: Any, daemon: Daemon, errors: list[str], token: str = MUTATE, **options: Any
) -> tuple[Any, Any]:
    context = browser.new_context(**options)
    context.set_default_timeout(30000)
    context.set_default_navigation_timeout(90000)
    context.add_init_script("localStorage.setItem('ballastd.introduced', '1')")
    page = context.new_page()

    def console(message: Any) -> None:
        refused = ("Content Security Policy", "Content-Security-Policy")
        if message.type == "error" and any(each in message.text for each in refused):
            errors.append(f"console: {message.text}")

    page.on("pageerror", lambda error: errors.append(f"pageerror: {error}"))
    page.on("console", console)
    page.goto(f"{daemon.url}/ui")
    page.locator("#login-summary").click()
    page.locator("#token").fill(token)
    page.locator("#login-form button").click()
    page.locator("#main").wait_for()
    return context, page


def open_advanced(page: Any) -> None:
    """The form is in the Settings dialog."""
    if not page.locator("#about[open]").count():
        page.locator("#about-open").click()
    page.locator(FLOOR_INPUT).wait_for()


def close_settings(page: Any) -> None:
    if page.locator("#about[open]").count():
        page.locator("#about-close").click()
        page.locator("#about[open]").wait_for(state="detached")


def open_details(page: Any) -> None:
    page.evaluate(
        "ids => { for (const id of ids) for (const d of "
        "document.querySelectorAll(`#${id} details, details#${id}`)) d.open = true; }",
        list(SECTIONS),
    )


def show_earlier_events(page: Any) -> None:
    older = page.locator("#recorder [data-older]")
    if older.count():
        older.click()
        older.wait_for(state="detached")


def shoot(page: Any, case: str) -> None:
    named = os.environ.get("BALLASTD_SCREENSHOTS")
    if not named:
        return
    folder = Path(named).resolve()
    assert not folder.is_relative_to(ROOT), "screenshots never go into the repository"
    folder.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(folder / f"{case}-page.png"), full_page=True, scale="css")
    for section in SECTIONS:
        target = page.locator(f"#{section}")
        if target.is_visible():
            target.screenshot(path=str(folder / f"{case}-{section}.png"), scale="css")


@dataclass
class Measured:
    case: str
    width: int
    touch: bool
    found: dict[str, Any] = field(default_factory=dict)
    broken: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    seen_errors: list[str] = field(default_factory=list)
    about_credit: int = -1
    page_credit: int = -1

    def read(self, key: str) -> Any:
        assert key in self.found, f"{self.case}: not measured: {self.broken}"
        return self.found[key]


def case_id(case: tuple[str, int, int, bool]) -> str:
    return f"{case[0]}-{case[1]}x{case[2]}"


@pytest.fixture(scope="module", params=CASES, ids=case_id)
def measured(
    request: pytest.FixtureRequest, browsers: Callable[[str], Any], daemon: Daemon
) -> Iterator[Measured]:
    engine, width, height, touch = request.param
    result = Measured(case_id(request.param), width, touch)
    options: dict[str, Any] = {"viewport": {"width": width, "height": height}}
    if touch:
        options |= {"has_touch": True, "is_mobile": True}
        if (engine, width) == ("webkit", 390):
            options["device_scale_factor"] = 3
    api: Any = pytest.importorskip("playwright.sync_api")
    context, page = open_page(browsers(engine), daemon, result.errors, **options)
    try:
        for selector in ("#live .live-level", "#recorder .rec-svg"):
            try:
                page.locator(selector).wait_for(timeout=30000)
            except api.Error:
                result.broken.append(f"{selector} did not appear")
        show_earlier_events(page)
        result.page_credit = page.locator("body").inner_text().count(CREDIT)
        try:
            open_advanced(page)
        except api.Error:
            result.broken.append("the advanced form did not open")
        open_details(page)
        page.wait_for_timeout(200)
        result.found = page.evaluate(MEASURE, {"width": width, "sections": list(SECTIONS)})
        page.locator("#about[open] #about-facts > *").first.wait_for()
        result.about_credit = page.locator("#about").inner_text().count(CREDIT)
        result.seen_errors = list(result.errors)
        close_settings(page)
        shoot(page, result.case)
        yield result
    finally:
        context.close()


def test_nothing_sticks_out_sideways(measured: Measured) -> None:
    found = measured.read("overflow")
    assert not found, "\n".join(found)


def test_the_three_sections_show(measured: Measured) -> None:
    assert measured.read("sections") == dict.fromkeys(SECTIONS, True), measured.broken


def test_the_live_part_says_the_memory_and_the_pressure(measured: Measured) -> None:
    assert re.search(r"\d.*GiB", measured.read("ram") or "", re.DOTALL), measured.found["ram"]
    assert measured.read("pressure") in ("Normal", "Warning", "Critical")


def test_the_recorder_tells_how_the_run_ended(measured: Measured) -> None:
    width = measured.width
    assert "No clean end was recorded" in (measured.read("banner") or ""), measured.broken
    assert "Computer restarted" in (measured.read("run") or "")
    timeline = measured.read("timeline")
    assert timeline, measured.broken
    assert min(timeline["width"], timeline["height"]) > 0, timeline
    assert timeline["left"] >= -0.5, timeline
    assert timeline["right"] <= width + 0.5, timeline
    endmark = measured.read("endmark")
    assert endmark, measured.broken
    assert endmark["left"] >= -0.5, endmark
    assert endmark["right"] <= width + 0.5, endmark
    assert "Computer restarted" in (measured.read("endword") or "")


def test_the_recorder_lists_the_refusal_and_the_throttle(
    measured: Measured, daemon: Daemon
) -> None:
    events = daemon.get("/flight-recorder?limit=600")["events"]
    titles = {each["code"]: each["title"] for each in events}
    assert {"guard.refuse", "throttled"} <= set(titles), sorted(titles)
    shown = measured.read("events") or ""
    for code in ("guard.refuse", "throttled"):
        assert titles[code] in shown, (code, titles[code], measured.broken)


def test_the_advanced_inputs_are_inside_the_screen(measured: Measured) -> None:
    inputs = measured.read("inputs")
    assert any(each["id"] == f"adv-{FLOOR}" for each in inputs), measured.broken
    out = [each for each in inputs if each["left"] < -0.5 or each["right"] > measured.width + 0.5]
    assert out == []


def test_touch_targets_are_large_enough(measured: Measured) -> None:
    if not measured.touch:
        pytest.skip("not a touch viewport")
    assert measured.read("coarse"), "the pointer is not coarse"
    assert measured.read("sections") == dict.fromkeys(SECTIONS, True), measured.broken
    found = measured.read("small")
    assert not found, "\n".join(found)


def test_fields_do_not_make_the_page_zoom(measured: Measured) -> None:
    if not measured.touch:
        pytest.skip("not a touch viewport")
    assert measured.read("inputs"), measured.broken
    found = measured.read("fonts")
    assert not found, "\n".join(found)


def test_the_credit_shows_only_in_settings_about(measured: Measured) -> None:
    assert measured.page_credit == 0
    assert measured.about_credit == 1


def test_the_page_has_no_script_or_policy_errors(measured: Measured) -> None:
    assert measured.about_credit >= 0, measured.broken
    assert measured.seen_errors == []


@dataclass
class Desk:
    page: Any
    errors: list[str]


@pytest.fixture(scope="module")
def desk(browsers: Callable[[str], Any], daemon: Daemon) -> Iterator[Desk]:
    errors: list[str] = []
    context, page = open_page(
        browsers("chromium"), daemon, errors, viewport={"width": 1440, "height": 900}
    )
    try:
        yield Desk(page, errors)
    finally:
        context.close()


def input_shows(page: Any, value: str) -> None:
    page.wait_for_function(
        "([selector, value]) => document.querySelector(selector)?.value === value",
        arg=[FLOOR_INPUT, value],
    )


def saved_in_the_file(state: Path) -> list[Any]:
    path = state / "advanced.json"
    if not path.exists():
        return []
    found: list[Any] = []
    pending: list[Any] = [json.loads(path.read_text("utf-8"))]
    while pending:
        each = pending.pop()
        if isinstance(each, dict):
            found += [each[FLOOR]] if FLOOR in each else []
            pending += each.values()
        elif isinstance(each, list):
            pending += each
    return found


def test_a_setting_saved_in_the_form_is_seen_everywhere(desk: Desk, daemon: Daemon) -> None:
    page = desk.page
    save = page.locator("#advanced-settings [data-key=save]")
    wanted = 5 * GIB // 2
    try:
        open_advanced(page)
        page.locator(FLOOR_INPUT).fill("2.5")
        save.click()
        page.locator(f"#advanced-settings [data-reset={FLOOR}]").wait_for()
        assert daemon.floor() == wanted
        shown = subprocess.run(
            [
                *(sys.executable, "-m", "ballastd", "advanced", "show", "--json"),
                *("--url", daemon.url, "--token", READ),
            ],
            cwd=daemon.home,
            env=daemon.env,
            check=True,
            capture_output=True,
            text=True,
            timeout=300,
        )
        rows = json.loads(shown.stdout)["settings"]
        assert [row["value"] for row in rows if row["name"] == FLOOR] == [wanted]
        assert saved_in_the_file(daemon.state) == [wanted]

        page.locator(FLOOR_INPUT).fill("2000")
        problem = page.locator(f"#adv-{FLOOR}-help")
        assert "from 0 to 1024 GiB" in problem.inner_text()
        assert save.is_disabled()
        assert daemon.floor() == wanted
        page.locator("#advanced-settings [data-undo]").click()
        input_shows(page, "2.5")

        page.locator(f"#advanced-settings [data-reset={FLOOR}]").click()
        input_shows(page, "1")
        assert daemon.floor() == GIB
        assert saved_in_the_file(daemon.state) == []
    finally:
        close_settings(page)
        daemon.reset_floor()


def test_a_change_through_the_api_shows_when_the_form_opens_again(
    desk: Desk, daemon: Daemon
) -> None:
    page = desk.page
    try:
        open_advanced(page)
        close_settings(page)
        status, found = daemon.call("POST", "/settings/advanced", body={FLOOR: 3 * GIB})
        assert status == 200, found
        open_advanced(page)
        input_shows(page, "3")
    finally:
        close_settings(page)
        daemon.reset_floor()


def live_reading(page: Any) -> float:
    with page.expect_response(
        lambda reply: urlsplit(reply.url).path.endswith("/host/live"), timeout=60000
    ) as caught:
        pass
    return float(caught.value.json()["at"])


LIVE_BOXES = """
() => {
  const base = document.getElementById("live").getBoundingClientRect();
  return Object.fromEntries([...document.querySelectorAll("#live .live-card, #live .live-hero")]
    .map((each) => {
      const box = each.getBoundingClientRect();
      return [each.dataset.key, [box.left - base.left, box.top - base.top, box.width, box.height]
        .map(Math.round)];
    }));
}
"""


def test_live_figures_change_without_moving_the_cards(desk: Desk) -> None:
    page = desk.page
    page.locator("#live .live-level").wait_for()
    first = live_reading(page)
    page.wait_for_timeout(200)
    before = page.evaluate(LIVE_BOXES)
    markup = page.locator("#live").inner_html()
    second = live_reading(page)
    third = live_reading(page)
    assert first < third
    assert second <= third
    page.wait_for_function(
        "was => document.getElementById('live').innerHTML !== was", arg=markup, timeout=60000
    )
    after = page.evaluate(LIVE_BOXES)
    assert "memory" in before
    assert after == before


def test_the_timeline_follows_the_keyboard(desk: Desk) -> None:
    page = desk.page
    slider = page.locator("#recorder .rec-slider")
    readout = page.locator("#recorder .rec-readout")
    slider.focus()
    page.keyboard.press("End")
    last = readout.inner_text()
    page.keyboard.press("ArrowLeft")
    page.keyboard.press("ArrowLeft")
    earlier = readout.inner_text()
    assert earlier != last
    page.keyboard.press("Home")
    first = readout.inner_text()
    assert first not in (last, earlier)
    assert "before the end" in (slider.get_attribute("aria-valuetext") or "")


def test_the_events_can_be_filtered(desk: Desk, daemon: Daemon) -> None:
    page = desk.page
    events = daemon.get("/flight-recorder?limit=600")["events"]
    found_in_samples = re.compile(r"^(pressure|compressor|swapfiles|disk|run)\.")
    counts = {
        "all": len(events),
        "alarms": sum(each["tone"] in ("critical", "warning") for each in events),
        "decisions": sum(not found_in_samples.match(each["code"]) for each in events),
    }
    assert 0 < counts["decisions"] < counts["all"], counts
    rows = page.locator("#recorder section[data-key=events] tbody tr")
    for name in ("alarms", "decisions", "all"):
        page.locator(f"#recorder [data-filter={name}]").click()
        if name == "all":
            show_earlier_events(page)
            assert rows.count() == counts[name], (name, counts)
        else:
            assert rows.count() == min(counts[name], 30), (name, counts)
        chip = page.locator(f"#recorder [data-filter={name}]")
        assert chip.get_attribute("aria-pressed") == "true"


def test_a_read_token_sees_everything_and_changes_nothing(
    browsers: Callable[[str], Any], daemon: Daemon
) -> None:
    errors: list[str] = []
    context, page = open_page(
        browsers("chromium"), daemon, errors, READ, viewport={"width": 1440, "height": 900}
    )
    try:
        page.locator("#live .live-level").wait_for()
        page.locator("#recorder .rec-svg").wait_for()
        open_advanced(page)
        controls = page.locator("#advanced-settings input, #advanced-settings button")
        assert controls.count() > 2
        enabled = page.evaluate(
            "() => [...document.querySelectorAll("
            "'#advanced-settings input, #advanced-settings button')]"
            ".filter((each) => !each.disabled).map((each) => each.id || each.textContent)"
        )
        assert enabled == []
        assert errors == []
    finally:
        context.close()


def strings_of(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, each in value.items():
            yield str(key)
            yield from strings_of(each)
    elif isinstance(value, list):
        for each in value:
            yield from strings_of(each)


USER_FOLDER = re.compile(r"(?i)[\\/](users|home)[\\/]+[^\\/\s]")
ARGUMENT = re.compile(r"(?<![\w-])--[A-Za-z]")


def revealing(texts: list[str]) -> list[str]:
    return [
        text[:200]
        for text in texts
        if USER_FOLDER.search(text) or ARGUMENT.search(text) or any(bad in text for bad in HOSTILE)
    ]


def test_no_path_argument_or_hostile_text_leaves_the_daemon(desk: Desk, daemon: Daemon) -> None:
    newest = daemon.get("/flight-recorder?limit=1000")
    answers = [daemon.get("/host/live"), newest]
    older = [run["id"] for run in newest["runs"] if run["id"] != newest["run"]]
    assert older, "the seeded older run is missing"
    answers += [daemon.get(f"/flight-recorder?run={run}&limit=1000") for run in older]
    assert any(answer.get("programs") for answer in answers[2:]), "the hostile programs are gone"
    assert revealing([text for answer in answers for text in strings_of(answer)]) == []

    page = desk.page
    page.locator("#recorder .rec-svg").wait_for()
    texts = []
    try:
        for run in (older[0], newest["run"]):
            page.locator(f'#recorder [data-run="{run}"]').click()
            page.wait_for_function(
                "() => document.querySelector('#recorder [data-key=chart]')"
                "?.getAttribute('aria-busy') === 'false'"
            )
            open_details(page)
            texts += [page.locator(f"#{each}").inner_text() for each in SECTIONS[:2]]
        assert revealing(texts) == []
        assert page.locator("#live img, #recorder img").count() == 0
    finally:
        page.locator(f'#recorder [data-run="{newest["run"]}"]').click()


def test_the_desktop_page_had_no_script_or_policy_errors(desk: Desk) -> None:
    assert desk.errors == []


GETS = ("/host/live", "/flight-recorder", "/settings/advanced")


@pytest.mark.parametrize("path", GETS)
def test_reading_needs_a_token(daemon: Daemon, path: str) -> None:
    assert daemon.call("GET", path, None)[0] == 401
    assert daemon.call("GET", path, "wrong-token-0000000000000000")[0] == 401
    assert daemon.call("GET", path, READ)[0] == 200


def test_changing_needs_the_mutate_token(daemon: Daemon) -> None:
    before = daemon.floor()
    body = {FLOOR: 2 * GIB}
    assert daemon.call("POST", "/settings/advanced", None, body)[0] == 401
    assert daemon.call("POST", "/settings/advanced", READ, body)[0] == 403
    assert daemon.floor() == before


@pytest.mark.parametrize(
    "body",
    [
        {"no_such_setting": 1},
        {FLOOR: "2"},
        {FLOOR: True},
        {"commit_guard": 1},
        {FLOOR: -1},
        {FLOOR: 2**40 + 1},
    ],
    ids=["unknown", "text", "bool-for-bytes", "number-for-switch", "below", "above"],
)
def test_a_wrong_change_is_refused(daemon: Daemon, body: dict[str, Any]) -> None:
    before = daemon.floor()
    status, found = daemon.call("POST", "/settings/advanced", body=body)
    assert status == 422, found
    assert daemon.floor() == before


@pytest.mark.parametrize("path", ["/host/live", "/flight-recorder"])
def test_an_unknown_query_key_is_refused(daemon: Daemon, path: str) -> None:
    status, found = daemon.call("GET", f"{path}?nonsense=1", READ)
    assert status == 422, found
