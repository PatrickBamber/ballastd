"""The web GUI on phones, foldables, tablets and desktops.

The first part reads the static files and always runs. The second drives ``ballast demo`` in real
browsers and is skipped without Playwright or its browser binaries. Each engine and viewport loads
the page once, measures every view, and the tests judge those measurements.
"""

from __future__ import annotations

import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from html.parser import HTMLParser
from importlib.resources import files
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from ballastd.client import BallastClient, DaemonUnreachable
from tests.test_demo import free_port, start

CREDIT = "Built by Patrick Bamber"
HEADERS = {
    "workloads": [
        "Workload",
        "State",
        "Driver",
        "Declared memory",
        "Observed memory",
        "Actions",
    ],
    "leases": ["Lease", "Workload", "Held by", "Expires", "Actions"],
    "reservations": [
        "Reservation",
        "Pool",
        "Held by",
        "Requested",
        "Still held",
        "Expires",
        "Actions",
    ],
}
MACHINES = ("Demo machine", "Studio workstation", "Travel laptop")


def web_names(*suffixes: str) -> list[str]:
    folder = files("ballastd").joinpath("web")
    return sorted(entry.name for entry in folder.iterdir() if entry.name.endswith(suffixes))


def web_text(name: str) -> str:
    return files("ballastd").joinpath("web", name).read_text("utf-8")


def all_css() -> str:
    return "\n".join(web_text(name) for name in web_names(".css"))


class Page(HTMLParser):
    """What the static tests need of ``index.html``."""

    VOID = frozenset({"meta", "link", "input", "br", "hr", "img", "path", "use", "rect"})

    def __init__(self) -> None:
        super().__init__()
        self.viewport = ""
        self.stack: list[tuple[str, dict[str, str | None]]] = []
        self.credit_places: list[list[tuple[str, dict[str, str | None]]]] = []
        self.tables: dict[str, list[str]] = {}
        self._headers: list[str] = []
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        found = dict(attrs)
        if tag == "meta" and found.get("name") == "viewport":
            self.viewport = found.get("content") or ""
        if tag == "table":
            self._headers = []
        if tag == "th":
            self._cell = []
        if tag == "tbody" and found.get("id"):
            self.tables[str(found["id"])] = self._headers
        if tag not in self.VOID:
            self.stack.append((tag, found))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.stack.pop()

    def handle_endtag(self, tag: str) -> None:
        if tag == "th" and self._cell is not None:
            self._headers.append(" ".join("".join(self._cell).split()))
            self._cell = None
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                return

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)
        if CREDIT in " ".join(data.split()):
            self.credit_places.append(list(self.stack))


def parsed_index() -> Page:
    page = Page()
    page.feed(web_text("index.html"))
    return page


SCRIPT_TOKEN = re.compile(
    r"""
    (?P<comment> //[^\n]* | /\*.*?\*/ )
    | (?P<text> "(?:\\.|[^"\\\n])*" | '(?:\\.|[^'\\\n])*' )
    | (?P<regex> (?<=[(,=:\[!&|?{};])\s*/(?![/*])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/ )
    | (?P<template> ` )
    | (?P<open> \{ )
    | (?P<close> \} )
    """,
    re.VERBOSE | re.DOTALL,
)
TEMPLATE_END = re.compile(r"(?:\\.|\$(?!\{)|[^`$\\])*(`|\$\{)", re.DOTALL)


def script_comments(source: str) -> list[int]:
    """Line numbers of comments in a script; strings, templates and regexes are skipped."""
    found: list[int] = []
    braces = [False]
    index = 0
    while token := SCRIPT_TOKEN.search(source, index):
        index = token.end()
        kind = token.lastgroup
        if kind == "comment":
            found.append(source.count("\n", 0, token.start()) + 1)
        elif kind == "open":
            braces.append(False)
        template = kind == "template" or (kind == "close" and braces.pop())
        if template and (rest := TEMPLATE_END.match(source, index)):
            index = rest.end()
            if rest[1] == "${":
                braces.append(True)
    return found


def test_the_comment_scan_reads_scripts_correctly() -> None:
    plain = 'a = "http://x"; b = `//${ {c: `/*`}.c }//`; d = x.replace(/\\/\\/*$/, "");'
    assert script_comments(plain) == []
    assert script_comments(plain + "\n// one\ne = `${f /* two */}`;") == [2, 3]


