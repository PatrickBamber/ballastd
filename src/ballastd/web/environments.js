import { icon, ring } from "./charts.js";
import { act, linkPicture, trouble } from "./machines.js";
import { duration, gib, gibAvailable, h, patch, svg } from "./dom.js";

export function label(environments, id) {
  const entry = environments.find((item) => item.id === id);
  if (!entry) return id;
  const duplicate = environments.some((item) => item.id !== id && item.name === entry.name);
  return duplicate ? `${entry.name} · ${id.slice(0, 8)}` : entry.name;
}

const LOW = 0.1;

const GLYPHS = {
  server: ["M4 4h16v6H4zM4 14h16v6H4z", "M7 7h.01M7 17h.01M11 7h6M11 17h6"],
  desktop: ["M3 4h18v12H3z", "M8.5 20h7M12 16v4"],
  laptop: ["M5 5h14v10H5z", "M2 19h20l-2.5-4h-15z"],
};

export const glyph = (kind) =>
  svg(
    "svg",
    { class: "glyph", viewBox: "0 0 24 24", "aria-hidden": "true" },
    (GLYPHS[kind] ?? GLYPHS.desktop).map((d) => svg("path", { d })),
  );

export function machineKind(name, system = "") {
  if (/book|laptop|\bair\b/i.test(name)) return "laptop";
  if (/spark|server|dgx|rack|\bbox\b|\bnas\b/i.test(name)) return "server";
  return /^linux/i.test(system) ? "server" : "desktop";
}

export const outdated = ({ status, failed } = {}) =>
  Boolean(failed || status?.sweep_stale || status?.last_sweep_error != null);

const signal = (snapshot) =>
  outdated(snapshot) ? "warning" : snapshot?.status ? "live" : "connecting";

export function stateOf(member, snapshot) {
  const given = member.id === "local" ? null : member.state;
  if (snapshot?.failed) {
    if (given === "waiting" || snapshot.reason === "waiting") return "waiting";
    return given === "online" || given === "reconnecting" ? "reconnecting" : "offline";
  }
  if (snapshot?.status) return outdated(snapshot) ? "stale" : "online";
  return given && given !== "unknown" ? given : "checking";
}

const WORDS = {
  online: "Online",
  reconnecting: "Reconnecting",
  offline: "Offline",
  waiting: "Waiting for approval",
  checking: "Checking",
  stale: "Stale",
  watching: "Watching now",
  away: "Not watching now",
};

export function stateWord(state, reason, name) {
  if (state === "offline" && reason) return trouble(reason, name).state;
  return WORDS[state] ?? WORDS.checking;
}

export const DIRECTIONS = {
  self: { short: "This device", sign: "" },
  both: { short: "Two-way", sign: "⇄", long: "You see it, and it sees you" },
  out: { short: "One-way", sign: "→", long: "You see it. It does not see you" },
  in: { short: "Sees you", sign: "←", long: "It sees this device. You do not see it" },
};

export const saysDirection = (item, form) =>
  item.theirs === "unknown" && form === "long"
    ? "You see it. Whether it sees you is not known"
    : DIRECTIONS[item.direction]?.[form];

export function directionOf(member, links) {
  if (member.id === "local") return "self";
  if (member.direction) return member.direction;
  return links?.targets?.find((item) => item.fingerprint === member.id)?.two_way ? "both" : "out";
}

export const ROUTES = {
  tailscale: "Tailscale",
  lan: "Local network",
  direct: "Direct",
  loopback: "This computer",
};

export const ROUTE_STATES = {
  in_use: "in use",
  standby: "standby",
  offline: "not reachable",
  unknown: "not tried yet",
};

export const latency = (ms) =>
  ms == null ? null : `${ms < 10 ? ms.toFixed(1) : Math.round(ms)} ms`;

const BRIEF = { tailscale: "Tailscale", lan: "Local", direct: "Direct", loopback: "Local" };

export function routeChips(routes, most = routes.length, brief = false) {
  if (!routes.length) return null;
  const order = ["in_use", "standby", "unknown", "offline"];
  const sorted = [...routes].sort((a, b) => order.indexOf(a.state) - order.indexOf(b.state));
  const more = sorted.length - most;
  return h(
    "span",
    { class: "routes", "data-key": "routes" },
    sorted.slice(0, most).map((route) =>
      h(
        "span",
        {
          class: "route",
          "data-state": route.state,
          title: `${ROUTES[route.kind] ?? route.kind}: ${ROUTE_STATES[route.state] ?? route.state}`,
        },
        h("span", { class: "route-name" }, (brief ? BRIEF : ROUTES)[route.kind] ?? route.kind),
        (!brief || route.state === "in_use") &&
          h(
            "span",
            { class: "route-figure" },
            (route.state === "in_use" && latency(route.latency_ms)) ||
              (ROUTE_STATES[route.state] ?? route.state),
          ),
      ),
    ),
    more > 0 && h("span", { class: "route more" }, `+${more}`),
  );
}

