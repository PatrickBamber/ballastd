import { duration, h, svg } from "./dom.js";
import { qrPicture } from "./qr.js";

const POLL_MS = 1500;
const TICK_MS = 500;
const TITLE = "Pair your phone";
const NETWORKS = { tailscale: "Tailscale", local: "This network" };
const NOTES = {
  tailscale: "Your phone needs Tailscale too.",
  local:
    "This network can read along, as the page is not encrypted. Use Tailscale if others share it.",
};
const NO_ICON = "No tray icon there? Start it from the programs menu of that computer.";
const STEPS = [
  "Scan the code with the camera of your phone.",
  "The phone shows a 6-digit number.",
  "The ballastd tray on the computer that runs ballastd asks for it. Confirm there only if both numbers are the same.",
];
const UNREACHABLE = [
  "This ballastd listens on this computer only, so nothing outside can open it. Nothing was changed.",
  "A phone can reach it once ballastd has a token, host under [api] in ballastd.toml is an address of your Tailscale or home network, and ballastd was restarted.",
];
const UNGUARDED =
  "If this ballastd has no token yet, choose Protect ballastd with a token… in the tray menu.";

const $ = (id) => document.getElementById(id);

const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const path = (id) => `phone-pairing/${encodeURIComponent(id)}`;

function button(text, tone, onClick) {
  const made = h("button", { type: "button", class: tone }, text);
  made.addEventListener("click", onClick);
  return made;
}

const actions = (...buttons) => h("div", { class: "dialog-actions" }, ...buttons);

const line = (text, name = "soft") => h("p", { class: name }, text);

const tick = () =>
  svg(
    "svg",
    { class: "done-tick", viewBox: "0 0 48 48", "aria-hidden": "true" },
    svg("circle", { cx: 24, cy: 24, r: 22 }),
    svg("path", { d: "M14 25L21 32L35 17" }),
  );

export function phonePairing({ begin, canControl }) {
  const dialog = $("phone");
  const body = $("phone-body");
  let turn = 0;
  let access = "read";
  let current = null;

  const live = (mine) => mine === turn && dialog.open;

  function withdraw() {
    const code = current;
    current = null;
    code?.call("DELETE", path(code.id)).catch(() => null);
  }

  function show(title, ...children) {
    $("phone-title").textContent = title;
    body.replaceChildren(...children.filter(Boolean));
  }

  function choice() {
    const offered = [["read", "View only"]];
    if (canControl()) offered.push(["control", "Full control"]);
    return h(
      "div",
      { class: "segmented", role: "group", "aria-label": "What the phone may do" },
      offered.map(([value, text]) => {
        const made = button(text, null, () => value !== access && start(value));
        made.setAttribute("aria-pressed", String(value === access));
        return made;
      }),
    );
  }

  function expired() {
    turn += 1;
    current = null;
    show(
      TITLE,
      choice(),
      h("p", { class: "centre", role: "alert" }, "This code has expired or was refused"),
      actions(button("New code", "primary", () => start(access))),
    );
  }

  function failed(error) {
    if (error.code === "phone_unreachable") {
      show(
        "A phone cannot reach this ballastd",
        ...UNREACHABLE.map((text) => line(text, null)),
        line(UNGUARDED),
        actions(button("Close", "primary", close)),
      );
      return;
    }
    show(
      TITLE,
      choice(),
      h("p", { class: "field-error", role: "alert" }, error.message),
      /signed-in dashboard/.test(error.message) && line(UNGUARDED),
      actions(button("Try again", "primary", () => start(access))),
    );
  }

  function paired() {
    turn += 1;
    current = null;
    show(
      TITLE,
      h(
        "div",
        { class: "signing-done" },
        tick(),
        h("p", { role: "status" }, "Your phone is signed in"),
      ),
      actions(button("Done", "primary", close)),
    );
  }

  function compare(left, agreed) {
    const task = agreed
      ? "The tray agreed. Keep the page on your phone open."
      : "Compare the number on the phone with the one in the tray";
    show(
      TITLE,
      h("p", { class: "centre" }, task),
      h(
        "p",
        { class: "waiting-line" },
        h("i"),
        h(
          "span",
          { role: "status" },
          agreed ? "Waiting for the phone" : "Waiting for your answer in the tray",
        ),
      ),
      left,
      !agreed && line(NO_ICON),
    );
  }

  function code(addresses, left) {
    const picture = h("div", { class: "qr-box" });
    const note = h("p", { class: "soft", role: "status" });
    const several = (network) => addresses.filter((each) => each.network === network).length > 1;
    const seen = {};
    const names = addresses.map(({ network }) => {
      seen[network] = (seen[network] ?? 0) + 1;
      return several(network) ? `${NETWORKS[network]} ${seen[network]}` : NETWORKS[network];
    });
    const chips = addresses.map((_, index) => button(names[index], "chip", () => pick(index)));
    function pick(index) {
      const { url, network } = addresses[index];
      picture.replaceChildren(qrPicture(url));
      note.textContent = NOTES[network];
      chips.forEach((chip, at) => chip.setAttribute("aria-pressed", String(at === index)));
    }
    pick(0);
    show(
      TITLE,
      choice(),
      chips.length > 1 && h("div", { class: "chips" }, chips),
      picture,
      left,
      note,
      h(
        "ol",
        { class: "ways" },
        STEPS.map((step) => h("li", null, step)),
      ),
      line(NO_ICON),
    );
  }

  async function start(wanted) {
    withdraw();
    access = wanted;
    turn += 1;
    const mine = turn;
    show(TITLE, choice(), h("p", { class: "soft", role: "status" }, "Making a code…"));
    const call = begin();
    let made;
    try {
      made = await call("POST", "phone-pairing", { access });
    } catch (error) {
      if (live(mine)) failed(error);
      return;
    }
    if (!live(mine)) {
      call("DELETE", path(made.id)).catch(() => null);
      return;
    }
    current = { id: made.id, call };
    const left = h("p", { class: "soft centre" });
    let until = 0;
    const count = () => {
      const seconds = (until - performance.now()) / 1000;
      if (seconds > 0) left.textContent = `${duration(seconds)} left`;
      return seconds > 0;
    };
    const resync = (seconds) => {
      until = performance.now() + 1000 * seconds;
      count();
    };
    resync(made.expires_in_s);
    code(made.addresses, left);
    countdown(mine, count);
    watch(mine, current, left, resync);
  }

  async function countdown(mine, count) {
    while (live(mine)) {
      await pause(TICK_MS);
      if (live(mine) && !count()) expired();
    }
  }

  async function watch(mine, made, left, resync) {
    let shown = "waiting";
    while (live(mine)) {
      await pause(POLL_MS);
      if (!live(mine)) return;
      let found;
      try {
        found = await made.call("GET", path(made.id));
      } catch (error) {
        if (live(mine) && error.status === 409) expired();
        continue;
      }
      if (!live(mine)) return;
      if (found.state === "paired") return paired();
      resync(found.expires_in_s);
      if (found.state !== shown) {
        shown = found.state;
        compare(left, shown === "approved");
      }
    }
  }

  function wipe() {
    withdraw();
    turn += 1;
    body.replaceChildren();
  }

  function close() {
    wipe();
    if (dialog.open) dialog.close();
  }

  function open() {
    if (!dialog.open) dialog.showModal();
    $("phone-title").focus();
    start("read");
  }

  dialog.addEventListener("close", () => {
    if (!dialog.open) wipe();
  });
  $("phone-close").addEventListener("click", close);

  return { open, close };
}
