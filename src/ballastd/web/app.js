import { forget, icon, readAt, record, sparkline } from "./charts.js";
import { detailView, recordDetail, subject } from "./detail.js";
import { choose, label, navigation, readable } from "./environments.js";
import { duration, gib, gibAvailable, h, patch } from "./dom.js";
import {
  activityTiles,
  badge,
  graph,
  rate,
  recordHost,
  summary,
  throughput,
  workloadCards,
} from "./visual.js";

const TOKEN_KEY = "ballastd.token";
const OWNER = "web-ui";
const POLL_MS = 3000;
const READ_TIMEOUT_MS = 10000;
const GIB = 2 ** 30;

const phone = matchMedia("(max-width: 40rem)");

const $ = (id) => document.getElementById(id);

const state = {
  session: 0,
  selected: null,
  environments: [],
  snapshots: new Map(),
  issued: 0,
  activityIssued: 0,
  activityApplied: 0,
  focus: null,
  applied: 0,
  locked: false,
  about: null,
  activity: null,
  offline: null,
  detail: null,
  data: null,
  receivedAt: 0,
  pending: new Set(),
};

class RequestFailed extends Error {
  constructor(status, body) {
    const error = body?.error ?? {};
    const details = (error.details ?? []).map((d) => `${d.loc.join(".")}: ${d.msg}`);
    super([error.message ?? `HTTP ${status}`, ...details].join("\n"));
    this.status = status;
    this.code = error.code ?? null;
    this.lacksScope = status === 403 && /scope/.test(error.message ?? "");
  }
}

class SessionEnded extends Error {}

async function send(token, method, path, body, { alsoAccept = null } = {}) {
  const headers = { Accept: "application/json" };
  if (token) headers.Authorization = `Bearer ${token}`;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(path, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    cache: "no-store",
    redirect: "error",
    credentials: "omit",
    signal: method === "GET" ? AbortSignal.timeout(READ_TIMEOUT_MS) : undefined,
  }).catch(() => {
    throw new Error("The daemon did not answer. Is it running?");
  });
  const reply = await response.json().catch(() => null);
  if (response.ok || (response.status === alsoAccept && !reply?.error)) return reply;
  throw new RequestFailed(response.status, reply);
}

function openSession() {
  const { session, selected } = state;
  const token = sessionStorage.getItem(TOKEN_KEY);
  const check = () => {
    if (session !== state.session) throw new SessionEnded();
  };
  return async (method, path, body, { environment = selected, ...options } = {}) => {
    check();
    const prefix = environment === "local" ? "" : `environments/${segment(environment)}/`;
    const reply = await send(token, method, prefix + path, body, options);
    check();
    return reply;
  };
}

const CONTROL_HELP =
  "Paste one token from BALLASTD_MUTATE_TOKEN, without the variable name or commas, from the daemon’s environment " +
  "(usually ~/.config/ballastd/ballastd.env on that machine).";
const READ_ONLY =
  "Your token is read-only. For a control token, open Settings → Unlock full control. " +
  CONTROL_HELP;

const linked = () => state.environments.length > 1;
const machine = (id = state.selected) => label(state.environments, id);
const readOnly = () => state.about?.access === "read";
const accessHelp = () =>
  state.selected === "local"
    ? READ_ONLY
    : "Read-only access. Control needs both a dashboard control token and approval on the target.";
const unavailable = () => Boolean(state.offline || state.data?.status.sweep_stale);

const segment = (value) => encodeURIComponent(value);

function explain(error) {
  if (error.lacksScope) return `Not allowed. ${READ_ONLY}`;
  if (error.status === 403 && /^origin/.test(error.message)) {
    return `Not allowed: ${error.message}\nThe origin of this page is ${location.origin}`;
  }
  return error.message;
}

const elapsed = () => (performance.now() - state.receivedAt) / 1000;

function expiry(seconds) {
  if (seconds == null) return "Never";
  const left = seconds - elapsed();
  return left > 0 ? `in ${duration(left)}` : "Expired";
}

const ICON_OF = {
  start: "start",
  stop: "stop",
  evict: "evict",
  renew: "renew",
  release: "release",
  "release-reservation": "release",
};

function button(action, id, label, { tone = "", disabled = false, title = null } = {}) {
  const key = `${action}:${id}`;
  const busy = state.pending.has(key);
  return h(
    "button",
    {
      type: "button",
      class: [tone, busy ? "busy" : ""].filter(Boolean).join(" ") || null,
      "data-key": key,
      "data-action": action,
      "data-id": id,
      disabled: disabled || readOnly() || unavailable(),
      "aria-disabled": busy ? "true" : null,
      title: readOnly() ? accessHelp() : title,
    },
    icon(readOnly() ? "lock" : ICON_OF[action]),
    h("span", null, busy ? "Working\u2026" : label),
  );
}

const emptyRow = (columns, text) =>
  h("tr", { "data-key": "empty" }, h("td", { colspan: columns, class: "empty" }, text));

function topologyName(pools) {
  const kinds = new Set(pools.map((pool) => pool.kind));
  if (kinds.has("unified")) return "Unified memory (UMA)";
  if (kinds.has("vram")) return "Discrete GPU (separate VRAM and RAM)";
  return "System RAM only";
}

const POOL_KINDS = {
  unified: "Shared by CPU and GPU",
  vram: "GPU memory",
  ram: "System RAM",
};

function poolParts(pool) {
  let left = pool.capacity_bytes;
  const take = (bytes) => {
    const taken = Math.min(left, Math.max(0, bytes));
    left -= taken;
    return taken;
  };
  const netDebt = pool.debt_bytes - pool.release_credit_bytes;
  const available = pool.observed_available_bytes + Math.max(0, -netDebt);
  return [
    ["used", "In use", take(pool.capacity_bytes - available)],
    ["promised", "Promised to workloads", take(netDebt)],
    ["held", "Held by reservations", take(pool.reservation_debt_bytes ?? pool.reserved_bytes)],
    ["floor", "Safety floor", take(pool.floor_bytes)],
    ["free", "Free to admit", left],
  ].map(([name, label, bytes]) => ({
    name,
    label,
    bytes,
    text: name === "free" ? gibAvailable(bytes) : gib(bytes),
  }));
}

function figure(label, bytes, hint, format = gib) {
  return h(
    "div",
    { title: hint },
    h("dt", null, label),
    h("dd", { class: bytes < 0 ? "negative" : null }, format(bytes)),
  );
}

function poolLevel({ headroom_bytes: left, capacity_bytes: size }) {
  if (left == null || !size) return ["unknown", "Not measured"];
  if (left < 0) return ["over", "Overcommitted"];
  return left / size < 0.1 ? ["low", "Near limit"] : ["roomy", "Healthy"];
}

