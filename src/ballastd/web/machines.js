import { icon } from "./charts.js";
import { glyph, machineKind } from "./environments.js";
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
    todo: "Check that it is switched on, on the same network or VPN, and that its firewall and the access rules of the VPN let this machine in on the link port.",
  }),
  one_way: (name, address) => ({
    state: "Blocked from here",
    title: `${name} asks this machine for figures, but can't be reached from here${address ? ` at ${address}` : ""}`,
    todo: `It did so in the last minutes, so something probably blocks connections that start here: look at its firewall and at the access rules of the VPN (Tailscale calls them access controls). Its address may also have changed.`,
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

const UNBOUND = {
  address_unavailable: ({ host }) =>
    `This machine does not have the address ${host} now, for example because a VPN is not up yet.`,
  port_in_use: ({ port }) => `Another program holds port ${port}. Close that program.`,
  not_permitted: ({ port }) =>
    `This machine may not use port ${port}, or the system has reserved it.`,
  failed: () => "The log of ballastd on this machine says why.",
};

function unheard(listener) {
  if (listener?.state !== "retrying") return null;
  const why = (UNBOUND[listener.reason] ?? UNBOUND.failed)(listener);
  return h(
    "div",
    { class: "blank", "data-key": "unheard" },
    h("h4", null, "No other machine can connect here"),
    h("p", { class: "soft", role: "status" }, `${why} ballastd keeps trying.`),
    listener.errno_name && h("p", { class: "soft id" }, listener.errno_name),
  );
}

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

const cell = (title, ...children) => h("td", { "data-label": title, role: "cell" }, ...children);

const status = (tone, text) => h("span", { class: "link-state", "data-tone": tone }, text);

const OFFERS = {
  pending: (name) => `${name} still has to accept the way back.`,
  needs_update: (name) => `${name} needs ballastd 0.5.3 to see this machine.`,
};

const way = (both) =>
  h("span", { class: "tag" }, both ? "⇄ Two-way" : "→ One-way: you see it");

function targetRow(target) {
  const { fingerprint: id, name, address } = target;
  const wrong = target.trouble ? trouble(target.trouble, name, address) : null;
  const waiting = target.trouble === "waiting";
  const known = "two_way" in target;
  const offer = target.two_way ? null : OFFERS[target.offer]?.(name);
  return h(
    "tr",
    { "data-key": id, role: "row" },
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
      known && !waiting && h("p", { class: "soft" }, way(target.two_way)),
      offer && h("p", { class: "soft" }, offer),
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
        known &&
          !target.two_way &&
          !waiting &&
          target.offer !== "pending" &&
          act("two-way", id, "Make it two-way", { name }),
        act("pair-again", id, "Pair again", { tone: wrong?.pair ? "primary" : null, name }),
        act(known ? "unlink" : "disconnect", id, known ? "Unlink" : "Remove", {
          tone: "danger",
          name,
        }),
      ),
    ),
  );
}