export const PREFERENCES = {
  prefer: "Prefer",
  normal: "Normal",
  less: "Less often",
  manual: "Manual only",
};

export function poolsOf(status) {
  return (status?.pools ?? []).map((pool) => {
    const { capacity_bytes: capacity, admissible_bytes: free, headroom_bytes: left } = pool;
    const measured = free != null && capacity > 0;
    const share = measured ? Math.max(0, Math.min(1, free / capacity)) : null;
    const low = measured && (left ?? free) / capacity < LOW;
    const level = pool.level ?? (!measured ? "unknown" : left < 0 ? "over" : low ? "low" : "roomy");
    const room = free == null ? null : Math.max(0, free);
    return { pool: pool.pool, kind: pool.kind, capacity, room, share, level };
  });
}

export const mainPool = (pools) =>
  pools.find(({ kind }) => kind === "vram" || kind === "unified") ?? pools[0] ?? null;

export const tightLevel = (level) => level === "low" || level === "over";

export function fleetModel({ environments, inbound, snapshots, links }) {
  const nameless = (links?.dashboards ?? []).some((item) => item.access && !item.machine);
  const members = environments.map((member) => {
    const snapshot = snapshots.get(member.id);
    const name = label(environments, member.id);
    const state = stateOf(member, snapshot);
    const reason = snapshot?.failed ? (snapshot.reason ?? member.reason) : member.reason;
    const direction = directionOf(member, links);
    const target = links?.targets?.find((item) => item.fingerprint === member.id) ?? null;
    const grant = links?.dashboards?.find(
      (item) =>
        item.access &&
        (item.machine === member.id || item.fingerprint === (target?.dashboard ?? "")),
    );
    const pools = poolsOf(snapshot?.status);
    return {
      id: member.id,
      name,
      self: member.id === "local",
      direction,
      state,
      word: stateWord(state, reason, name),
      reason: state === "online" || state === "stale" ? null : reason,
      access: member.access,
      theirs: direction !== "out" ? grant?.access : nameless ? "unknown" : null,
      preference: member.preference ?? null,
      routes: member.routes ?? target?.routes ?? [],
      offer: target?.offer ?? null,
      linkable: target != null && target.two_way === false,
      unlinkable: target != null && "two_way" in target,
      lastOk: member.last_ok_s ?? null,
      kind: machineKind(name, snapshot?.status?.host_os),
      status: snapshot?.status ?? null,
      receivedAt: snapshot?.receivedAt ?? null,
      pools,
      main: mainPool(pools),
    };
  });
  const others = (inbound ?? []).map((entry) => {
    const name = entry.name || `Dashboard ${entry.fingerprint.slice(0, 8)}`;
    const watching = entry.seen_s != null && entry.seen_s < 30;
    const state = watching ? "watching" : "away";
    return {
      id: entry.fingerprint,
      name,
      self: false,
      inbound: true,
      direction: "in",
      state,
      word: stateWord(state, null, name),
      reason: null,
      theirs: entry.access,
      seen: entry.seen_s,
      preference: null,
      routes: [],
      kind: machineKind(name),
      status: null,
      pools: [],
      main: null,
    };
  });
  return [...members, ...others];
}

export function linkState(item) {
  if (["offline", "reconnecting", "waiting", "checking"].includes(item.state)) return item.state;
  if (item.state === "away" || item.state === "stale") return "standby";
  if (item.routes.length && !item.routes.some((route) => route.state === "in_use")) {
    return "standby";
  }
  return "live";
}

export const matches = (item, query) => {
  const wanted = query.trim().toLowerCase();
  if (!wanted) return true;
  const words = [item.name, item.word, DIRECTIONS[item.direction]?.short, item.kind];
  words.push(...item.routes.map((route) => ROUTES[route.kind]));
  words.push(...(item.status?.workloads ?? []).map((workload) => workload.spec_name));
  return words.join(" ").toLowerCase().includes(wanted);
};