const taken = ({ capacity_bytes: size, headroom_bytes: left }) =>
  size == null || left == null ? null : Math.max(0, size - left);

function poolHero(pool, free) {
  const usable = pool.capacity_bytes - pool.floor_bytes;
  const percent = pool.capacity_bytes ? (100 * pool.headroom_bytes) / pool.capacity_bytes : 0;
  const [amount, unit] = free.text.split(" ");
  return h(
    "div",
    { class: "hero", "data-low": percent < 10 ? "true" : null },
    h(
      "p",
      { class: "hero-figure" },
      h("strong", null, amount),
      h("span", { class: "hero-unit" }, unit),
      h("span", null, "free to admit"),
      h(
        "span",
        { class: "soft" },
        `${gibAvailable(pool.headroom_bytes)} headroom, ${Math.floor(percent)}%`,
      ),
    ),
    h(
      "div",
      { class: "hero-chart" },
      h(
        "p",
        { class: "chart-key" },
        h(
          "span",
          {
            class: "key-taken",
            title: "Measured use, and what workloads and reservations may still take",
          },
          `In use or promised ${gib(taken(pool))}`,
        ),
        h(
          "span",
          { class: "key-limit", title: "The total without the safety floor" },
          `Limit ${gib(usable)}`,
        ),
      ),
      sparkline(`pool:${pool.pool}`, {
        label: `Memory of ${pool.pool} in use or promised, limit ${gib(usable)}`,
        limit: pool.capacity_bytes,
        mark: usable,
      }),
    ),
  );
}

function poolCard(pool, status) {
  const measured = pool.observed_available_bytes != null && pool.capacity_bytes != null;
  const age = status.last_sweep_age_s;
  const old = status.sweep_stale || status.last_sweep_error != null;
  const parts = measured ? poolParts(pool) : [];
  const spoken = parts.map(({ label, text }) => `${label} ${text}`).join(", ");
  const [level, word] = poolLevel(pool);
  return h(
    "article",
    { class: "pool", "data-key": pool.pool, "data-level": level },
    h(
      "div",
      { class: "pool-head" },
      h("h3", null, linked() ? `${machine()} · ${pool.pool}` : pool.pool),
      h("span", { class: "soft" }, POOL_KINDS[pool.kind] ?? pool.kind),
      h("span", { class: "state", "data-state": level }, word),
      h(
        "span",
        { class: old ? "age old" : "age soft" },
        age == null ? "Not measured yet" : `Measured ${duration(age + elapsed())} ago`,
        old && age != null ? " (out of date)" : "",
      ),
    ),
    measured && poolHero(pool, parts.at(-1)),
    h(
      "dl",
      { class: "figures" },
      figure("Total", pool.capacity_bytes, "Physical size"),
      figure(
        "Observed headroom",
        pool.observed_headroom_bytes,
        "Before reservations",
        gibAvailable,
      ),
      figure("Reservation debt", pool.reservation_debt_bytes, "Held: reserved, not used yet"),
      figure("Admission bound", pool.admissible_bytes, "Largest start that fits now", gibAvailable),
    ),
    measured &&
      h(
        "div",
        { class: "bar", role: "img", "aria-label": spoken },
        parts
          .filter(({ bytes }) => bytes > 0)
          .map(({ name, label, bytes, text }) =>
            h("div", {
              class: `segment part-${name}`,
              "data-key": name,
              "data-share": (100 * bytes) / pool.capacity_bytes,
              title: `${label}: ${text}`,
            }),
          ),
      ),
    measured &&
      h(
        "ul",
        { class: "legend" },
        parts.map(({ name, label, text }) =>
          h(
            "li",
            { "data-key": name },
            h("span", { class: `swatch part-${name}` }),
            h("span", { class: "soft" }, label),
            h("span", null, text),
          ),
        ),
      ),
  );
}

function memoryCell(charges, amounts, missing = "\u2013") {
  const domains = Object.keys(charges);
  return h(
    "td",
    { class: "num" },
    domains.map((domain) =>
      h(
        "div",
        null,
        amounts[domain] == null ? missing : gib(amounts[domain]),
        domains.length > 1 ? h("span", { class: "soft" }, ` ${domain}`) : null,
      ),
    ),
  );
}

const START_TIP =
  "Checks that it fits, then starts it. Asks first if something has to stop for it.";
const STOP_TIP = "Releases its lease and gives it time to finish cleanly.";
const EVICT_TIP =
  "Stops it now to free its memory, whoever holds it. It still gets its configured grace period.";

const startButton = (profile, label = "Start workload") =>
  button("start", profile.name, label, { title: START_TIP });

const activeButtons = (workload, profile, first) => [
  first && profile ? startButton(profile, "Start another") : null,
  ...endButtons(workload),
];

function endButtons(workload) {
  const id = workload.workload_id;
  const ending = workload.state === "stopping";
  return [
    button("stop", id, "Stop (graceful)", {
      disabled: workload.lease_id == null || ending,
      title: ending ? "It is already stopping." : STOP_TIP,
    }),
    button("evict", id, "Evict (free memory now)", {
      tone: "caution",
      disabled: ending,
      title: ending ? "It is already stopping." : EVICT_TIP,
    }),
  ];
}

function idleRow(profile, ending) {
  return h(
    "tr",
    { "data-key": `profile:${profile.name}` },
    h("td", null, h("div", null, profile.name)),
    h("td", null, badge(null, ending)),
    h("td", null, profile.driver),
    memoryCell(profile.charges, profile.charges),
    memoryCell(profile.charges, {}),
    h("td", null, h("div", { class: "actions" }, startButton(profile))),
  );
}

function activeRow(workload, profile, first) {
  const id = workload.workload_id;
  return h(
    "tr",
    { "data-key": `workload:${id}` },
    h(
      "td",
      null,
      h("div", null, workload.spec_name),
      h("div", { class: "id soft" }, id),
      h("div", { class: "soft" }, `Held by ${workload.owner}`),
    ),
    h(
      "td",
      null,
      badge(workload),
      workload.readiness ? h("div", { class: "soft" }, workload.readiness) : null,
    ),
    h("td", null, profile?.driver ?? "Profile removed"),
    memoryCell(workload.charges, workload.charges),
    memoryCell(workload.charges, workload.usage, "Not measured"),
    h("td", null, h("div", { class: "actions" }, activeButtons(workload, profile, first))),
  );
}