def test_the_viewport_covers_the_screen_and_allows_zoom() -> None:
    content = parsed_index().viewport.replace(" ", "").lower()
    parts = dict(part.partition("=")[::2] for part in content.split(",") if part)
    assert parts.get("width") == "device-width", content
    assert parts.get("viewport-fit") == "cover", content
    assert parts.get("user-scalable") not in ("no", "0"), content
    assert "maximum-scale" not in parts, content


@pytest.mark.parametrize("side", ["top", "right", "bottom", "left"])
def test_the_styles_keep_clear_of_the_safe_area(side: str) -> None:
    assert f"env(safe-area-inset-{side}" in all_css()


def test_the_styles_respect_reduced_motion() -> None:
    assert "prefers-reduced-motion" in all_css()


def test_touch_selects_have_a_height_of_their_own() -> None:
    """WebKit on macOS ignores ``min-height`` on a native select, so it needs ``height``."""
    _, _, touch = web_text("fleet.css").partition("@media (pointer: coarse) {")
    assert re.search(r"\n  select \{\s*height: var\(--hit\);", touch)


def test_web_sources_have_no_comments() -> None:
    found = [f"{name}: comment" for name in web_names(".css") if "/*" in web_text(name)]
    for name in web_names(".js"):
        found += [f"{name}:{line}" for line in script_comments(web_text(name))]
    assert found == []


def test_the_credit_is_only_in_the_about_part_of_settings() -> None:
    counts = {
        name: " ".join(web_text(name).split()).count(CREDIT) for name in web_names(".html", ".js")
    }
    assert sum(counts.values()) == 1, counts
    (place,) = parsed_index().credit_places
    chain = [(tag, attrs.get("id") or attrs.get("aria-labelledby")) for tag, attrs in place]
    assert ("dialog", "about") in chain, chain
    assert ("section", "about-title") in chain, chain
    assert chain.index(("dialog", "about")) < chain.index(("section", "about-title")), chain


@pytest.mark.parametrize("body", list(HEADERS))
def test_the_tables_keep_their_columns(body: str) -> None:
    assert parsed_index().tables.get(body) == HEADERS[body]


VIEWPORTS = (
    (320, 568, True),
    (344, 882, True),
    (374, 832, True),
    (390, 844, True),
    (430, 932, True),
    (717, 884, True),
    (768, 1024, True),
    (884, 717, True),
    (1024, 768, True),
    (844, 390, True),
    (1440, 900, False),
)
ENGINES = ("chromium", "webkit")
CASES = [(engine, *size) for engine, size in product(ENGINES, VIEWPORTS)]
TOUCH_CASES = [case for case in CASES if case[3]]
VIEWS = ("all-map", "all-list", "machine", "workload", "settings", "tour", "confirm")


def case_id(case: tuple[str, int, int, bool]) -> str:
    return f"{case[0]}-{case[1]}x{case[2]}"


