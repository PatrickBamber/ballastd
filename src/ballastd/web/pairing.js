import { icon } from "./charts.js";
import { duration, h } from "./dom.js";
import { glyph, machineKind } from "./environments.js";
import { accessName, keyView, linkPicture, requestCard, trouble } from "./machines.js";

const POLL_MS = 1500;
const PREFIX = "ballast-link-";
const FINAL = new Set(["refused", "changed", "failed"]);
const LOOPBACK = /^(127\.|localhost$|\[?::1\]?$)/;
const ANY = new Set(["0.0.0.0", "::"]);
const TAILSCALE = /^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\./;

const $ = (id) => document.getElementById(id);

export function readInvitation(text) {
  const packed = text.replace(/\s+/g, "");
  if (!packed.startsWith(PREFIX)) return null;
  try {
    const plain = atob(packed.slice(PREFIX.length).replaceAll("-", "+").replaceAll("_", "/"));
    const bytes = Uint8Array.from(plain, (character) => character.charCodeAt(0));
    const { host, port, fingerprint, name } = JSON.parse(new TextDecoder().decode(bytes));
    if (!host || !port || !/^[a-f0-9]{64}$/.test(fingerprint)) return null;
    return { host: String(host), port: Number(port), fingerprint, name: String(name ?? "") };
  } catch {
    return null;
  }
}

async function copy(area) {
  area.focus();
  area.select();
  try {
    await navigator.clipboard.writeText(area.value);
    return true;
  } catch {
    return document.execCommand("copy");
  }
}

const field = (text, control, hint = null) =>
  h("label", { class: "field" }, h("span", null, text), control, hint && h("small", null, hint));

const button = (text, tone, onClick, type = "button") => {
  const made = h("button", { type, class: tone }, text);
  if (onClick) made.addEventListener("click", onClick);
  return made;
};

const waitingLine = (text, left) =>
  h("p", { class: "waiting-line" }, h("i"), h("span", { role: "status" }, text), left);

function chooseAddress({ listener, addresses, port }) {
  const own = [...addresses].sort((a, b) => TAILSCALE.test(b) - TAILSCALE.test(a));
  const fixed = listener?.open && !LOOPBACK.test(listener.host) && !ANY.has(listener.host);
  return {
    host: fixed ? listener.host : (own[0] ?? ""),
    port: listener?.port ?? port,
    choices: fixed ? [listener.host] : own,
  };
}

function addressPicker({ listener, addresses, port }) {
  const start = chooseAddress({ listener, addresses, port });
  const host = h("input", { type: "text", required: true, maxlength: 255, "data-first": true });
  const number = h("input", { type: "number", required: true, min: 1, max: 65535 });
  host.value = start.host;
  number.value = String(start.port);
  const chips = start.choices.map((address) => {
    const chip = button(
      `${address} · ${TAILSCALE.test(address) ? "Tailscale" : "this network"}`,
      "chip",
      () => {
        host.value = address;
        mark();
      },
    );
    chip.dataset.address = address;
    return chip;
  });
  const mark = () =>
    chips.forEach((chip) =>
      chip.setAttribute("aria-pressed", String(chip.dataset.address === host.value.trim())),
    );
  host.addEventListener("input", mark);
  mark();
  return {
    nodes: [
      chips.length > 0 && h("div", { class: "chips" }, chips),
      h("div", { class: "field-pair" }, field("Address", host), field("Port", number)),
    ].filter(Boolean),
    value: () => ({ host: host.value.trim(), port: Number(number.value) }),
  };
}

function picker(label, options, initial, changed = () => null) {
  let chosen = initial;
  const made = options.map(([value, text]) => {
    const choice = button(text, null, () => {
      chosen = value;
      mark();
      changed(value);
    });
    choice.dataset.value = value;
    return choice;
  });
  const mark = () =>
    made.forEach((choice) =>
      choice.setAttribute("aria-pressed", String(choice.dataset.value === chosen)),
    );
  mark();
  return {
    element: h("div", { class: "segmented", role: "group", "aria-label": label }, made),
    value: () => chosen,
  };
}

const ACCESS_CHOICES = [
  ["read", "View only"],
  ["control", "Full control"],
];

const MAY = {
  read: (name) => `${name} may see this machine’s memory and workloads. It can change nothing.`,
  control: (name) => `${name} may see this machine, and start, stop and evict workloads on it.`,
};