function workloadRows({ status, profiles }) {
  const byName = new Map(profiles.map((profile) => [profile.name, profile]));
  const endings = new Map(status.endings.map((ending) => [ending.spec_name, ending]));
  const rows = profiles.flatMap((profile) => {
    const active = status.workloads.filter((w) => w.spec_name === profile.name);
    if (!active.length) return [idleRow(profile, endings.get(profile.name))];
    return active.map((workload, index) => activeRow(workload, profile, index === 0));
  });
  const orphans = status.workloads.filter((w) => !byName.has(w.spec_name));
  rows.push(...orphans.map((workload) => activeRow(workload, null, false)));
  return rows.length ? rows : [emptyRow(6, "No workloads are configured.")];
}

function leaseRow(lease) {
  const timers = [
    lease.ttl_s == null ? null : `${duration(lease.ttl_s)} lifetime`,
    lease.idle_ttl_s == null ? null : `${duration(lease.idle_ttl_s)} idle limit`,
  ].filter(Boolean);
  return h(
    "tr",
    { "data-key": lease.lease_id },
    h("td", { class: "id" }, lease.lease_id),
    h("td", { class: "id" }, lease.workload_id),
    h("td", null, lease.owner),
    h(
      "td",
      null,
      h("div", { class: "expiry" }, expiry(lease.expires_in_s)),
      timers.length ? h("div", { class: "soft" }, timers.join(", ")) : null,
    ),
    h(
      "td",
      null,
      h(
        "div",
        { class: "actions" },
        button("renew", lease.lease_id, "Renew"),
        button("release", lease.lease_id, "Release", { tone: "danger" }),
      ),
    ),
  );
}

function reservationRow(reservation) {
  const id = reservation.reservation_id;
  const target =
    reservation.attribution === "unattributed"
      ? "Use not measured, held in full"
      : reservation.usage_bytes == null
        ? "Job not measured yet"
        : `Job uses ${gib(reservation.usage_bytes)}`;
  return h(
    "tr",
    { "data-key": id },
    h(
      "td",
      null,
      h("div", { class: "id" }, id),
      reservation.label ? h("div", { class: "soft" }, reservation.label) : null,
    ),
    h("td", null, reservation.pool),
    h("td", null, reservation.owner),
    h("td", { class: "num" }, gib(reservation.bytes)),
    h(
      "td",
      { class: "num" },
      h("div", null, gib(reservation.debt_bytes)),
      h("div", { class: "soft" }, target),
    ),
    h("td", { class: "expiry" }, expiry(reservation.expires_in_s)),
    h(
      "td",
      null,
      h(
        "div",
        { class: "actions" },
        button("release-reservation", id, "Release", { tone: "danger" }),
      ),
    ),
  );
}

function alerts({ status, ready }) {
  const found = [];
  const add = (level, text) =>
    found.push(h("p", { class: "alert", "data-level": level, "data-key": text }, text));
  if (status.inconsistent) add("critical", `Accounting problem: ${status.inconsistent}`);
  for (const [name, check] of Object.entries(ready.checks)) {
    if (!check.ok) add("warning", `Not ready (${name.replaceAll("_", " ")}): ${check.detail}`);
  }
  for (const [id, reason] of Object.entries(status.unverified)) {
    add("warning", `Memory of ${id} is still counted because its release is unproven: ${reason}`);
  }
  if (status.psi.thrashing) {
    add("warning", `Memory pressure is blocking new starts: ${status.psi.reason}`);
  }
  for (const pool of status.pools) {
    if (pool.headroom_bytes < 0) add("critical", `Pool ${pool.pool} is overcommitted.`);
  }
  return found;
}

const DRAIN_TIP =
  "Stops every leased workload and releases every reservation, in every pool. New work is " +
  "refused until that is done, and accepted again afterwards.";

const OPTIMISE_TIP =
  "Shows which idle workloads could be evicted and what that frees. Nothing stops before you agree.";

const ACCESS = {
  open: "No tokens configured",
  read: "Read-only token",
  control: "Control token",
};

const LINKED_ACCESS = {
  open: "Linked, full control",
  read: "Linked, read only",
  control: "Linked, full control",
};

const facts = (pairs) =>
  pairs
    .filter(([, value]) => value != null)
    .map(([name, value]) =>
      h("div", { "data-key": name }, h("dt", null, name), h("dd", null, value)),
    );

function aboutFacts({ status }, about) {
  return facts([
    ["Version", about.version],
    ["Build", about.commit],
    ["Host", about.host_os],
    ["Memory", topologyName(status.pools)],
    ["Driver", about.driver],
    ["Access", ACCESS[about.access]],
  ]);
}

function health({ status, ready }) {
  if (state.offline || !ready.ready) return "red";
  const low = status.pools.some(
    ({ headroom_bytes: left, capacity_bytes: size }) => left == null || !size || left / size < 0.1,
  );
  return low ? "amber" : "green";
}

const HEALTH_TEXT = { green: "Healthy", amber: "Low on memory", red: "Not healthy" };

function renderLogo(colour) {
  if ($("page").dataset.health === colour) return;
  $("page").dataset.health = colour;
  $("logo").setAttribute("aria-label", HEALTH_TEXT[colour]);
  $("favicon").setAttribute("href", `ui/assets/status-${colour}.png`);
}

function connection() {
  if (state.locked) return ["locked", "Token needed"];
  if (state.offline) return ["offline", "Offline"];
  if (!state.data && state.selected !== "all") return ["connecting", "Connecting"];
  return $("auto-refresh").checked ? ["live", "Live"] : ["paused", "Paused"];
}

function setText(element, text) {
  if (element.textContent !== text) element.textContent = text;
}

const UNREADABLE = "This machine gave an answer that cannot be shown. Is its ballastd up to date?";
const RETRY = "This page keeps trying.";
const NO_RETRY = "Auto-refresh is off, so press Try now.";