MEASURE = """
({ width, touch }) => {
  for (const animation of document.getAnimations()) {
    try { animation.finish(); } catch (error) { void error; }
  }
  const visible = (el) => {
    if (!el.checkVisibility({ visibilityProperty: true, opacityProperty: false })) return false;
    if (el.closest(".sr")) return false;
    const box = el.getBoundingClientRect();
    return box.width > 0 && box.height > 0;
  };
  const name = (el) => {
    const mark = el.id ? "#" + el.id : [...el.classList].map((each) => "." + each).join("");
    const text = (el.getAttribute("aria-label") || el.textContent || "").trim();
    return el.tagName.toLowerCase() + mark + " " + JSON.stringify(text.slice(0, 30));
  };
  const size = (box) => Math.round(box.width * 10) / 10 + "x" + Math.round(box.height * 10) / 10;
  const contained = (el) => {
    let up = el.parentElement;
    while (up && up !== document.body && up !== document.documentElement) {
      if (["auto", "scroll", "hidden", "clip"].includes(getComputedStyle(up).overflowX)) {
        return true;
      }
      up = up.parentElement;
    }
    return false;
  };
  const dialogs = [...document.querySelectorAll("dialog[open]")];
  const top = dialogs.find((each) => each.id === "tour") || dialogs.at(-1) || null;
  const root = top || document.body;
  const within = [root, ...root.querySelectorAll("*")].filter(visible);
  const overflow = [];
  const page = document.documentElement;
  if (page.scrollWidth > width) overflow.push("document scrollWidth " + page.scrollWidth);
  if (page.clientWidth > width) overflow.push("document clientWidth " + page.clientWidth);
  const wide = [];
  for (const el of within) {
    const box = el.getBoundingClientRect();
    if (box.right <= width + 0.5 || contained(el)) continue;
    if (wide.some((outer) => outer.contains(el))) continue;
    wide.push(el);
    overflow.push(name(el) + " right edge " + Math.round(box.right) + ", " + size(box));
  }
  if (top) {
    for (const el of [top, ...top.querySelectorAll(".detail-body, .wizard")]) {
      const style = getComputedStyle(el).overflowX;
      if (style !== "hidden" && style !== "clip" && el.scrollWidth > el.clientWidth + 1) {
        overflow.push(name(el) + " scrolls " + el.scrollWidth + " in " + el.clientWidth);
      }
    }
  }
  const small = [];
  const fonts = [];
  const slices = [];
  if (touch) {
    const wanted = "button, summary, select, input, [role=button], a[href]";
    for (const el of within.filter((each) => each.matches(wanted))) {
      if (el.matches("input[type=hidden]")) continue;
      if (el.matches(".mem-seg, .mem-cache")) continue;
      if (getComputedStyle(el).pointerEvents === "none") continue;
      const sentence = el.matches("a[href]") && el.closest("p");
      if (sentence && sentence.textContent.trim() !== el.textContent.trim()) continue;
      const boxed = el.matches("input[type=checkbox], input[type=radio]");
      const hit = (boxed && el.closest("label")) || el;
      const box = hit.getBoundingClientRect();
      if (box.width < 43.5 || box.height < 43.5) small.push(name(el) + " is " + size(box));
    }
    const typed = "select, textarea, input:not([type=checkbox], [type=radio], [type=hidden])";
    for (const el of within.filter((each) => each.matches(typed))) {
      const font = parseFloat(getComputedStyle(el).fontSize);
      if (font < 16) fonts.push(name(el) + " has font-size " + font + "px");
    }
    const pools = new Map();
    for (const el of within.filter((each) => each.matches(".mem-seg, .mem-cache"))) {
      const id = el.dataset.seg;
      const pool = id.slice(0, id.indexOf("/"));
      const rows = [...root.querySelectorAll(".mem-legend tr[data-seg]")];
      const known = rows.some((row) => row.dataset.seg === id);
      const part = known ? id : id.slice(0, id.lastIndexOf("/"));
      if (!pools.has(pool)) pools.set(pool, new Set());
      pools.get(pool).add(part);
    }
    for (const [pool, parts] of pools) {
      const buttons = [...root.querySelectorAll(".mem-legend tr[data-seg]")]
        .filter((row) => row.dataset.seg.startsWith(pool + "/"))
        .map((row) => row.querySelector(".mem-open"))
        .filter((button) => button && visible(button));
      if (buttons.length < parts.size) {
        slices.push(pool + ": " + buttons.length + " legend buttons for " + parts.size + " parts");
      }
      for (const button of buttons) {
        const box = button.getBoundingClientRect();
        if (box.width < 43.5 || box.height < 43.5) {
          slices.push(pool + " legend " + name(button) + " is " + size(box));
        }
      }
    }
  }
  return {
    overflow: overflow.slice(0, 8),
    small: [...new Set(small)],
    fonts,
    slices,
    coarse: matchMedia("(pointer: coarse)").matches,
    credit: document.body.innerText.split("Built by Patrick Bamber").length - 1,
  };
}
"""