const face = (name, note) =>
  h(
    "span",
    { class: "duo-face" },
    glyph(machineKind(name)),
    h("strong", null, name),
    note && h("span", { class: "soft" }, note),
  );

export function duo(here, there, state = "both") {
  return h(
    "div",
    { class: "duo", "data-state": state },
    face(here, null),
    h(
      "span",
      { class: "duo-link", "aria-label": state === "in" ? "is seen by" : "sees" },
      h("i"),
      h("i"),
    ),
    face(there, null),
  );
}

export function pairing({ begin, open, notify, changed, links: current }) {
  const call = (...asked) => begin()(...asked);
  const dialog = $("pairing");
  const body = $("pairing-body");
  let turn = 0;
  let withdraw = false;
  let asked = 0;

  const live = (mine) => mine === turn && dialog.open;

  function show(title, steps, step, ...children) {
    turn += 1;
    $("pairing-title").textContent = title;
    $("pairing-steps").replaceChildren(
      ...steps.map((name, index) =>
        h(
          "li",
          {
            "data-state": index < step ? "done" : index === step ? "now" : "next",
            "aria-current": index === step ? "step" : null,
          },
          h("span", null, name),
        ),
      ),
    );
    body.replaceChildren(...children.filter(Boolean));
    if (!dialog.open) dialog.showModal();
    (body.querySelector("[data-first]") ?? $("pairing-title")).focus();
    return turn;
  }

  function countdown(mine, element, seconds, ended) {
    const until = performance.now() + 1000 * seconds;
    const tick = () => {
      if (!live(mine)) return;
      const left = (until - performance.now()) / 1000;
      element.textContent = left > 0 ? `${duration(left)} left` : "Expired";
      if (left <= 0) ended();
      else setTimeout(tick, 500);
    };
    tick();
  }

  async function repeat(mine, look) {
    while (live(mine)) {
      const done = await look().catch(() => false);
      if (done) return;
      await new Promise((resolve) => setTimeout(resolve, POLL_MS));
    }
  }

  async function submit(form, work) {
    const send = form.querySelector("[type=submit]");
    const error = form.querySelector("[role=alert]");
    const mine = turn;
    error.textContent = "";
    send.disabled = true;
    form.classList.add("sending");
    try {
      await work(mine);
    } catch (failure) {
      if (live(mine)) {
        error.textContent = failure.message.replace(/^./, (first) => first.toUpperCase());
      }
    }
    send.disabled = false;
    form.classList.remove("sending");
  }

  const ADD = ["Invitation", "Approval", "Linked"];
  const SHARE = ["Address", "Invitation", "Approval"];

  function shareBack(links) {
    const may = links.may_share !== false;
    const listening = links.listener?.open;
    const tick = h("input", { type: "checkbox" });
    tick.checked = may;
    tick.disabled = !may;
    const sentence = h("p", { class: "soft", "aria-live": "polite" }, MAY.read("It"));
    const access = picker("Access for that machine", ACCESS_CHOICES, "read", (value) => {
      sentence.textContent = MAY[value]("It");
    });
    const address = may && !listening ? addressPicker(links) : null;
    const detail = h(
      "div",
      { class: "share-detail" },
      access.element,
      sentence,
      address && h("p", { class: "soft" }, "Where it can reach this machine:"),
      address?.nodes,
    );
    detail.hidden = !may;
    tick.addEventListener("change", () => (detail.hidden = !tick.checked));
    return {
      element: h(
        "fieldset",
        { class: "share-back" },
        h("legend", null, "Both ways"),
        h(
          "label",
          { class: "toggle" },
          tick,
          h("span", null, "Let that machine see this one too"),
        ),
        !may &&
          h(
            "p",
            { class: "soft" },
            "Needs a token here first: run ballast service install --create-tokens.",
          ),
        detail,
      ),
      value() {
        if (!tick.checked) return { share_back: null };
        return { share_back: access.value(), ...(address && { address: address.value() }) };
      },
    };
  }

  const NOT_SENT = {
    linked: "is already linked with it",
    conflict: "already has another suggestion about it",
    full: "has too many open suggestions",
    not_two_way: "is not linked both ways with this machine",
    needs_update: "needs ballastd 0.5.3",
  };

  const SETTING_UP = (name) => `Setting up the way back. If ${name} asks, accept it there.`;

  const BACK = {
    done: (name) => `${name} can see this machine too.`,
    none: (name) => `${name} did not accept the way back.`,
    pending: (name) => `${name} was asked to see this machine. Approve it on ${name}.`,
    needs_update: (name) => `${name} needs ballastd 0.5.3 before it can see this machine.`,
  };

  async function backState(fingerprint) {
    const found = await call("GET", "links").catch(() => null);
    return found?.targets?.find((item) => item.fingerprint === fingerprint)?.offer;
  }

  function add(target = null, suggested = null) {
    const text = h("textarea", {
      id: "invitation",
      rows: 4,
      required: true,
      spellcheck: "false",
      autocomplete: "off",
      placeholder: `${PREFIX}…`,
      "data-first": true,
    });
    const name = h("input", { type: "text", maxlength: 80, required: true, autocomplete: "off" });
    if (target) name.value = target.name;
    else if (suggested) name.value = suggested;
    const links = current?.();
    const back = Array.isArray(links?.proposals) ? shareBack(links) : null;
    const preview = h("div", { class: "preview", "aria-live": "polite" });
    const another = (found) => target != null && found.fingerprint !== target.fingerprint;
    text.addEventListener("input", () => {
      const found = readInvitation(text.value);
      if (found?.name && !name.value) name.value = found.name;
      preview.replaceChildren(
        ...(found
          ? [
              another(found) &&
                h(
                  "p",
                  { class: "field-error" },
                  `This key is not the one ${target.name} had. It is another machine, or ballastd was set up again there. It is added as a new machine; remove the old entry afterwards.`,
                ),
              h(
                "p",
                { class: "good" },
                icon("tick"),
                `Invitation from ${found.name || "a machine"} at ${found.host}, port ${found.port}`,
              ),
              keyView(found.fingerprint, "Key of that machine, checked when you connect"),
            ].filter(Boolean)
          : text.value.trim()
            ? [h("p", { class: "soft" }, "This is not a whole invitation yet.")]
            : []),
      );
    });
    const form = h(
      "form",
      { class: "wizard", autocomplete: "off" },
      h(
        "ol",
        { class: "how" },
        h(
          "li",
          null,
          "Install ballastd on the other computer. In its tray, choose Open dashboard.",
        ),
        h(
          "li",
          null,
          "There, open Settings, Machines, and choose ",
          h("strong", null, "Share this machine"),
          ".",
        ),
        h("li", null, "Copy the invitation and paste it here within 5 minutes."),
      ),
      field("Invitation", text),
      preview,
      field("Name in this dashboard", name),
      back?.element,
      h(
        "details",
        null,
        h("summary", null, "No screen on that computer?"),
        h("p", { class: "soft" }, "Run these there. The second prints the invitation:"),
        h(
          "pre",
          null,
          "ballast link listen ADDRESS 7435\nballast service stop && ballast service start\nballast link invite",
        ),
        h(
          "p",
          { class: "soft" },
          "Approve with: ballast link pending, then ballast link approve KEY --control",
        ),
      ),
      h("p", { role: "alert", class: "field-error" }),
      h(
        "div",
        { class: "dialog-actions" },
        button("Cancel", null, () => dialog.close()),
        button(target ? "Pair again" : "Connect", "primary", null, "submit"),
      ),
    );
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      submit(form, async (mine) => {
        const way = back?.value();
        const made = await call("POST", "links/targets", {
          invitation: text.value,
          name: name.value,
          replace: target != null && !another(readInvitation(text.value) ?? {}),
          ...way,
        });
        if (live(mine)) waitForApproval(made, name.value.trim(), way?.share_back);
      });
    });
    show(target ? `Pair ${target.name} again` : "Add a machine", ADD, 0, form);
  }

  function waitForApproval(made, name, offered = null) {
    const left = h("span", { class: "pill quiet" });
    const note = h("p", { class: "soft", role: "status" });
    const again = { name, fingerprint: made.fingerprint };
    const ended = (title, todo) =>
      show(
        title,
        ADD,
        1,
        linkPicture("broken"),
        h("p", null, todo),
        h(
          "div",
          { class: "dialog-actions" },
          button("Close", null, () => dialog.close()),
          button("Try again", "primary", () => add(again)),
        ),
      );
    const mine = show(
      "Approve it on the other computer",
      ADD,
      1,
      linkPicture("waiting"),
      h(
        "p",
        null,
        `Now approve this dashboard on ${name}: in its tray menu, or in its dashboard under Settings, Machines.`,
      ),
      keyView(made.dashboard_fingerprint, `${name} must show exactly this key`),
      waitingLine("Waiting for approval", left),
      note,
      h(
        "div",
        { class: "dialog-actions" },
        button("Continue in the background", null, () => dialog.close()),
      ),
    );
    countdown(mine, left, made.expires_in_s, () =>
      ended(
        "The approval did not come in time",
        `The request was refused on ${name}, or nobody answered it within 5 minutes. Create a new invitation there and try again.`,
      ),
    );
    repeat(mine, async () => {
      const failure = await call("GET", `environments/${made.fingerprint}/status`).then(
        () => null,
        (error) => error,
      );
      if (!live(mine)) return true;
      if (failure) {
        const { reason } = failure;
        const { title, todo } = trouble(reason, name);
        if (FINAL.has(reason)) ended(title, todo);
        else note.textContent = reason && reason !== "waiting" ? `${title}. ${todo}` : "";
        return FINAL.has(reason);
      }
      const { environments } = await call("GET", "environments");
      if (!live(mine)) return true;
      const found = environments.find((item) => item.id === made.fingerprint);
      const offer = offered ? await backState(made.fingerprint) : null;
      if (!live(mine)) return true;
      const way =
        BACK[offer] &&
        h(
          "p",
          { class: "centre soft", role: "status" },
          offer === "pending" ? SETTING_UP(name) : BACK[offer](name),
        );
      const linked = show(
        `${name} is linked`,
        ADD,
        3,
        linkPicture("linked"),
        h(
          "p",
          { class: "centre" },
          `${name} allows ${accessName(found?.access)} from this dashboard.`,
        ),
        way,
        h(
          "div",
          { class: "dialog-actions" },
          button("Done", null, () => dialog.close()),
          button(`Open ${name}`, "primary", () => {
            dialog.close();
            open(made.fingerprint);
          }),
        ),
      );
      if (offer === "pending") {
        repeat(linked, async () => {
          const found = await backState(made.fingerprint);
          if (!live(linked) || found === "pending" || !BACK[found]) return false;
          way.textContent = BACK[found](name);
          return true;
        });
      }
      return true;
    });
  }

  function needsToken(title, steps) {
    show(
      title,
      steps,
      0,
      linkPicture("broken"),
      h(
        "p",
        null,
        "This ballastd has no token, so any program on this computer could let others in. Run this here once. It makes two tokens, keeps them in a private file and restarts ballastd:",
      ),
      h("pre", null, "ballast service install --create-tokens"),
      h(
        "p",
        { class: "soft" },
        "Then open the dashboard from the tray. It signs you in, and you can share this machine.",
      ),
      h(
        "div",
        { class: "dialog-actions" },
        button("Close", "primary", () => dialog.close()),
      ),
    );
  }

  function share(links) {
    if (links.may_share === false) return needsToken("Set a token first", SHARE);
    const address = addressPicker(links);
    const form = h(
      "form",
      { class: "wizard", autocomplete: "off" },
      linkPicture(),
      h(
        "p",
        null,
        "Where can the other computer reach this one? A Tailscale address also works away from home.",
      ),
      address.nodes,
      h(
        "p",
        { class: "soft" },
        links.listener?.open
          ? `This machine already listens for links on ${links.listener.host}, port ${links.listener.port}.${
              LOOPBACK.test(links.listener.host)
                ? " Only this computer reaches that directly, so use the address of the proxy in front of it, for example of tailscale serve."
                : ""
            }`
          : "ballastd starts to listen there, encrypted. Nobody gets in without an invitation and your approval.",
      ),
      h("p", { role: "alert", class: "field-error" }),
      h(
        "div",
        { class: "dialog-actions" },
        button("Cancel", null, () => dialog.close()),
        button("Create invitation", "primary", null, "submit"),
      ),
    );
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      submit(form, async (mine) => {
        const mineAsked = ++asked;
        const made = await call("POST", "links/invitation", address.value());
        if (live(mine)) invite(made, links);
        else if (mineAsked === asked) await call("DELETE", "links/invitation");
      });
    });
    show("Share this machine", SHARE, 0, form);
  }

  function invite(made, links) {
    const text = h("textarea", {
      rows: 5,
      readonly: true,
      "aria-label": "Invitation",
      "data-first": true,
    });
    text.value = made.invitation;
    const left = h("span", { class: "pill quiet" });
    const copied = button("Copy invitation", "primary", async () => {
      copied.textContent = (await copy(text)) ? "Copied" : "Press Ctrl+C to copy";
      setTimeout(() => (copied.textContent = "Copy invitation"), 2500);
    });
    const mine = show(
      "Paste this on the other computer",
      SHARE,
      1,
      h(
        "p",
        null,
        "In the other dashboard, open Settings, Machines, choose ",
        h("strong", null, "Add a machine"),
        " and paste this. It works once. Send it only to yourself.",
      ),
      h("p", { class: "soft" }, "Keep this window open: closing it cancels the invitation."),
      h("div", { class: "invitation" }, text, copied),
      keyView(made.fingerprint, "Machine fingerprint (public)"),
      waitingLine("Waiting for the other dashboard", left),
      h(
        "div",
        { class: "dialog-actions" },
        button("Cancel", null, () => dialog.close()),
      ),
    );
    withdraw = true;
    const before = new Set(links.dashboards.map((item) => item.fingerprint));
    countdown(mine, left, made.expires_in_s, () => {
      withdraw = false;
      show(
        "The invitation has expired",
        SHARE,
        1,
        linkPicture("broken"),
        h("p", null, "Nobody used it within 5 minutes, so it no longer works."),
        h(
          "div",
          { class: "dialog-actions" },
          button("Close", null, () => dialog.close()),
          button("New invitation", "primary", () =>
            call("GET", "links").then(share, () => dialog.close()),
          ),
        ),
      );
    });
    repeat(mine, async () => {
      const { dashboards } = await call("GET", "links");
      const found = dashboards.find((item) => !item.access && !before.has(item.fingerprint));
      if (!found) return false;
      withdraw = false;
      if (live(mine)) review(found);
      return true;
    });
  }

  function review(request) {
    show("Is this your dashboard?", SHARE, 2, linkPicture("waiting"), requestCard(request));
  }

  async function answer(action, fingerprint) {
    const allowed = { "allow-read": "read", "allow-control": "control" }[action];
    const path = `links/dashboards/${fingerprint}`;
    if (!allowed) {
      await call("POST", `${path}/refuse`);
      dialog.close();
      notify("ok", "Refused. That dashboard cannot see this machine.");
      return;
    }
    await call("POST", `${path}/approve`, { access: allowed });
    show(
      "Linked",
      SHARE,
      3,
      linkPicture("linked"),
      h(
        "p",
        { class: "centre" },
        `That dashboard now has ${accessName(allowed)} of this machine. You can change or revoke it at any time under Settings, Machines.`,
      ),
      h(
        "div",
        { class: "dialog-actions" },
        button("Done", "primary", () => dialog.close()),
      ),
    );
  }

  const done = (title, state, ...lines) =>
    show(
      title,
      [],
      0,
      linkPicture(state),
      ...lines.map((line) => h("p", { class: "centre" }, line)),
      h(
        "div",
        { class: "dialog-actions" },
        button("Done", "primary", () => dialog.close()),
      ),
    );

  const actions = (...buttons) =>
    h(
      "div",
      { class: "dialog-actions" },
      button("Cancel", null, () => dialog.close()),
      ...buttons,
    );

  function twoWay(target, links) {
    const { fingerprint, name } = target;
    if (links.may_share === false) return needsToken("Set a token first", []);
    const here = links.name || "This machine";
    const initial = target.access === "control" ? "control" : "read";
    const sentence = h("p", { class: "may", "aria-live": "polite" }, MAY[initial](name));
    const allow = (value) => `Let ${name} ${value === "control" ? "control" : "see"} this machine`;
    const send = button(allow(initial), "primary", null, "submit");
    const access = picker(`Access for ${name}`, ACCESS_CHOICES, initial, (value) => {
      sentence.textContent = MAY[value](name);
      send.textContent = allow(value);
    });
    const address = links.listener?.open ? null : addressPicker(links);
    const form = h(
      "form",
      { class: "wizard", autocomplete: "off" },
      duo(here, name),
      access.element,
      sentence,
      address && h("p", { class: "soft" }, `Where ${name} can reach this machine:`),
      address?.nodes,
      h("p", { role: "alert", class: "field-error" }),
      actions(send),
    );
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      submit(form, async (mine) => {
        const { state } = await call("POST", `links/targets/${fingerprint}/share-back`, {
          access: access.value(),
          ...(address && { address: address.value() }),
        });
        if (!live(mine)) return;
        if (state === "done") done("Linked both ways", "linked", BACK.done(name));
        else if (state === "needs_update") {
          done(`${name} needs an update`, "broken", BACK.needs_update(name));
        } else done(`Now accept it on ${name}`, "waiting", BACK.pending(name));
      });
    });
    show("Make it two-way", [], 0, form);
  }

  function seeToo(name, here) {
    show(
      `See ${name} too`,
      [],
      0,
      duo(here || "This machine", name, "in"),
      h("p", { class: "centre" }, `${name} can see this machine. You cannot see it yet.`),
      h(
        "ol",
        { class: "how" },
        h(
          "li",
          null,
          `On ${name}, open Settings, Machines and choose `,
          h("strong", null, "Make it two-way"),
          ".",
        ),
        h("li", null, "Or create an invitation there and paste it here."),
      ),
      h(
        "div",
        { class: "dialog-actions" },
        button("Close", null, () => dialog.close()),
        button("Paste an invitation", "primary", () => add(null, name)),
      ),
    );
  }

  function fleet(pairs) {
    const rows = pairs.map((pair) => {
      const tick = h("input", { type: "checkbox" });
      tick.checked = true;
      return {
        pair,
        tick,
        element: h(
          "li",
          null,
          h("label", null, tick, duo(pair.a_name, pair.b_name, "maybe")),
        ),
      };
    });
    const form = h(
      "form",
      { class: "wizard", autocomplete: "off" },
      h("p", null, "Suggest that these machines see each other."),
      h(
        "ul",
        { class: "pairs" },
        rows.map(({ element }) => element),
      ),
      h(
        "p",
        { class: "soft" },
        "Each machine still has to approve, on its own screen. Nothing is linked until both do.",
      ),
      h("p", { role: "alert", class: "field-error" }),
      actions(button("Suggest these links", "primary", null, "submit")),
    );
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      submit(form, async (mine) => {
        const chosen = rows.filter(({ tick }) => tick.checked);
        if (!chosen.length) throw new Error("Choose at least one pair.");
        const outcomes = [];
        const ask = begin();
        for (const { pair } of chosen) {
          if (!live(mine)) return;
          const names = { [pair.a]: pair.a_name, [pair.b]: pair.b_name };
          const found = await ask("POST", "links/introductions", { a: pair.a, b: pair.b }).catch(
            (error) => ({ failed: [], error }),
          );
          const failed = found.error
            ? [`${pair.a_name} and ${pair.b_name}: ${found.error.message}`]
            : found.failed.map(({ fingerprint, reason }) => {
                const name = names[fingerprint] ?? "A machine";
                return `${name}: ${NOT_SENT[reason] ?? trouble(reason, name).state}`;
              });
          outcomes.push({ pair, failed });
        }
        if (!live(mine)) return;
        show(
          "Now approve on each machine",
          [],
          0,
          h(
            "ul",
            { class: "pairs" },
            outcomes.map(({ pair, failed }) =>
              h(
                "li",
                null,
                duo(pair.a_name, pair.b_name, failed.length ? "maybe" : "both"),
                failed.length
                  ? failed.map((text) => h("p", { class: "field-error" }, text))
                  : h(
                      "p",
                      { class: "good" },
                      `Suggested. Approve on ${pair.a_name} and on ${pair.b_name}.`,
                    ),
              ),
            ),
          ),
          h(
            "div",
            { class: "dialog-actions" },
            button("Done", "primary", () => dialog.close()),
          ),
        );
      });
    });
    show("Connect the whole fleet", [], 0, form);
  }

  body.addEventListener("click", (event) => {
    const { machine: action, id } = event.target.closest("[data-machine]")?.dataset ?? {};
    if (!action) return;
    answer(action, id).catch((error) =>
      body.append(h("p", { role: "alert", class: "field-error" }, error.message)),
    );
  });
  dialog.addEventListener("close", () => {
    turn += 1;
    body.replaceChildren();
    if (withdraw) call("DELETE", "links/invitation").catch(() => null);
    withdraw = false;
    changed();
  });
  $("pairing-close").addEventListener("click", () => dialog.close());

  return {
    add,
    share,
    review,
    twoWay,
    seeToo,
    fleet,
    close: () => dialog.open && dialog.close(),
  };
}