function render() {
  const { data } = state;
  const all = state.selected === "all";
  navigation($("environments"), $("fleet"), state.environments, state.selected, state.snapshots);
  const [name, text] = connection();
  $("connection").dataset.state = name;
  setText($("connection"), text);
  $("age").textContent = data && !state.locked ? `updated ${duration(elapsed())} ago` : "";
  $("login").hidden = !state.locked;
  $("main").hidden = !data;
  $("loading").hidden = Boolean(all || data || state.locked || state.offline);
  $("unreachable").hidden = !state.offline || state.locked;
  if (state.offline) {
    const title = data ? "Connection lost" : "The daemon does not answer";
    const sentences = [
      explain(state.offline),
      data ? "Everything below is the last known state." : null,
      $("auto-refresh").checked ? RETRY : NO_RETRY,
    ];
    setText($("unreachable-title"), title);
    setText($("unreachable-text"), sentences.filter(Boolean).join(" "));
  }
  $("main").classList.toggle("stale", state.offline != null);
  $("clear-token").hidden = sessionStorage.getItem(TOKEN_KEY) == null;
  $("access-level").hidden = !data;
  $("unlock-form").hidden = !readOnly();
  $("machine").textContent = all ? "All environments" : linked() ? machine() : "";
  if (!data) {
    $("version").textContent = "";
    $("example").hidden = true;
  }
  renderDetail();
  if (!data) {
    const healthy =
      all &&
      state.environments.every(({ id }) => {
        const item = state.snapshots.get(id);
        return (
          item?.status && !item.failed && !item.status.sweep_stale && !item.status.last_sweep_error
        );
      });
    renderLogo(state.offline ? "red" : healthy ? "green" : "amber");
    for (const id of [
      "summary",
      "alerts",
      "pools",
      "activity",
      "cards",
      "graph",
      "workloads",
      "leases",
      "reservations",
      "about-facts",
    ]) {
      patch($(id), []);
    }
    return;
  }
  const { status, profiles } = data;
  const { about, activity } = state;
  renderLogo(health(data));
  $("read-only").hidden = !readOnly();
  $("read-only").textContent = accessHelp();
  patch($("about-facts"), about ? aboutFacts(data, about) : []);
  const found = alerts(data);
  patch(
    $("summary"),
    summary(
      status,
      profiles,
      activity,
      health(data),
      found.map((each) => each.textContent),
    ),
  );
  patch($("alerts"), found);
  const capacities = status.pools.map((pool) => pool.capacity_bytes);
  const memory =
    capacities.length && capacities.every(Number.isFinite)
      ? " · " + gib(capacities.reduce((sum, bytes) => sum + bytes, 0)) + " total"
      : "";
  $("machine").textContent = linked()
    ? machine() + memory
    : status.display_name
      ? status.display_name + memory
      : "";
  $("access-level").textContent = readOnly()
    ? state.selected === "local"
      ? "Read only · Unlock full control"
      : "Read only · Linked machine"
    : about.access === "open"
      ? "Full control · No token required"
      : "Full control";
  $("version").textContent = about?.version ?? status.version;
  $("example").hidden = about?.driver !== "fake";
  $("access").textContent = about
    ? state.selected === "local"
      ? ACCESS[about.access]
      : LINKED_ACCESS[about.access]
    : "";
  patch(
    $("pools"),
    status.pools.map((pool) => poolCard(pool, status)),
  );
  for (const part of $("pools").querySelectorAll("[data-share]")) {
    part.style.flexGrow = part.dataset.share;
  }
  patch($("activity"), activityTiles(activity?.host));
  $("activity-section").hidden = $("activity").children.length === 0;
  patch(
    $("cards"),
    workloadCards(status, profiles, activity, {
      startButton,
      activeButtons: endButtons,
      machine: linked() ? machine() : null,
    }),
  );
  widen($("cards"));
  patch($("graph"), graph(status, profiles, { focus: state.focus, compact: phone.matches }));
  patch($("workloads"), workloadRows(data));
  patch(
    $("leases"),
    status.leases.length ? status.leases.map(leaseRow) : [emptyRow(5, "No active leases.")],
  );
  patch(
    $("reservations"),
    status.reservations.length
      ? status.reservations.map(reservationRow)
      : [emptyRow(7, "No active reservations.")],
  );
  patch(
    $("reserve-pool"),
    status.pools.map(({ pool }) => h("option", { value: pool, "data-key": pool }, pool)),
  );
  $("reserve-submit").disabled = readOnly() || unavailable() || state.pending.has("reserve");
  $("reserve-submit").title = readOnly() ? accessHelp() : "";
  const pools = status.pools.length > 1 ? "all pools" : "pool";
  const drain = state.pending.has("drain") ? "Draining\u2026" : `Drain ${pools} (stop new work)`;
  patch($("drain"), [icon(readOnly() ? "lock" : "drain"), h("span", null, drain)]);
  for (const [name, found] of [
    ["workloads", status.workloads],
    ["leases", status.leases],
    ["reservations", status.reservations],
  ]) {
    $(`${name}-count`).textContent = String(found.length);
  }
  const idle = status.workloads.filter((workload) => workload.use?.reclaimable).length;
  const waiting = idle ? `Optimise (${idle} idle)` : "Optimise";
  const optimise = state.pending.has("optimise") ? "Working\u2026" : waiting;
  patch($("optimise"), [icon("optimise"), h("span", null, optimise)]);
  $("optimise").dataset.idle = String(idle);
  $("optimise").setAttribute("aria-disabled", String(state.pending.has("optimise")));
  $("optimise").title = OPTIMISE_TIP;
  $("optimise").disabled = unavailable();
  $("drain").disabled = readOnly() || unavailable();
  $("drain").setAttribute("aria-disabled", String(state.pending.has("drain")));
  $("drain").title = readOnly() ? accessHelp() : DRAIN_TIP;
}

const widen = (area) => {
  for (const fill of area.querySelectorAll("[data-fill]")) {
    fill.style.width = `${fill.dataset.fill}%`;
  }
};

function renderDetail() {
  const { data, detail, activity } = state;
  if (!data || !detail) return;
  setText($("detail-title"), linked() ? `${detail.name} · ${machine()}` : detail.name);
  const view = detailView(data, detail, {
    found: detail.found,
    failed: detail.failed,
    lost: state.offline
      ? `Connection lost. This is the last known state, from ${duration(elapsed())} ago.`
      : null,
    activity,
    later: detail.found && !state.offline ? (performance.now() - detail.receivedAt) / 1000 : 0,
    expiry: (lease) => expiry(lease.expires_in_s),
    buttons: (workload, profile) =>
      workload ? endButtons(workload) : profile ? [startButton(profile)] : [],
    hint: readOnly() ? accessHelp() : null,
  });
  patch($("detail-body"), view);
  widen($("detail-body"));
}

async function refreshDetail(api) {
  const { detail, data } = state;
  const { id } = detail && data ? subject(data, detail) : {};
  if (!id) return;
  const issued = ++detail.issued;
  const found = await api("GET", `workloads/${segment(id)}`).catch(() => null);
  if (state.detail !== detail || issued < detail.applied) return;
  detail.applied = issued;
  detail.failed = !found;
  if (found) {
    detail.found = found;
    detail.receivedAt = performance.now();
    recordDetail(found, detail.receivedAt);
  }
  renderDetail();
}

