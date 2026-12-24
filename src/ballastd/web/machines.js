import { icon } from "./charts.js";
import { duration, h, svg } from "./dom.js";

const START_THERE = (name) =>
  `On ${name}, open the ballastd tray and choose Start, or run: ballast service start`;

const TROUBLE = {
  not_running: (name) => ({
    state: "Not running",
    title: `ballastd isn't running on ${name}`,
    todo: START_THERE(name),
  }),
  unreachable: (name, address) => ({
    state: "Can't be reached",
    title: `Can't reach ${name}${address ? ` at ${address}` : ""}`,
    todo: "Check that it is switched on, on the same network or VPN, and that its firewall lets the link port in.",
  }),
  slow: (name) => ({
    state: "Too slow",
    title: `${name} did not answer in time`,
    todo: "It may be busy or on a poor connection. This page keeps trying.",
  }),
  refused: (name) => ({
    state: "Access revoked",
    title: `${name} no longer lets this dashboard in`,
    todo: `Its approval was revoked or has expired. Pair again with a new invitation from ${name}.`,
    pair: true,
  }),
  changed: (name) => ({
    state: "Identity changed",
    title: `Another ballastd answers where ${name} was`,
    todo: "It was set up again, or its address now belongs to another machine. Pair again only if you know why.",
    pair: true,
  }),
  waiting: (name) => ({
    state: "Waiting for approval",
    title: `${name} hasn't approved this dashboard yet`,
    todo: `Approve it on ${name}: in its tray menu, or in its dashboard under Settings, Machines.`,
  }),
  failed: (name) => ({
    state: "Link broken",
    title: `The link to ${name} does not work`,
    todo: "Pair again. If that does not help, look at the log of ballastd on this machine.",
    pair: true,
  }),
};

const NO_ANSWER = (name) => ({
  state: "Offline",
  title: `${name} does not answer`,
  todo: "This page keeps trying.",
});

export const trouble = (reason, name, address = null) =>
  (TROUBLE[reason] ?? NO_ANSWER)(name, address);

export const readableKey = (key) => key.match(/.{4}/g) ?? [];

export function keyView(key, title) {
  return h(
    "figure",
    { class: "key" },
    h("figcaption", null, icon("key"), title),
    h(
      "code",
      { "aria-label": key },
      readableKey(key).map((group) => h("span", null, group)),
    ),
  );
}

export function linkPicture(state = "idle") {
  const box = (x, name) =>
    svg(
      "g",
      { class: "pic-machine", transform: `translate(${x} 14)`, "data-side": name },
      svg("rect", { width: 58, height: 38, rx: 6 }),
      svg("path", { d: "M20 48H38M29 38V48" }),
      svg("circle", { cx: 29, cy: 19, r: 5 }),
    );
  return svg(
    "svg",
    { class: "pic", viewBox: "0 0 240 70", "aria-hidden": "true", "data-state": state },
    box(6, "here"),
    box(176, "there"),
    svg("path", { class: "pic-link", d: "M72 33H168" }),
    svg("path", { class: "pic-flow", d: "M72 33H168" }),
    svg("path", { class: "pic-tick", d: "M112 33L118 40L130 26" }),
  );
}

export const act = (action, id, text, { tone = null, name = null } = {}) =>
  h(
    "button",
    {
      type: "button",
      class: tone,
      "data-key": `${action}:${id}`,
      "data-machine": action,
      "data-id": id,
      "aria-label": name ? `${text}: ${name}` : null,
    },
    h("span", null, text),
  );

export function requestCard({ fingerprint, name, expires_in_s: left }) {
  const who = name || "A dashboard";
  return h(
    "article",
    { class: "request", "data-key": `request:${fingerprint}` },
    h(
      "header",
      null,
      h("span", { class: "request-dot", "aria-hidden": "true" }),
      h("h4", null, `${who} asks to see this machine`),
      h("span", { class: "pill quiet" }, `${duration(left)} left`),
    ),
    h(
      "p",
      { class: "soft" },
      "Allow it only if that dashboard shows exactly this key. A name proves nothing: anybody can choose any.",
    ),
    keyView(fingerprint, "Key of the dashboard"),
    h(
      "div",
      { class: "actions" },
      act("refuse", fingerprint, "Refuse", { tone: "danger", name: who }),
      act("allow-read", fingerprint, "Allow viewing", { name: who }),
      act("allow-control", fingerprint, "Allow full control", { tone: "primary", name: who }),
    ),
  );
}

const cell = (title, ...children) => h("td", { "data-label": title }, ...children);

const status = (tone, text) => h("span", { class: "link-state", "data-tone": tone }, text);