TABLES = """
(width) => {
  const lost = [];
  const unlabelled = [];
  const seen = [];
  for (const id of ["workloads", "leases", "reservations"]) {
    const body = document.getElementById(id);
    const wrap = body.closest(".table-wrap");
    const headers = [...body.closest("table").querySelectorAll("thead th")]
      .map((each) => each.textContent.trim());
    const rows = [...body.querySelectorAll("tr")].filter((row) => !row.querySelector("td.empty"));
    if (rows.length) seen.push(id);
    const scrolls = wrap.scrollWidth > wrap.clientWidth + 1;
    const reachable = ["auto", "scroll"].includes(getComputedStyle(wrap).overflowX) && scrolls;
    if (width <= 640 && scrolls) {
      unlabelled.push(id + " table scrolls " + wrap.scrollWidth + " in " + wrap.clientWidth);
    }
    if (rows.length && id !== "reservations") {
      const cells = [...rows[0].children];
      headers.forEach((header, column) => {
        const cell = cells[column];
        const where = id + " column " + header;
        if (!cell) { lost.push(where + " has no cell"); return; }
        const control = cell.querySelector("button, a, input, select");
        if (!cell.textContent.trim() && !control) { lost.push(where + " is empty"); return; }
        const box = cell.getBoundingClientRect();
        const inside = box.width > 0 && box.left >= -0.5 && box.right <= width + 0.5;
        if (!inside && !reachable) {
          lost.push(where + " is at " + Math.round(box.left) + ".." + Math.round(box.right));
        }
      });
    }
    if (width > 640) continue;
    for (const row of rows) {
      [...row.children].forEach((cell, column) => {
        if (!cell.textContent.trim() && !cell.firstElementChild) return;
        const label = cell.dataset.label;
        const shown = getComputedStyle(cell, "::before").content;
        if (!label || label !== headers[column] || ["none", "normal", '""'].includes(shown)) {
          unlabelled.push(id + " " + headers[column] + " cell: data-label " + label +
            ", ::before " + shown);
        }
      });
    }
  }
  return { lost, unlabelled: [...new Set(unlabelled)], seen };
}
"""


@dataclass
class Measured:
    case: str
    width: int
    views: dict[str, dict[str, Any]] = field(default_factory=dict)
    broken: dict[str, str] = field(default_factory=dict)
    tables: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def findings(self, key: str) -> list[str]:
        missing = [f"{view}: not reached: {why}" for view, why in self.broken.items()]
        return missing + [
            f"{view} at {self.width}px: {finding}"
            for view, measured in self.views.items()
            for finding in measured[key]
        ]


def drain(process: subprocess.Popen[str]) -> list[threading.Thread]:
    threads = [
        threading.Thread(target=stream.read, daemon=True)
        for stream in (process.stdout, process.stderr)
        if stream is not None
    ]
    for thread in threads:
        thread.start()
    return threads


def wait_until_online(client: BallastClient, process: subprocess.Popen[str]) -> None:
    """A loaded computer can take most of a minute to start the three machines."""
    deadline = time.monotonic() + 120
    while True:
        with suppress(DaemonUnreachable):
            found = client.call("GET", "/environments")["environments"]
            if [each["state"] for each in found] == ["online"] * len(MACHINES):
                return
        assert process.poll() is None, "the demo ended"
        assert time.monotonic() < deadline, "the demo did not come online"
        time.sleep(0.25)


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
def demo(playwright: Any, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    process = start(tmp_path_factory.mktemp("viewport-demo"), port)
    threads = drain(process)
    try:
        client = BallastClient(url, timeout=10)

        wait_until_online(client, process)
        yield f"{url}/ui"
    finally:
        process.terminate()
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=10)
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        for thread in threads:
            thread.join(timeout=10)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()


def open_page(browser: Any, url: str, errors: list[str], **options: Any) -> tuple[Any, Any]:
    context = browser.new_context(**options)
    context.set_default_timeout(20000)
    context.set_default_navigation_timeout(60000)
    page = context.new_page()

    def console(message: Any) -> None:
        if message.type == "error" and "Content Security Policy" in message.text:
            errors.append(f"console: {message.text}")

    page.on("pageerror", lambda error: errors.append(f"pageerror: {error}"))
    page.on("console", console)
    page.goto(url)
    for machine in MACHINES:
        page.locator("#environments button", has_text=machine).wait_for(timeout=60000)
    api: Any = pytest.importorskip("playwright.sync_api")
    offered = False
    with suppress(api.TimeoutError):
        page.locator("#tour[open]").wait_for(timeout=10000)
        offered = True
    if offered:
        page.click("#tour-skip")
    return context, page