function openDetail(event) {
  const target = event.target.closest("[data-open]");
  if (!target || event.target.closest("[data-action]")) return;
  const name = target.dataset.open;
  showDetail(name, target.dataset.workload ?? subject(state.data, { name }).id ?? null);
}

function showDetail(name, id) {
  state.detail = {
    name,
    id,
    found: null,
    failed: false,
    issued: 0,
    applied: 0,
  };
  $("detail-body").replaceChildren();
  renderDetail();
  if (!$("detail").open) $("detail").showModal();
  refreshDetail(openSession());
}

function notify(level, text) {
  const dismiss = h("button", { type: "button" }, "Dismiss");
  const notice = h("div", { class: "notice", "data-level": level }, h("span", null, text), dismiss);
  dismiss.addEventListener("click", () => notice.remove());
  const area = $($("detail").open ? "detail-notices" : "notices");
  if (level === "ok") {
    for (const old of [...area.children]) if (old.dataset.level === "ok") old.remove();
  }
  area.append(notice);
  while (area.children.length > 3) area.firstChild.remove();
  if (level === "ok") setTimeout(() => notice.remove(), 6000);
}

function endSession({ locked, message = "", selected = null }) {
  state.selected = selected;
  if (selected == null) {
    state.environments = [];
    state.snapshots.clear();
    sessionStorage.removeItem(TOKEN_KEY);
  }
  if ($("placement").open) $("placement").close();
  $("choices").replaceChildren();
  $("readout").hidden = true;
  state.session += 1;
  state.pending = new Set();
  state.locked = locked;
  state.about = null;
  state.activity = null;
  state.focus = null;
  forget();
  state.offline = null;
  state.data = null;
  $("token").value = "";
  $("login-error").textContent = message;
  if ($("confirm").open) $("confirm").close();
  if ($("about").open) $("about").close();
  state.detail = null;
  if ($("detail").open) $("detail").close();
  $("notices").replaceChildren();
  $("detail-notices").replaceChildren();
  render();
  if (locked) $("token").focus();
}

function rejectToken() {
  const hadToken = sessionStorage.getItem(TOKEN_KEY) != null;
  endSession({ locked: true, message: hadToken ? "The daemon did not accept this token." : "" });
}

async function refreshActivity(api) {
  const { session } = state;
  const issued = ++state.activityIssued;
  const activity = await api("GET", "activity").catch(() => null);
  if (session !== state.session || issued < state.activityApplied) return;
  state.activityApplied = issued;
  state.activity = activity;
  if (!activity) return;
  recordHost(activity.host, record);
  record("total:tokens", throughput(activity).tokens, (value) => `${rate(value)} tokens/s`);
  for (const { workload_id: id, generated_tokens_per_s: tokens } of activity.workloads) {
    record(`tokens:${id}`, tokens, (value) => `${rate(value)} tokens/s`);
  }
}

async function selectEnvironment(selected) {
  if (state.selected === selected) return;
  endSession({ locked: false, selected });
  await refresh();
}

for (const id of ["environments", "fleet"]) {
  $(id).addEventListener("click", (event) => {
    const selected = event.target.closest("[data-environment]")?.dataset.environment;
    if (selected) selectEnvironment(selected);
  });
}

async function sample(api, environment, issued) {
  const prior = state.snapshots.get(environment);
  const { session } = state;
  let result;
  try {
    const status = await api("GET", "status", undefined, { environment });
    if (!readable(status)) throw new Error();
    result = { status, receivedAt: performance.now() };
  } catch {
    result = { ...prior, failed: true };
  }
  if (session !== state.session || issued !== state.applied) return;
  state.snapshots.set(environment, result);
  render();
}

async function refresh() {
  const { session } = state;
  const issued = ++state.issued;
  let data = null;
  let about = null;
  let failure = null;
  try {
    const { environments } = await openSession()("GET", "environments", undefined, {
      environment: "local",
    });
    if (session !== state.session || issued < state.applied) return;
    state.applied = issued;
    state.environments = environments;
    for (const id of state.snapshots.keys()) {
      if (!environments.some((item) => item.id === id)) state.snapshots.delete(id);
    }
    state.selected ??= linked() ? "all" : "local";
    if (state.selected === "all" && linked()) {
      state.offline = null;
      render();
      await Promise.all(environments.map(({ id }) => sample(openSession(), id, issued)));
      return;
    }
    if (!environments.some(({ id }) => id === state.selected)) {
      return selectEnvironment("local");
    }
    const api = openSession();
    refreshActivity(api);
    const [status, profiles, ready, found] = await Promise.all([
      api("GET", "status"),
      api("GET", "profiles"),
      api("GET", "ready", undefined, { alsoAccept: 503 }),
      api("GET", "about"),
    ]);
    if (!["open", "read", "control"].includes(found?.access)) {
      throw new Error("Could not verify dashboard access. Refresh to try again.");
    }
    if (!readable(status) || !Array.isArray(profiles)) throw new Error(UNREADABLE);
    data = { status, profiles, ready };
    about = found;
  } catch (error) {
    failure = error;
  }
  if (session !== state.session || issued < state.applied) return;
  state.applied = issued;
  if (failure?.status === 401) {
    rejectToken();
    return;
  }
  if (data) {
    state.data = data;
    state.about = about;
    state.receivedAt = performance.now();
    state.snapshots.set(state.selected, { status: data.status, receivedAt: state.receivedAt });
    const { pools, sweep_stale: stale, last_sweep_error: failed } = data.status;
    for (const pool of stale || failed ? [] : pools) {
      record(`pool:${pool.pool}`, taken(pool), (value) => `${gib(value)} in use or promised`);
    }
  }
  state.offline = failure;
  try {
    render();
  } catch {
    state.data = null;
    state.offline = new Error(UNREADABLE);
    render();
    return;
  }
  if (data) refreshDetail(openSession());
}

async function poll() {
  try {
    if ($("auto-refresh").checked && !document.hidden && !state.locked) await refresh();
  } finally {
    setTimeout(poll, POLL_MS);
  }
}