function dashboardRow({ fingerprint: id, name, access, seen_s: seen, introduced_by: by }) {
  const who = name || `Dashboard ${id.slice(0, 8)}`;
  return h(
    "tr",
    { "data-key": id, role: "row" },
    cell(
      "Dashboard",
      h("strong", null, who),
      h("div", { class: "soft id" }, `${id.slice(0, 16)}…`),
      by && h("div", { class: "soft" }, `Introduced by ${by}`),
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
      { class: "stacks", role: "table" },
      h(
        "thead",
        { role: "rowgroup" },
        h(
          "tr",
          { role: "row" },
          [...head].map((name) => h("th", { scope: "col", role: "columnheader" }, name)),
        ),
      ),
      h("tbody", { role: "rowgroup" }, rows),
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

const CHOICES = (pairs) =>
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
    choice(
      "open-map",
      "optimise",
      "Open the map",
      "Every machine, who sees whom, and how they reach each other.",
    ),
    pairs > 0 &&
      choice(
        "fleet",
        "renew",
        "Connect the whole fleet",
        "Suggest that your machines see each other too. Each still has to approve.",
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
  const own = links.listener?.fingerprint;
  const pending = links.dashboards.filter((item) => !item.access);
  const allowed = links.dashboards.filter((item) => item.access);
  const empty = !targets.length && !links.dashboards.length;
  return [
    unheard(links.listener),
    ...(links.proposals ?? []).map((proposal) => proposalCard(proposal, links.name, own)),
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
    own &&
      h("div", { class: "own-key", "data-key": "own" }, keyView(own, "Machine fingerprint (public)")),
    CHOICES(links.introducible?.length ?? 0),
  ].filter(Boolean);
}

export const accessName = (access) => (access === "control" ? "full control" : "viewing");

const end = (name, label = name) =>
  h("span", null, glyph(machineKind(name)), h("strong", null, label));

const hop = (here, name) =>
  h(
    "p",
    { class: "hop", "data-key": "hop" },
    end(here, "This device"),
    h("i", { "aria-hidden": "true" }),
    end(name),
  );

const roughly = (seconds) => {
  if (seconds >= 5400) return `${Math.round(seconds / 3600)} h left`;
  return seconds >= 90 ? `${Math.round(seconds / 60)} min left` : `${duration(seconds)} left`;
};

export function proposalCard(proposal, here, own = null) {
  const { id, kind, from_name: from, name, access, expires_in_s: left, state } = proposal;
  const offer = kind === "offer";
  const title = offer ? `${from} lets this machine see it` : `${from} suggests linking ${name}`;
  const button = (action, text, tone = null, value = null) => {
    const made = act(action, id, text, { tone, name });
    if (value) {
      made.setAttribute("data-value", value);
      made.setAttribute("data-key", `${action}:${id}:${value}`);
    }
    return made;
  };
  const approved = state === "approved";
  return h(
    "article",
    { class: "proposal", "data-key": `proposal:${id}`, "data-state": state },
    h(
      "header",
      null,
      h("span", { class: "request-dot", "aria-hidden": "true" }),
      h("h4", null, title),
      h("span", { class: "pill quiet" }, roughly(left)),
    ),
    hop(here ?? "", name),
    keyView(proposal.fingerprint, `${name} must show this as its own key`),
    own && keyView(own, `Key of this device, to compare on ${name}`),
    !approved &&
      h(
        "p",
        { class: "soft" },
        offer
          ? `You get to ${access === "control" ? "control" : "view"} ${name}. Adding it gives nobody access to this device.`
          : `Nothing is trusted until you approve. What may ${name} do on this device?`,
      ),
    approved &&
      h(
        "p",
        { class: "waiting-line" },
        h("i"),
        h(
          "span",
          { role: "status" },
          offer
            ? `Adding ${name}. If this takes over a minute, open the All tab on ${name}.`
            : `You approved. ${name} still has to approve too.`,
        ),
      ),
    h(
      "div",
      { class: "actions" },
      button("proposal-refuse", approved ? "Withdraw" : "Refuse", "danger"),
      !approved &&
        offer &&
        button("proposal-approve", `Add ${name}`, "primary"),
      !approved && !offer && button("proposal-approve", "Allow viewing", null, "read"),
      !approved && !offer && button("proposal-approve", "Allow full control", "primary", "control"),
    ),
  );
}

export function fleetActions({ confirm, links, label }) {
  const proposalName = (id) => links()?.proposals?.find((item) => item.id === id)?.name ?? "it";
  return {
    async "proposal-approve"(call, id, access) {
      const name = proposalName(id);
      await call(
        "POST",
        `links/proposals/${encodeURIComponent(id)}/approve`,
        access ? { access } : {},
      );
      return `Approved ${name}.`;
    },

    async "proposal-refuse"(call, id) {
      const name = proposalName(id);
      await call("POST", `links/proposals/${encodeURIComponent(id)}/refuse`);
      return `Refused the link with ${name}.`;
    },

    async prefer(call, id, preference) {
      await call("POST", "links/preferences", { machine: id, preference });
      return null;
    },

    async unlink(call, id) {
      const name = label(id);
      const introduced = (links()?.dashboards ?? []).filter((item) => item.introduced_by === name);
      const agreed = await confirm({
        environment: "local",
        title: `Unlink ${name}?`,
        text: `Both directions end: this machine no longer sees ${name}, and ${name} no longer sees this one. Nothing stops running.`,
        groups: [
          {
            tone: "keep",
            heading: "Links it introduced, which stay",
            items: introduced.map((item) => ({ name: item.name })),
          },
        ],
        action: "Unlink",
      });
      if (!agreed) return null;
      const { told, untied = 0 } = await call("DELETE", `links/machines/${id}`);
      if (told === false && untied > 0) {
        return `Unlinked, but ${name} could not be told. If it was paired by hand it may still have access: check "Can see this machine" and revoke its key.`;
      }
      return told === false
        ? `Unlinked. ${name} could not be told, so it may still list this machine, but it can no longer get in.`
        : `Unlinked ${name}.`;
    },
  };
}