def show_all(page: Any, view: str) -> None:
    page.click("#environments [data-environment=all]")
    page.click(f"#fleet-bar [data-view={view}]")
    page.locator("#fleet-map *" if view == "map" else "#fleet *").first.wait_for()


def show_machine(page: Any) -> None:
    page.locator("#environments button", has_text=MACHINES[0]).click()
    page.locator("#cards .card .opener").first.wait_for()
    page.locator("#leases [data-action]").first.wait_for(state="attached")
    page.evaluate("() => { for (const d of document.querySelectorAll('details')) d.open = true; }")
    page.locator("#owner-settings > *").first.wait_for(state="attached")
    page.locator("#auto-tuning > *").first.wait_for(state="attached")


def show_workload(page: Any) -> None:
    page.locator("#cards .card .opener").first.click()
    page.locator("#detail[open] #detail-body > *").first.wait_for()
    page.wait_for_timeout(200)
    page.evaluate(
        "() => { for (const d of document.querySelectorAll('#detail details')) d.open = true; }"
    )


def show_settings(page: Any) -> None:
    page.click("#about-open")
    page.locator("#about[open] #about-facts > *").first.wait_for()


def show_tour(page: Any) -> None:
    page.click("#tour-open")
    page.locator("#tour[open] #tour-body > *").first.wait_for()


def show_confirm(page: Any) -> None:
    page.locator("#cards [data-action=stop]:not([disabled])").first.click()
    page.locator("#confirm[open]").wait_for()


def close_dialogs(page: Any) -> None:
    page.evaluate(
        "() => { for (const d of [...document.querySelectorAll('dialog[open]')].reverse())"
        " d.close(); }"
    )


def measure(page: Any, result: Measured, touch: bool) -> None:
    api: Any = pytest.importorskip("playwright.sync_api")
    steps: tuple[tuple[str, Callable[[], None], bool], ...] = (
        ("all-map", lambda: show_all(page, "map"), True),
        ("all-list", lambda: show_all(page, "list"), True),
        ("machine", lambda: show_machine(page), True),
        ("workload", lambda: show_workload(page), True),
        ("settings", lambda: show_settings(page), False),
        ("tour", lambda: show_tour(page), True),
        ("confirm", lambda: show_confirm(page), True),
    )
    for view, show, close in steps:
        try:
            show()
            page.wait_for_timeout(50)
            result.views[view] = page.evaluate(MEASURE, {"width": result.width, "touch": touch})
            if view == "confirm":
                page.click("#confirm-cancel")
                page.locator("#confirm[open]").wait_for(state="detached")
            if view == "machine":
                result.tables = page.evaluate(TABLES, result.width)
            if view == "settings":
                about = page.locator("#about").inner_text()
                result.views[view]["credit_in_about"] = about.count(CREDIT)
        except api.Error as error:
            result.broken[view] = " ".join(str(error).split())[:200]
        if close or view in result.broken:
            close_dialogs(page)


@pytest.fixture(scope="module", params=CASES, ids=case_id)
def measured(
    request: pytest.FixtureRequest, browsers: Callable[[str], Any], demo: str
) -> Iterator[Measured]:
    engine, width, height, touch = request.param
    result = Measured(case_id(request.param), width)
    options: dict[str, Any] = {"viewport": {"width": width, "height": height}}
    if touch:
        options |= {"is_mobile": True, "has_touch": True}
    context, page = open_page(browsers(engine), demo, result.errors, **options)
    try:
        measure(page, result, touch)
        yield result
    finally:
        context.close()


def listed(found: list[str]) -> str:
    return "\n".join(found)


def is_touch(result: Measured) -> bool:
    return not result.case.endswith("1440x900")


def test_every_view_can_be_reached(measured: Measured) -> None:
    assert measured.broken == {}
    assert set(measured.views) == set(VIEWS)


def test_nothing_overflows_sideways(measured: Measured) -> None:
    found = measured.findings("overflow")
    assert not found, listed(found)


def test_touch_targets_are_large_enough(measured: Measured) -> None:
    if not is_touch(measured):
        pytest.skip("not a touch viewport")
    coarse = {view: found["coarse"] for view, found in measured.views.items()}
    assert all(coarse.values()), f"pointer is not coarse: {coarse}"
    found = measured.findings("small") + measured.findings("slices")
    assert not found, listed(found)