function confirmAction({
  title,
  text,
  groups = [],
  action,
  look = "danger",
  metricsHelp = false,
  environment = state.selected,
}) {
  const dialog = $("confirm");
  if (dialog.open) return Promise.resolve(false);
  $("metrics-help").hidden = !metricsHelp;
  $("confirm-title").textContent = linked() ? `${machine(environment)} · ${title}` : title;
  $("confirm-text").textContent = text;
  const filled = groups.filter(({ items }) => items.length);
  $("confirm-items").replaceChildren(
    ...filled.map(({ tone, heading, items }) =>
      h(
        "section",
        { class: "group", "data-tone": tone },
        h("h3", null, `${heading} (${items.length})`),
        h(
          "ul",
          null,
          items.map(({ name, detail, gain }) =>
            h(
              "li",
              null,
              h("strong", null, name),
              detail ? h("span", { class: "soft" }, detail) : null,
              gain ? h("span", { class: "pill" }, gain) : null,
            ),
          ),
        ),
      ),
    ),
  );
  $("confirm-items").hidden = filled.length === 0;
  $("confirm-ok").textContent = action ?? "";
  $("confirm-ok").hidden = action == null;
  $("confirm-ok").setAttribute("class", look);
  dialog.dataset.look = look;
  $("confirm-cancel").textContent = action == null ? "Close" : "Cancel";
  dialog.returnValue = "";
  dialog.showModal();
  $("confirm-cancel").focus();
  return new Promise((resolve) => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "ok"), { once: true });
  });
}

async function perform(key, work) {
  const { session, pending } = state;
  if (pending.has(key) || unavailable()) return false;
  pending.add(key);
  render();
  let done = false;
  try {
    const message = await work(openSession());
    done = message != null;
    if (done && session === state.session) notify("ok", message);
  } catch (error) {
    if (session === state.session) {
      if (error.status === 401) rejectToken();
      else {
        notify("error", explain(error));
      }
    }
  }
  pending.delete(key);
  render();
  if (session === state.session) refresh();
  return done;
}

const findWorkload = (id) => state.data?.status.workloads.find((w) => w.workload_id === id);
const findLease = (id) => state.data?.status.leases.find((lease) => lease.lease_id === id);
const findReservation = (id) =>
  state.data?.status.reservations.find((r) => r.reservation_id === id);

const describe = (id) => {
  const workload = findWorkload(id);
  return { name: id, detail: workload ? `held by ${workload.owner}` : null };
};

const stopping = (ids) => ({ tone: "stop", heading: "Will stop", items: ids.map(describe) });

const dependants = (ids) => ({
  tone: "keep",
  heading: "Keeps running, but may stop working",
  items: ids.map(describe),
});

async function approveStart(name, plan, changed) {
  const running = state.data?.status.workloads.some((w) => w.spec_name === name);
  if (!linked() && !plan.victims.length && !running && !changed) return true;
  const reasons = [];
  if (changed) reasons.push("Memory use changed before it could start, so nothing was stopped.");
  if (running) reasons.push(`A copy of ${name} is already running, and this starts another one.`);
  reasons.push(
    plan.victims.length
      ? "There is not enough free memory, so other work has to stop first."
      : "Nothing has to stop to make room.",
  );
  return confirmAction({
    title: `Start ${running ? "another " : ""}${name}?`,
    text: reasons.join(" "),
    groups: [stopping(plan.victims), dependants(plan.dependants ?? [])],
    action: plan.victims.length ? "Stop these and start" : "Start",
  });
}

async function startApproved(api, name) {
  let changed = false;
  for (;;) {
    const plan = await api("POST", "plan", { workload: name });
    if (!plan.feasible) throw new Error(`Cannot start ${name}: ${plan.summary}`);
    if (!(await approveStart(name, plan, changed))) return null;
    try {
      return await api("POST", "leases", {
        workload: name,
        owner: OWNER,
        approved_victims: plan.victims,
      });
    } catch (error) {
      if (error.code !== "eviction_not_approved") throw error;
      changed = true;
    }
  }
}

$("choices").addEventListener("click", (event) => {
  const index = event.target.closest("[data-choice]")?.dataset.choice;
  if (index != null) $("placement").close(index);
});
$("placement-cancel").addEventListener("click", () => $("placement").close());

async function place(api, name) {
  const { selected, environments, session } = state;
  const { candidates } = await api(
    "POST",
    "placement",
    {
      environment: selected,
      workload: name,
    },
    { environment: "local" },
  );
  const usable = candidates.filter((plan) =>
    environments.some((item) => item.id === plan.environment && item.access !== "read"),
  );
  if (!usable.length) throw new Error(`No reachable machine can run ${name} with your access.`);
  const plan = await choose(
    $("placement"),
    $("choices"),
    name,
    environments,
    usable,
    state.snapshots,
  );
  if (!plan || state.session !== session) return null;
  const { environment, workload, reuse_id: id, victims, placement_group } = plan;
  const target = label(environments, environment);
  const group = (heading, tone, ids) => ({ heading, tone, items: ids.map((name) => ({ name })) });
  const left =
    plan.reuse || plan.limiting_pool == null
      ? ""
      : ` ${gibAvailable(plan.headroom_bytes)} of ${plan.limiting_pool} will be left on ${target}.`;
  const approved = await confirmAction({
    environment,
    title: plan.reuse ? `Use ${workload}?` : `Start ${workload}?`,
    text:
      (plan.reuse
        ? `Open ${id}. Its existing lease stays with its owner.`
        : victims.length
          ? "These workloads have to stop to make room."
          : "Nothing has to stop to make room.") + left,
    groups: [
      group("Will stop", "stop", victims),
      group("Keeps running, but may stop working", "keep", plan.dependants ?? []),
    ],
    look: victims.length ? "danger" : "primary",
    action: plan.reuse
      ? "Open running workload"
      : victims.length
        ? "Stop these and start"
        : "Start",
  });
  if (!approved || state.session !== session || unavailable()) return null;
  if (plan.reuse) {
    const found = await api("GET", `workloads/${segment(id)}`, undefined, { environment });
    const live = found.workload;
    if (live.workload_id !== id || live.spec_name !== workload || live.state !== "running") {
      throw new Error(`${id} is no longer running on ${target}. Check placement again.`);
    }
    await selectEnvironment(environment);
    if (state.selected === environment && state.data) showDetail(workload, id);
    return null;
  }
  try {
    const result = await api(
      "POST",
      "leases",
      {
        workload,
        owner: OWNER,
        approved_victims: victims,
        placement_group,
      },
      { environment },
    );
    const started = `Started ${result.workload_id} on ${target}.`;
    if (environment === selected || state.session !== session) return started;
    await selectEnvironment(environment);
    if (state.selected === environment) notify("ok", started);
    return null;
  } catch (error) {
    if (error.code === "eviction_not_approved") {
      throw new Error(`The plan on ${target} changed. Nothing stopped. Check placement again.`);
    }
    if (error.code !== "peer_busy" && (!error.status || error.status >= 500)) {
      throw new Error(
        `Launch outcome unknown. Check ${target} for ${workload} before trying again.`,
      );
    }
    throw error;
  }
}