function poolRow({ pool, capacity, room, share, level }) {
  const measured = share != null;
  return h(
    "div",
    { class: "fleet-pool", "data-key": pool, "data-low": tightLevel(level) ? "" : null },
    measured &&
      ring(share, {
        measured,
        title: `Free to admit, as a share of ${pool}`,
        text: `${Math.floor(share * 100)}%`,
      }),
    h(
      "div",
      null,
      h("strong", null, measured ? gibAvailable(room) : "Not measured"),
      measured && h("p", { class: "soft" }, "for new work"),
      h("p", { class: "soft" }, capacity != null ? `of ${gib(capacity)} ${pool}` : pool),
    ),
  );
}

const SHOWN = 4;

function list(title, entries) {
  return h(
    "div",
    { class: "fleet-list", "data-key": title },
    h("h3", null, title, h("span", { class: "pill quiet" }, String(entries.length))),
    entries.length
      ? h(
          "ul",
          null,
          entries.slice(0, SHOWN),
          entries.length > SHOWN &&
            h("li", { class: "soft", "data-key": "more" }, `${entries.length - SHOWN} more`),
        )
      : h("p", { class: "soft" }, "None"),
  );
}

const failure = (id, name, reason) => {
  const { title, todo, pair } = trouble(reason, name);
  return h(
    "div",
    { class: "fleet-trouble", "data-key": "trouble" },
    linkPicture("broken"),
    h("p", { class: "todo" }, h("strong", null, title), h("span", null, todo)),
    id !== "local" && pair && act("pair-again", id, "Pair again", { tone: "primary", name }),
    id !== "local" && act("machines", id, "Machine settings", { name }),
  );
};

function row(item, snapshot) {
  const { id, name, access, direction, state, word, preference, routes, kind, pools } = item;
  const { status, failed, reason, receivedAt } = snapshot ?? {};
  const old = outdated(snapshot);
  const health = signal(snapshot);
  const age = status ? duration((performance.now() - receivedAt) / 1000) : null;
  return h(
    "article",
    {
      class: "fleet-row",
      "data-key": id,
      "data-card": id,
      "data-health": health,
      "data-state": state,
    },
    h(
      "header",
      null,
      h("span", { class: "fleet-icon", "data-state": state }, glyph(kind)),
      h("h2", null, name),
      h("p", { class: "fleet-state" }, word),
      h(
        "p",
        { class: "fleet-tags" },
        direction && h("span", { class: "tag" }, DIRECTIONS[direction].short),
        !old && h("span", { class: "tag" }, access === "read" ? "Read only" : "Full control"),
        preference &&
          preference !== "normal" &&
          h("span", { class: "tag accent" }, PREFERENCES[preference]),
      ),
      routeChips(routes),
      h("p", { class: "soft fleet-age" }, age ? `${old ? "Last seen" : "Updated"} ${age} ago` : ""),
      !age && h("p", { class: "soft fleet-age" }, "No reading yet"),
    ),
    status
      ? h("div", { class: "fleet-pools" }, pools.map(poolRow))
      : failed
        ? failure(id, name, reason)
        : h("p", { class: "soft fleet-wait" }, "Reading memory and workloads…"),
    status &&
      list(
        "Workloads",
        status.workloads.map((workload) =>
          h(
            "li",
            {
              "data-key": workload.workload_id,
              "data-state": workload.state,
              title: workload.workload_id,
            },
            h("strong", null, workload.spec_name),
            h("span", { class: "soft" }, workload.state),
          ),
        ),
      ),
    status &&
      list(
        "Reservations",
        status.reservations.map((reservation) =>
          h(
            "li",
            { "data-key": reservation.reservation_id },
            h("span", null, reservation.label || reservation.owner),
            h("span", { class: "soft" }, gib(reservation.bytes)),
          ),
        ),
      ),
    h(
      "button",
      { type: "button", class: "fleet-open", "data-environment": id, "aria-label": `Open ${name}` },
      h("span", null, "Open"),
      icon("start"),
    ),
    failed && status && failure(id, name, reason),
  );
}

export function readable(status) {
  try {
    const pools = poolsOf(status);
    row({ id: "", name: "", routes: [], pools, state: "online" }, { status, receivedAt: 0 });
    return Boolean(status);
  } catch {
    return false;
  }
}

export function cardClicked(event) {
  if (event.target.closest("button, a, input, label, summary")) return null;
  if (String(globalThis.getSelection?.() ?? "")) return null;
  return event.target.closest("[data-card]")?.dataset.card ?? null;
}