def test_fields_do_not_make_the_page_zoom(measured: Measured) -> None:
    if not is_touch(measured):
        pytest.skip("not a touch viewport")
    found = measured.findings("fonts")
    assert not found, listed(found)


def test_every_table_column_can_be_read(measured: Measured) -> None:
    assert measured.tables, measured.broken
    assert {"workloads", "leases"} <= set(measured.tables["seen"]), measured.tables["seen"]
    found = [f"machine at {measured.width}px: {each}" for each in measured.tables["lost"]]
    assert not found, listed(found)


def test_narrow_tables_label_their_cells(measured: Measured) -> None:
    if measured.width > 640:
        pytest.skip("wide enough for columns")
    assert measured.tables, measured.broken
    found = [f"machine at {measured.width}px: {each}" for each in measured.tables["unlabelled"]]
    assert not found, listed(found)


def test_the_credit_shows_only_in_settings(measured: Measured) -> None:
    for view in ("all-map", "all-list", "machine", "workload", "confirm"):
        assert measured.views.get(view, {}).get("credit") == 0, (view, measured.broken)
    assert measured.views.get("settings", {}).get("credit_in_about") == 1, measured.broken


def test_the_page_has_no_script_or_policy_errors(measured: Measured) -> None:
    assert measured.errors == []


def test_reduced_motion_stops_every_animation(browsers: Callable[[str], Any], demo: str) -> None:
    errors: list[str] = []
    context, page = open_page(
        browsers("chromium"),
        demo,
        errors,
        viewport={"width": 390, "height": 844},
        is_mobile=True,
        has_touch=True,
        reduced_motion="reduce",
    )
    script = """
    () => document.getAnimations()
      .filter((each) => each.playState === "running")
      .map((each) => (each.animationName || each.transitionProperty || "animation") + " on " +
        each.effect.target.tagName + "." + each.effect.target.getAttribute("class"))
    """
    try:
        running: dict[str, list[str]] = {}
        views: tuple[tuple[str, Callable[[], None]], ...] = (
            ("all-map", lambda: show_all(page, "map")),
            ("machine", lambda: show_machine(page)),
            ("settings", lambda: show_settings(page)),
        )
        for view, show in views:
            show()
            page.wait_for_timeout(100)
            running[view] = page.evaluate(script)
        assert running == {"all-map": [], "machine": [], "settings": []}
    finally:
        context.close()


def test_the_keyboard_shows_where_the_focus_is(browsers: Callable[[str], Any], demo: str) -> None:
    errors: list[str] = []
    context, page = open_page(
        browsers("chromium"), demo, errors, viewport={"width": 1440, "height": 900}
    )
    script = """
    () => {
      const el = document.activeElement;
      if (!el || el.tagName !== "BUTTON") return null;
      for (const each of el.getAnimations()) each.finish();
      const style = getComputedStyle(el);
      const outline = style.outlineStyle !== "none" && parseFloat(style.outlineWidth) > 0;
      return { name: el.textContent.trim(), outline, shadow: style.boxShadow };
    }
    """
    try:
        found = None
        for _ in range(12):
            page.keyboard.press("Tab")
            found = page.evaluate(script)
            if found:
                break
        assert found, "Tab reached no button"
        assert found["outline"] or found["shadow"] != "none", found
    finally:
        context.close()


def test_a_laptop_shows_the_tables_whole_and_the_map_takes_a_click(
    browsers: Callable[[str], Any], demo: str
) -> None:
    errors: list[str] = []
    context, page = open_page(
        browsers("chromium"), demo, errors, viewport={"width": 1280, "height": 800}
    )
    script = """
    () => [...document.querySelectorAll(".table-wrap")]
      .filter((each) => each.clientWidth && each.querySelector("tbody")?.id)
      .map((each) => [each.querySelector("tbody").id, each.scrollWidth - each.clientWidth])
    """
    try:
        show_all(page, "map")
        page.locator(".map-node.hub button").first.click(timeout=5000)
        show_machine(page)
        beyond = dict(page.evaluate(script))
        assert {"workloads", "leases"} <= set(beyond)
        assert not any(beyond.values()), beyond
        assert not errors
    finally:
        context.close()