const actions = {
  async start(api, name) {
    if (linked() && state.data.profiles.find((item) => item.name === name)?.placement_group) {
      return place(api, name);
    }
    const result = await startApproved(api, name);
    if (!result) return null;
    const stopped = result.evicted.length
      ? ` Stopped to make room: ${result.evicted.join(", ")}.`
      : "";
    return `Started ${result.workload_id}.${stopped}`;
  },

  async stop(api, id) {
    const workload = findWorkload(id);
    if (!workload?.lease_id) return null;
    const approved = await confirmAction({
      title: `Stop ${workload.spec_name}?`,
      text: `This releases the lease held by ${workload.owner} and stops ${id}.`,
      groups: [dependants(workload.dependants)],
      action: "Stop workload",
    });
    if (!approved) return null;
    const result = await api("DELETE", `leases/${segment(workload.lease_id)}`, {
      owner: workload.owner,
    });
    return `${id} is ${result.state}.`;
  },

  async evict(api, id) {
    const workload = findWorkload(id);
    if (!workload) return null;
    const profile = state.data.profiles.find((p) => p.name === workload.spec_name);
    const pinned = profile?.evictable === false;
    const approved = await confirmAction({
      title: `Evict ${workload.spec_name}?`,
      text:
        `This stops ${id} as the operator. ${workload.owner} loses its lease without being asked.` +
        (pinned ? " It is configured never to be evicted automatically." : ""),
      groups: [dependants(workload.dependants)],
      action: "Evict workload",
    });
    if (!approved) return null;
    const result = await api("POST", `workloads/${segment(id)}/stop`, { wait: true });
    return `${id} is ${result.state}.`;
  },

  async renew(api, id) {
    const lease = findLease(id);
    if (!lease) return null;
    await api("POST", `leases/${segment(id)}/renew`, { owner: lease.owner });
    return `Renewed ${id}.`;
  },

  async release(api, id) {
    const lease = findLease(id);
    if (!lease) return null;
    const workload = findWorkload(lease.workload_id);
    const approved = await confirmAction({
      title: "Release this lease?",
      text: `${lease.owner} loses ${id}, and ${lease.workload_id} stops.`,
      groups: [dependants(workload?.dependants ?? [])],
      action: "Release and stop",
    });
    if (!approved) return null;
    const result = await api("DELETE", `leases/${segment(id)}`, { owner: lease.owner });
    return `Released ${id}. ${result.workload_id} is ${result.state}.`;
  },

  async "release-reservation"(api, id) {
    const reservation = findReservation(id);
    if (!reservation) return null;
    const approved = await confirmAction({
      title: "Release this reservation?",
      text:
        `The ${gib(reservation.bytes)} set aside for ${reservation.owner} become available to ` +
        "other work. The job using them, if any, keeps running.",
      action: "Release reservation",
    });
    if (!approved) return null;
    await api("DELETE", `reservations/${segment(id)}`, { owner: reservation.owner });
    return `Released ${id}.`;
  },

  async drain(api) {
    const { leases, reservations } = state.data.status;
    const agreed = await confirmAction({
      title: `Drain ${state.data.status.pools.length > 1 ? "all pools" : "the pool"}?`,
      text:
        "This stops every leased workload and releases every reservation, whoever holds them. " +
        "New work is refused until that is done.",
      groups: [
        {
          tone: "stop",
          heading: "Leases to release",
          items: leases.map((l) => ({ name: l.workload_id, detail: `held by ${l.owner}` })),
        },
        {
          tone: "stop",
          heading: "Reservations to release",
          items: reservations.map((r) => ({
            name: r.reservation_id,
            detail: `${gib(r.bytes)}, held by ${r.owner}`,
          })),
        },
      ],
      action: "Drain everything",
    });
    if (!agreed) return null;
    const approved = [
      ...leases.map((l) => l.lease_id),
      ...reservations.map((r) => r.reservation_id),
    ];
    const result = await api("POST", "drain", { close: false, approved }).catch((error) => {
      if (error.code !== "drain_not_approved") throw error;
      throw new Error(
        "Nothing was drained: there are new leases or reservations since you were asked. " +
          "Press Drain again to see them.",
      );
    });
    if (!result.ok) {
      const failures = result.errors.map((e) => `${e.kind} ${e.id}: ${e.message}`);
      throw new Error(["The drain did not finish:", ...failures].join("\n"));
    }
    return (
      `Drained. Stopped ${result.stopped_workloads.length} workloads and released ` +
      `${result.released_reservations.length} reservations.`
    );
  },

  async optimise(api) {
    const plan = await api("POST", "optimise/plan");
    const evicted = plan.reclaim.map((found) => found.workload_id);
    const affected = new Set(plan.reclaim.flatMap((found) => found.dependants));
    for (const id of evicted) affected.delete(id);
    const amounts = (frees) =>
      Object.entries(frees)
        .map(([pool, bytes]) => `${gib(bytes)} of ${pool}`)
        .join(" and ");
    const total = amounts(plan.frees);
    const unknown = plan.kept.filter((item) =>
      item.reason.startsWith("not known to be idle"),
    ).length;
    const count = plan.kept.length;
    const kept = count
      ? `${count} workload${count === 1 ? "" : "s"} kept`
      : "No workloads to optimise";
    const approved = await confirmAction({
      title: evicted.length ? `Free ${total}?` : kept,
      metricsHelp: unknown > 0,
      text: !evicted.length
        ? unknown
          ? `Use not known for ${unknown}. Add or check [workloads.metrics] on the daemon. Only proven idle workloads can be freed.`
          : count
            ? "These workloads are in use or protected."
            : "No workloads were offered."
        : readOnly()
          ? `Nothing stops. ${READ_ONLY}`
          : "Each workload is checked again first. One that was used in the meantime is not touched.",
      groups: [
        {
          tone: "stop",
          heading: "Will be evicted",
          items: plan.reclaim.map((found) => ({
            name: found.workload_id,
            detail: `idle for ${duration(found.idle_s)}, held by ${found.owner}`,
            gain: `frees ${amounts(found.frees)}`,
          })),
        },
        dependants([...affected]),
        {
          tone: "calm",
          heading: "Not touched",
          items: plan.kept.map((kept) => ({ name: kept.workload_id, detail: kept.reason })),
        },
      ],
      action: evicted.length && !readOnly() ? "Evict idle workloads" : null,
      look: "primary",
    });
    if (!approved) return null;
    const result = await api("POST", "optimise/apply", { plan_id: plan.plan_id });
    const lines = (found) => found.map((each) => `${each.workload_id}: ${each.reason}`);
    const outcome = [
      result.stopped.length ? `Evicted ${result.stopped.join(", ")}.` : null,
      ...(result.skipped.length ? ["Not touched:", ...lines(result.skipped)] : []),
    ].filter(Boolean);
    if (result.failed.length) {
      const left = ["Told to stop, but the memory still counts as taken:", ...lines(result.failed)];
      throw new Error([...left, ...outcome].join("\n"));
    }
    return outcome.join("\n");
  },

  async reserve(api, body) {
    if (body.evict) {
      const used = state.data.status.workloads.filter((w) => w.dependants.length);
      const approved = await confirmAction({
        title: "Reserve and stop workloads if needed?",
        text:
          `If ${gib(body.bytes)} are not free, the daemon stops lower-priority workloads, ` +
          "whoever holds them.",
        groups: [
          {
            tone: "keep",
            heading: "In use by others",
            items: used.map((w) => ({
              name: w.workload_id,
              detail: `used by ${w.dependants.join(", ")}`,
            })),
          },
        ],
        action: "Reserve",
      });
      if (!approved) return null;
    }
    const { reservation, evicted } = await api("POST", "reservations", body);
    const stopped = evicted.length ? ` Stopped to make room: ${evicted.join(", ")}.` : "";
    return `Reserved ${gib(reservation.bytes)} as ${reservation.reservation_id}.${stopped}`;
  },
};