function targetRow(target) {
  const { fingerprint: id, name, address } = target;
  const wrong = target.trouble ? trouble(target.trouble, name, address) : null;
  const waiting = target.trouble === "waiting";
  return h(
    "tr",
    { "data-key": id },
    cell("Machine", h("strong", null, name), h("div", { class: "soft id" }, address)),
    cell(
      "Status",
      wrong
        ? status(waiting ? "waiting" : "bad", wrong.state)
        : target.known
          ? status("good", "Online")
          : status("waiting", "Checking"),
      wrong &&
        h("p", { class: "todo" }, h("strong", null, wrong.title), h("span", null, wrong.todo)),
    ),
    cell(
      "Access",
      waiting ? "None yet" : target.access === "control" ? "Full control" : "View only",
    ),
    cell(
      "Actions",
      h(
        "div",
        { class: "actions" },
        act("pair-again", id, "Pair again", { tone: wrong?.pair ? "primary" : null, name }),
        act("disconnect", id, "Remove", { tone: "danger", name }),
      ),
    ),
  );
}

function dashboardRow({ fingerprint: id, name, access, seen_s: seen }) {
  const who = name || `Dashboard ${id.slice(0, 8)}`;
  return h(
    "tr",
    { "data-key": id },
    cell(
      "Dashboard",
      h("strong", null, who),
      h("div", { class: "soft id" }, `${id.slice(0, 16)}…`),
    ),
    cell(
      "Status",
      seen == null
        ? status("idle", "Not seen since the last start")
        : status(
            seen < 30 ? "good" : "idle",
            seen < 30 ? "Watching now" : `Seen ${duration(seen)} ago`,
          ),
    ),
    cell("Access", access === "control" ? "Full control" : "View only"),
    cell(
      "Actions",
      h(
        "div",
        { class: "actions" },
        access === "control"
          ? act("allow-read", id, "Limit to viewing", { name: who })
          : act("allow-control", id, "Allow full control", { name: who }),
        act("revoke", id, "Revoke", { tone: "danger", name: who }),
      ),
    ),
  );
}

function table(key, title, note, head, rows) {
  return h(
    "section",
    { class: "link-table", "data-key": key },
    h("h4", null, title),
    h("p", { class: "soft" }, note),
    h(
      "table",
      { class: "stacks" },
      h(
        "thead",
        null,
        h(
          "tr",
          null,
          [...head].map((name) => h("th", { scope: "col" }, name)),
        ),
      ),
      h("tbody", null, rows),
    ),
  );
}

const choice = (action, name, title, text) =>
  h(
    "button",
    { type: "button", class: "choice", "data-machine": action, "data-key": action },
    icon(name),
    h("strong", null, title),
    h("span", { class: "soft" }, text),
  );

const CHOICES = () =>
  h(
    "div",
    { class: "choices", "data-key": "choices" },
    choice(
      "add",
      "add",
      "Add a machine",
      "Show another computer that runs ballastd here, next to this one.",
    ),
    choice(
      "share",
      "share",
      "Share this machine",
      "Create an invitation, so that a dashboard elsewhere can show this computer.",
    ),
  );

const OFF = {
  read: [
    "Linking needs full control",
    "Your token only lets you view. Unlock full control below to add or approve machines.",
  ],
  missing_extra: [
    "Linking is not installed",
    "This ballastd was installed without the extra “links”. The setup guide on GitHub shows how to add it.",
  ],
  off: [
    "Linking is switched off",
    "ballastd.toml says links = false under [api]. Remove it and restart ballastd.",
  ],
  unavailable: [
    "Linking is not available here",
    "The log of ballastd on this machine says why. The demo never links.",
  ],
};

export function machinesSection(links, access) {
  if (access !== "control" || (links && !links.enabled)) {
    const [title, text] = OFF[access !== "control" ? "read" : links.reason] ?? OFF.unavailable;
    return [
      h(
        "div",
        { class: "blank", "data-key": "off" },
        h("h4", null, title),
        h("p", { class: "soft" }, text),
      ),
    ];
  }
  if (!links)
    return [h("p", { class: "soft", "data-key": "wait" }, "Looking for linked machines…")];
  const { targets } = links;
  const pending = links.dashboards.filter((item) => !item.access);
  const allowed = links.dashboards.filter((item) => item.access);
  const empty = !targets.length && !links.dashboards.length;
  return [
    ...pending.map(requestCard),
    empty &&
      h(
        "div",
        { class: "blank", "data-key": "blank" },
        linkPicture(),
        h("h4", null, "One dashboard for all your machines"),
        h(
          "p",
          { class: "soft" },
          "Link the computers that run ballastd to see and manage them together. They talk to each other directly, encrypted, without an account. Each one decides who may see it.",
        ),
      ),
    targets.length > 0 &&
      table(
        "targets",
        "Shown in this dashboard",
        "Machines that this one may ask.",
        ["Machine", "Status", "Access", "Actions"],
        targets.map(targetRow),
      ),
    allowed.length > 0 &&
      table(
        "dashboards",
        "Can see this machine",
        `Dashboards that ${links.name || "this machine"} lets in. Revoking takes effect at once.`,
        ["Dashboard", "Status", "Access", "Actions"],
        allowed.map(dashboardRow),
      ),
    CHOICES(),
  ].filter(Boolean);
}

export const accessName = (access) => (access === "control" ? "full control" : "viewing");