function reveal(tabs, selected) {
  const pressed = tabs.querySelector("[aria-pressed=true]");
  if (!pressed || tabs.dataset.shown === selected) return;
  const frame = tabs.getBoundingClientRect?.();
  if (!frame?.width) return;
  const box = pressed.getBoundingClientRect();
  const covered = tabs.querySelector("[data-machine=add]")?.getBoundingClientRect().width ?? 0;
  tabs.dataset.shown = selected;
  tabs.scrollLeft += box.left + box.width / 2 - frame.left - (frame.width - covered) / 2;
}

export function navigation(tabs, fleet, { items, environments, selected, snapshots, add, listed }) {
  const all = selected === "all";
  const together = all || environments.length > 1 || items.some((item) => item.inbound);
  tabs.hidden = !together && !add;
  fleet.hidden = !all || listed == null;
  const choices = together ? [{ id: "all", name: "All" }, ...environments] : environments;
  patch(
    tabs,
    tabs.hidden
      ? []
      : [
          ...choices.map(({ id, name }) =>
            h(
              "button",
              {
                type: "button",
                "data-key": id,
                "data-environment": id,
                "aria-pressed": String(id === selected),
                "data-health": id === "all" ? null : signal(snapshots.get(id)),
                title:
                  id !== "all" && outdated(snapshots.get(id))
                    ? "Does not answer, or its figures are old"
                    : null,
              },
              h("span", null, id === "all" ? name : label(environments, id)),
            ),
          ),
          add &&
            h(
              "button",
              { type: "button", class: "add", "data-key": "add", "data-machine": "add" },
              icon("add"),
              h("span", null, "Add a machine"),
            ),
        ].filter(Boolean),
  );
  reveal(tabs, selected);
  patch(
    fleet,
    all && listed != null
      ? items
          .filter((item) => !item.inbound && matches(item, listed))
          .map((item) => row(item, snapshots.get(item.id)))
      : [],
  );
}

function advantage([first, second]) {
  if (!second) return null;
  if (first.reuse !== second.reuse) return "Already running";
  if (first.victims.length < second.victims.length) return "Stops less";
  if (first.preference === "prefer" && second.preference !== "prefer") return "Preferred";
  return first.headroom_bytes > second.headroom_bytes ? "Most room left" : null;
}

function shareLeft(plan, status) {
  const pool = status?.pools.find((found) => found.pool === plan.limiting_pool);
  if (!pool?.capacity_bytes) return null;
  return Math.max(0, Math.min(1, plan.headroom_bytes / pool.capacity_bytes));
}

function tight(plan, status) {
  const share = shareLeft(plan, status);
  return share != null && share < LOW;
}

function room(plan, status) {
  const share = shareLeft(plan, status);
  if (share == null) return null;
  return ring(share, {
    measured: true,
    title: `${plan.limiting_pool} left on this machine`,
    text: `${Math.floor(share * 100)}%`,
  });
}

export function choose(dialog, options, name, environments, candidates, snapshots, target = null) {
  const reason = advantage(candidates);
  document.getElementById("placement-title").textContent = `Where should ${name} run?`;
  const badge = (plan, index) => {
    if (target) return plan.environment === target ? "Suggested" : null;
    if (index !== 0 || plan.recommended === false) return null;
    return reason ? `Recommended · ${reason}` : "Recommended";
  };
  options.replaceChildren(
    ...candidates.map((plan, index) => {
      const status = snapshots.get(plan.environment)?.status;
      const tagged = badge(plan, index);
      return h(
        "button",
        {
          type: "button",
          "data-choice": String(index),
          "data-low": tight(plan, status) ? "" : null,
          "data-pick": tagged ? "" : null,
        },
        room(plan, status),
        h("strong", null, label(environments, plan.environment)),
        tagged && h("span", { class: "pill" }, tagged),
        plan.recommended === false && h("span", { class: "pill quiet" }, "Manual only"),
        h("span", null, `${plan.reuse ? "Use running" : "Start"} ${plan.workload}`),
        plan.limiting_pool != null &&
          h(
            "span",
            { class: "soft" },
            `${gibAvailable(plan.headroom_bytes)} of ${plan.limiting_pool} left`,
          ),
        h(
          "span",
          { class: plan.victims.length ? "negative" : "soft" },
          plan.victims.length
            ? `Stops ${plan.victims.join(", ")}`
            : plan.reuse
              ? "Already running, nothing to load"
              : "Nothing has to stop",
        ),
      );
    }),
  );
  dialog.returnValue = "";
  dialog.showModal();
  return new Promise((resolve) => {
    dialog.addEventListener("close", () => resolve(candidates[dialog.returnValue]), { once: true });
  });
}