function act(event) {
  const target = event.target.closest("[data-action]");
  if (!target) return;
  const { action, id, key } = target.dataset;
  perform(key, async (api) => {
    const { session } = state;
    await refresh();
    if (session !== state.session || unavailable() || readOnly()) return null;
    return actions[action](api, id);
  });
}

$("main").addEventListener("click", act);
$("detail").addEventListener("click", act);

for (const area of ["cards", "graph", "detail-body"]) $(area).addEventListener("click", openDetail);
$("graph").addEventListener("keydown", (event) => {
  const onNode = event.target.getAttribute("role") === "button";
  if (!onNode || !["Enter", " "].includes(event.key)) return;
  event.preventDefault();
  openDetail(event);
});
$("detail").addEventListener("close", () => {
  if ($("detail").open) return;
  state.detail = null;
  $("notices").append(...$("detail-notices").children);
});
$("detail-close").addEventListener("click", () => $("detail").close());

$("retry").addEventListener("click", () => refresh());

function focusOn(event) {
  const id = event.target.closest("[data-node]")?.dataset.node ?? null;
  if (id === state.focus) return;
  state.focus = id;
  render();
}

$("graph").addEventListener("pointerover", focusOn);
$("graph").addEventListener("pointerleave", () => {
  state.focus = null;
  render();
});

const shareOf = (event, chart) => {
  const box = chart.getBoundingClientRect();
  return (event.clientX - box.left) / box.width;
};

function readout(event) {
  const chart = event.target.closest("[data-history]");
  const found = chart && readAt(chart, shareOf(event, chart));
  $("readout").hidden = !found;
  if (!found) return;
  const box = chart.getBoundingClientRect();
  $("readout").textContent = found.text;
  $("readout").style.left = `${box.left + found.left * box.width}px`;
  $("readout").style.top = `${box.top + found.top * box.height}px`;
}

$("main").addEventListener("pointermove", readout);
$("main").addEventListener("pointerleave", () => ($("readout").hidden = true));

patch($("about-open"), [icon("settings")]);
for (const name of ["about", "detail"]) {
  $(name).addEventListener("click", (event) => {
    if (event.target === $(name)) $(name).close();
  });
}
$("unlock-help").textContent = CONTROL_HELP;
$("access-level").addEventListener("click", () => {
  $("about").showModal();
  if (readOnly()) $("control-token").focus();
});
$("metrics-help").addEventListener("click", () => {
  $("confirm").close();
  $("about").showModal();
  $("about").querySelector(".links a").focus();
});
let unlockAttempt = 0;
$("about").addEventListener("close", () => {
  unlockAttempt += 1;
  $("control-token").value = "";
  $("unlock-error").textContent = "";
});
$("unlock-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const candidate = $("control-token").value.trim();
  $("control-token").value = "";
  const attempt = ++unlockAttempt;
  const session = state.session;
  $("unlock-error").textContent = "Checking access…";
  const valid = !candidate.includes(",") && /^[\x20-\x7e]{16,}$/.test(candidate);
  const found = valid ? await send(candidate, "GET", "about").catch(() => null) : null;
  if (session !== state.session || attempt !== unlockAttempt || !$("about").open) return;
  if (found?.access !== "control") {
    $("unlock-error").textContent =
      (found?.access === "read"
        ? "That is a read-only token. "
        : "Could not verify full control. ") + CONTROL_HELP;
    return;
  }
  endSession({ locked: false });
  sessionStorage.setItem(TOKEN_KEY, candidate);
  refresh();
});
$("about-open").addEventListener("click", () => $("about").showModal());
$("about-close").addEventListener("click", () => $("about").close());

for (const name of ["optimise", "drain"]) {
  $(name).addEventListener("click", () =>
    perform(name, async (api) => {
      const { session } = state;
      await refresh();
      if (session !== state.session || unavailable()) return null;
      return actions[name](api);
    }),
  );
}

$("reserve-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const body = {
    pool: $("reserve-pool").value,
    bytes: Math.round(Number($("reserve-size").value) * GIB),
    ttl_s: Number($("reserve-minutes").value) * 60,
    owner: $("reserve-owner").value,
    evict: $("reserve-evict").checked,
  };
  const label = $("reserve-label").value.trim();
  if (label) body.label = label;
  if (await perform("reserve", (api) => actions.reserve(api, body))) {
    $("reserve-size").value = "";
    $("reserve-label").value = "";
    $("reserve-evict").checked = false;
  }
});

$("confirm-ok").addEventListener("click", () => $("confirm").close("ok"));
$("confirm-cancel").addEventListener("click", () => $("confirm").close());

$("login-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const token = $("token").value.trim();
  if (token.includes(",") || !/^[\x20-\x7e]{16,}$/.test(token)) {
    $("login-error").textContent =
      "Paste one token of at least 16 plain characters, without commas.";
    return;
  }
  sessionStorage.setItem(TOKEN_KEY, token);
  $("token").value = "";
  $("login-error").textContent = "";
  state.session += 1;
  state.locked = false;
  render();
  refresh();
});

$("clear-token").addEventListener("click", () => {
  endSession({ locked: false });
  refresh();
});

$("refresh").addEventListener("click", () => {
  if (!state.locked) refresh();
});

$("auto-refresh").addEventListener("change", (event) => {
  render();
  if (event.target.checked && !state.locked) refresh();
});

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && $("auto-refresh").checked && !state.locked) refresh();
});

setInterval(render, 1000);
poll();
