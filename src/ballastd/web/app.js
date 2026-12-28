import { autoBar, autoWarning, optimiseView } from "./advise.js";
import { forget, icon, readAt, record, sparkline } from "./charts.js";
import { detailView, partOf, partView, recordDetail, subject } from "./detail.js";
import {
  cardClicked,
  choose,
  fleetModel,
  label,
  navigation,
  readable,
} from "./environments.js";
import { liveView, recordLive } from "./live.js";
import { accessName, fleetActions, machinesSection, proposalCard, trouble } from "./machines.js";
import { fleetView } from "./map.js";
import { pairing } from "./pairing.js";
import { phonePairing } from "./phone.js";
import { recorderPanel } from "./recorder.js";
import { suggestions } from "./suggestions.js";
import { signIn, takeSignIn } from "./signin.js";
import { introduction } from "./tour.js";
import { advancedPanel } from "./advanced.js";
import { startView } from "./start.js";
import { duration, gib, gibAvailable, h, patch } from "./dom.js";
import { levelOf, pick, poolCard, STRAINED, strain, unpick } from "./memory.js";
import { chip, holderText, ownerFor } from "./owners.js";
import { readinessText, startingSoon } from "./starting.js";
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
import { coverageText, identityLines, ownershipPanel } from "./ownership.js";
import { pending as pendingTuning, position, problemOf, tuningView, valueAt } from "./tuning.js";

const TOKEN_KEY = "ballastd.token";
const SIGNED_IN_KEY = "ballastd.signed-in";
const POLL_MS = 3000;
const STARTING_POLL_MS = 1000;
const RECORDER_POLL_MS = 30000;
const READ_TIMEOUT_MS = 10000;
const SIGNED_MS = 1500;
const GIB = 2 ** 30;

const phone = matchMedia("(max-width: 40rem)");

const $ = (id) => document.getElementById(id);

const state = {
  session: 0,
  selected: null,
  reserveOwner: "web-ui",
  environments: [],
  inbound: [],
  links: null,
  signing: null,
  phone: false,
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
    const given = error.details ?? [];
    const details = given.filter((d) => d.loc).map((d) => `${d.loc.join(".")}: ${d.msg}`);
    super([error.message ?? `HTTP ${status}`, ...details].join("\n"));
    this.status = status;
    this.code = error.code ?? null;
    this.reason = given[0]?.reason ?? null;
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
  "To unlock full control, click the ballastd tray icon on the computer that runs this ballastd, " +
  "choose Open dashboard, and confirm the 6-digit number shown there.";
const TOKEN_HELP =
  "Paste one control token that you were given, without its name or any comma, or sign in from the tray.";
const PAIR_AGAIN = "On your computer, open Settings and choose Pair phone for a new code.";
const READ_ONLY = `Your token is read-only. ${CONTROL_HELP}`;

const linked = () => state.environments.length > 1;
const machine = (id = state.selected) => label(state.environments, id);
const localName = () => state.environments.find(({ id }) => id === "local")?.name;
const who = () => ({
  machine: linked() ? machine() : (state.data?.status.display_name ?? null),
  known: [...state.environments, ...state.inbound].map(({ name }) => name),
});
const readOnly = () => state.about?.access === "read";
const accessHelp = () =>
  state.selected === "local"
    ? READ_ONLY
    : "Read-only access. Control needs both a dashboard control token and approval on the target.";
const unavailable = () => Boolean(state.offline || state.data?.status.sweep_stale);

const mayLink = () => {
  const local = state.environments.find(({ id }) => id === "local");
  return local != null && local.access !== "read";
};

const segment = (value) => encodeURIComponent(value);

function explain(error) {
  if (error.lacksScope) return `Not allowed. ${READ_ONLY}`;
  if (error.status === 403 && /^origin/.test(error.message)) {
    return `Not allowed: ${error.message}\nThe origin of this page is ${location.origin}`;
  }
  return error.message;
}

const elapsed = () => (performance.now() - state.receivedAt) / 1000;
const ticking = () => (state.offline ? 0 : elapsed());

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
  h(
    "tr",
    { "data-key": "empty", role: "row" },
    h("td", { colspan: columns, class: "empty", role: "cell" }, text),
  );

const cell = (label, attributes, ...children) =>
  h("td", { role: "cell", "data-label": label, ...attributes }, ...children);

function topologyName(pools) {
  const kinds = new Set(pools.map((pool) => pool.kind));
  if (kinds.has("unified")) return "Unified memory (UMA)";
  if (kinds.has("vram")) return "Discrete GPU (separate VRAM and RAM)";
  return "System RAM only";
}

const taken = ({ capacity_bytes: size, headroom_bytes: left }) =>
  size == null || left == null ? null : Math.max(0, size - left);

function poolChart(pool) {
  if (pool.observed_available_bytes == null || pool.capacity_bytes == null) return null;
  const usable = pool.capacity_bytes - pool.floor_bytes;
  return h(
    "div",
    { class: "hero-chart", "data-key": "chart" },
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
  );
}

function poolView(pool, status, profiles) {
  const age = status.last_sweep_age_s;
  return poolCard(pool, status, profiles, {
    title: linked() ? `${machine()} · ${pool.pool}` : pool.pool,
    age: age == null ? null : age + elapsed(),
    old: status.sweep_stale || status.last_sweep_error != null,
    later: ticking(),
    chart: poolChart(pool),
  });
}

function memoryCell(label, charges, amounts, missing = "\u2013") {
  const domains = Object.keys(charges);
  return cell(
    label,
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
    { "data-key": `profile:${profile.name}`, role: "row" },
    cell("Workload", null, h("div", null, profile.name)),
    cell("State", null, badge(null, ending)),
    cell("Driver", null, profile.driver),
    memoryCell("Declared memory", profile.charges, profile.charges),
    memoryCell("Observed memory", profile.charges, {}),
    cell("Actions", null, h("div", { class: "actions" }, startButton(profile))),
  );
}

function activeRow(workload, profile, first) {
  const id = workload.workload_id;
  return h(
    "tr",
    { "data-key": `workload:${id}`, role: "row" },
    cell(
      "Workload",
      null,
      h("div", null, workload.spec_name),
      h("div", { class: "id soft" }, id),
      h("div", { class: "soft" }, `Held by ${holderText(workload.owner, who())}`),
    ),
    cell(
      "State",
      null,
      badge(workload, null, ticking()),
      workload.readiness
        ? h("div", { class: "soft", title: workload.readiness }, readinessText(workload))
        : null,
    ),
    cell("Driver", null, profile?.driver ?? "Profile removed"),
    memoryCell("Declared memory", workload.charges, workload.charges),
    memoryCell("Observed memory", workload.charges, workload.usage, "Not measured"),
    cell("Actions", null, h("div", { class: "actions" }, activeButtons(workload, profile, first))),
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
    { "data-key": lease.lease_id, role: "row" },
    cell("Lease", { class: "id" }, lease.lease_id),
    cell("Workload", { class: "id" }, lease.workload_id),
    cell("Held by", null, chip(lease.owner, who())),
    cell(
      "Expires",
      null,
      h("div", { class: "expiry" }, expiry(lease.expires_in_s)),
      timers.length ? h("div", { class: "soft" }, timers.join(", ")) : null,
    ),
    cell(
      "Actions",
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
    { "data-key": id, role: "row" },
    cell(
      "Reservation",
      null,
      h("div", { class: "id" }, id),
      reservation.label ? h("div", { class: "soft" }, reservation.label) : null,
    ),
    cell("Pool", null, reservation.pool),
    cell(
      "Held by",
      null,
      chip(reservation.owner, who()),
      "identity" in reservation ? identityLines(reservation.identity) : null,
    ),
    cell("Requested", { class: "num" }, gib(reservation.bytes)),
    cell(
      "Still held",
      { class: "num" },
      h("div", null, gib(reservation.debt_bytes)),
      h("div", { class: "soft" }, target),
    ),
    cell("Expires", { class: "expiry" }, expiry(reservation.expires_in_s)),
    cell(
      "Actions",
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
  } else if (strain(status.psi) >= STRAINED) {
    add(
      "warning",
      "Memory is getting tight: programs keep waiting for it. New starts stop if this goes on.",
    );
  }
  for (const pool of status.pools) {
    if (levelOf(pool, status) !== "over") continue;
    const short =
      pool.headroom_bytes < 0 ? ` ${gib(-pool.headroom_bytes)} more is promised than is free.` : "";
    add("critical", `Pool ${pool.pool} is overcommitted.${short}`);
  }
  if (status.measurement_problem) {
    add("warning", `The last reading was incomplete: ${status.measurement_problem}`);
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
  if (state.signing != null) return ["connecting", "Signing in"];
  if (state.locked) return ["locked", "Token needed"];
  if (state.offline) return ["offline", "Offline"];
  if (!state.data && state.selected !== "all") return ["connecting", "Connecting"];
  return $("auto-refresh").checked ? ["live", "Live"] : ["paused", "Paused"];
}

function setText(element, text) {
  if (element.textContent !== text) element.textContent = text;
}

const UNREADABLE = "This machine gave an answer that cannot be shown. Is its ballastd up to date?";
const LOCAL_DOWN =
  "On the computer that runs it, open the ballastd tray and choose Start, or run: ballast service start.";
const RETRY = "This page keeps trying.";
const NO_RETRY = "Auto-refresh is off, so press Try now.";

function render() {
  const { data } = state;
  const all = state.selected === "all";
  const add = Boolean(state.links?.enabled && mayLink());
  const items = fleetModel(state);
  navigation($("environments"), $("fleet"), {
    ...state,
    items,
    add,
    listed: fleet.listed(),
  });
  fleet.draw({
    all,
    items,
    links: state.links,
    canControl: mayLink(),
    pairs: state.links?.introducible?.length ?? 0,
  });
  ideas.draw();
  renderMachines();
  const [name, text] = connection();
  $("connection").dataset.state = name;
  setText($("connection"), text);
  $("age").textContent = data && !state.locked ? `updated ${duration(elapsed())} ago` : "";
  $("login").hidden = !state.locked || state.signing != null;
  $("signing").hidden = state.signing == null;
  $("main").hidden = !data;
  $("loading").hidden = Boolean(all || data || state.locked || state.offline);
  $("unreachable").hidden = !state.offline || state.locked;
  if (state.offline) {
    const { reason, status } = state.offline;
    const known = reason && linked() ? trouble(reason, machine()) : null;
    const title = known?.title ?? (data ? "Connection lost" : "The daemon does not answer");
    const sentences = [
      known?.todo ?? explain(state.offline),
      known || status ? null : LOCAL_DOWN,
      data ? "Everything below is the last known state." : null,
      $("auto-refresh").checked ? RETRY : NO_RETRY,
    ];
    $("fix").hidden = !known;
    setText($("unreachable-title"), title);
    setText($("unreachable-text"), sentences.filter(Boolean).join(" "));
  }
  $("main").classList.toggle("stale", state.offline != null);
  $("clear-token").hidden = sessionStorage.getItem(TOKEN_KEY) == null;
  $("access-level").hidden = !data;
  $("unlock-form").hidden = !readOnly();
  $("phone-open").disabled = state.locked;
  $("machine").textContent = all ? "All machines" : linked() ? machine() : "";
  if (!data) {
    $("version").textContent = "";
    $("example").hidden = true;
  }
  renderDetail();
  renderAdvanced();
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
      "start",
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
  const firstRun = state.selected === "local" ? startView(status, profiles) : [];
  patch($("start"), firstRun);
  $("start-guide").hidden = !firstRun.length;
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
    status.pools.map((pool) => poolView(pool, status, profiles)),
  );
  fit($("pools"));
  patch($("activity"), activityTiles(activity?.host));
  $("activity-section").hidden = $("activity").children.length === 0;
  patch(
    $("cards"),
    workloadCards(status, profiles, activity, {
      startButton,
      activeButtons: endButtons,
      machine: linked() ? machine() : null,
      who: who(),
      later: ticking(),
    }),
  );
  fit($("cards"));
  patch(
    $("graph"),
    graph(status, profiles, {
      focus: state.focus,
      compact: phone.matches,
      who: who(),
      later: ticking(),
    }),
  );
  patch($("workloads"), workloadRows(data));
  patch(
    $("leases"),
    status.leases.length ? status.leases.map(leaseRow) : [emptyRow(5, "No active leases.")],
  );
  renderOwnership(status);
  renderLive();
  renderRecorder();
  patch(
    $("reservations"),
    status.reservations.length
      ? status.reservations.map(reservationRow)
      : [emptyRow(7, "No active reservations.")],
  );
  const mine = ownerFor(state.selected, localName());
  if ($("reserve-owner").value === state.reserveOwner) $("reserve-owner").value = mine;
  state.reserveOwner = mine;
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
  const localAuto = state.selected === "local" && status.auto_optimise != null;
  $("auto-optimise").hidden = !localAuto;
  $("auto-optimise").dataset.mode = localAuto ? status.auto_optimise : "off";
  const autoLocked = readOnly() || unavailable() || state.pending.has("auto");
  patch($("auto-optimise"), localAuto ? autoBar(status, autoLocked) : []);
  renderTuning(localAuto && status.auto_settings != null);
  const events = localAuto ? status.auto_history ?? [] : [];
  $("auto-history").hidden = !events.length;
  patch($("auto-events"), events.map((event) => h("li", null, event)));
  $("drain").disabled = readOnly() || unavailable();
  $("drain").setAttribute("aria-disabled", String(state.pending.has("drain")));
  $("drain").title = readOnly() ? accessHelp() : DRAIN_TIP;
}

const fit = (area) => {
  for (const fill of area.querySelectorAll("[data-fill]")) {
    fill.style.width = `${fill.dataset.fill}%`;
  }
  for (const part of area.querySelectorAll("[data-share]")) {
    part.style.flexGrow = part.dataset.share;
  }
  for (const part of area.querySelectorAll("[data-wide]")) {
    part.style.width = `${part.dataset.wide}%`;
  }
  for (const part of area.querySelectorAll("[data-at]")) {
    part.style.left = `${part.dataset.at}%`;
  }
};

const tuning = { session: null, found: null, draft: {} };
const owners = { session: null, panel: null };
const live = { session: null, found: null, busy: false };
const recorder = { session: null, panel: null, readAt: 0 };

function lockedText(saving) {
  if (saving) return "Saving\u2026";
  return readOnly()
    ? accessHelp()
    : "No current figures from ballastd, so nothing can be changed now.";
}

const guard = { session: null, panel: null };

function renderAdvanced() {
  if (guard.session !== state.session) {
    guard.session = state.session;
    guard.panel.forget();
  }
  if (!$("about").open) return;
  const saving = state.pending.has("guard");
  const refused = !mayLink() || (state.selected === "local" && readOnly());
  const locked = refused || unavailable() || saving;
  const words = !saving && refused ? READ_ONLY : lockedText(saving);
  const commit = state.selected === "local" ? (state.data?.status.commit ?? null) : null;
  const known = state.selected === "local" || commit != null;
  guard.panel.render({ locked, lockedText: words, commit, known });
}

function renderOwnership(status) {
  $("reservations-coverage").textContent = coverageText(status.reservation_coverage);
  if (owners.session !== state.session) {
    owners.session = state.session;
    owners.panel.forget();
  }
  const saving = state.pending.has("ownership");
  owners.panel.render(state.selected === "local" && status.reservation_coverage != null, {
    locked: readOnly() || unavailable() || saving,
    lockedText: lockedText(saving),
  });
}

function renderLive() {
  if (live.session !== state.session) Object.assign(live, { session: state.session, found: null });
  const offered = state.selected === "local" && live.found != null;
  $("live-section").hidden = !offered;
  if (offered) patch($("live"), liveView(live.found));
}

async function refreshLive(api) {
  if (live.busy || state.selected !== "local") return;
  live.busy = true;
  const { session } = state;
  try {
    const found = await api("GET", "host/live");
    if (session !== state.session) return;
    recordLive(found, record);
    live.found = found;
  } catch {
    if (session === state.session) live.found = null;
  } finally {
    live.busy = false;
    if (session === state.session && state.data) renderLive();
  }
}

function renderRecorder() {
  if (recorder.session !== state.session) {
    Object.assign(recorder, { session: state.session, readAt: performance.now() });
    recorder.panel.forget();
  }
  const offered = state.selected === "local";
  $("recorder-section").hidden = !offered;
  recorder.panel.render(offered);
  if (!offered || performance.now() - recorder.readAt < RECORDER_POLL_MS) return;
  recorder.readAt = performance.now();
  recorder.panel.refresh();
}

function renderTuning(offered) {
  $("auto-advanced").hidden = !offered;
  if (tuning.session !== state.session) {
    Object.assign(tuning, { session: state.session, found: null, draft: {} });
    $("auto-advanced").open = false;
  }
  if (!offered) return;
  const { found, draft } = tuning;
  const rooms = state.data.status.pools
    .filter((pool) => pool.admissible_bytes != null && pool.capacity_bytes)
    .map((pool) => (100 * pool.admissible_bytes) / pool.capacity_bytes);
  const saving = state.pending.has("tuning");
  const locked = readOnly() || unavailable() || saving;
  const view = { locked, lockedText: lockedText(saving), rooms };
  patch($("auto-tuning"), tuningView(found, draft, view));
  fit($("auto-tuning"));
  const changed = found?.settings.filter(({ source }) => source === "saved").length ?? 0;
  $("auto-changed").hidden = !changed;
  $("auto-changed").textContent = `${changed} changed`;
}

function fillTuning() {
  const settings = tuning.found?.settings ?? [];
  for (const input of $("auto-tuning").querySelectorAll("[data-tune]")) {
    const setting = settings.find(({ name }) => name === input.dataset.tune);
    input.value = tuning.draft[setting.name] ?? String(setting.value);
  }
  for (const input of $("auto-tuning").querySelectorAll("[data-slide]")) {
    const setting = settings.find(({ name }) => name === input.dataset.slide);
    input.value = String(position(setting, Number(tuning.draft[setting.name] ?? setting.value)));
  }
}

function takeTuning(found) {
  tuning.found = found;
  tuning.draft = {};
  renderTuning(true);
  fillTuning();
}

function renderMachines() {
  const pending = mayLink() ? (state.links?.dashboards ?? []).filter((item) => !item.access) : [];
  const proposals = mayLink() ? (state.links?.proposals ?? []) : [];
  patch($("requests"), [
    ...proposals.map((proposal) => proposalCard(proposal, state.links.name, state.links.listener?.fingerprint)),
    ...pending.map(({ fingerprint, name }) =>
      h(
        "article",
        { class: "request-line", "data-key": fingerprint },
        h("span", { class: "request-dot", "aria-hidden": "true" }),
        h("p", null, h("strong", null, name || "A dashboard"), " asks to see this machine."),
        h("code", { class: "soft" }, `${fingerprint.slice(0, 4)} ${fingerprint.slice(4, 8)} …`),
        h(
          "button",
          {
            type: "button",
            class: "primary",
            "data-machine": "review",
            "data-id": fingerprint,
          },
          "Compare keys",
        ),
      ),
    ),
  ]);
  if (!$("about").open) return;
  patch($("machines"), machinesSection(state.links, mayLink() ? "control" : "read"));
}

async function refreshLinks() {
  if (!mayLink()) return;
  const { session } = state;
  const found = await openSession()("GET", "links", undefined, { environment: "local" }).catch(
    () => null,
  );
  if (session !== state.session || !found) return;
  state.links = found;
  render();
}

function renderDetail() {
  const { data, detail, activity } = state;
  if (!data || !detail) return;
  if (detail.part) {
    const { title, body } = partView(data, detail.part, {
      later: ticking(),
      who: who(),
      release: ({ reservation_id: id }) =>
        button("release-reservation", id, "Release", { tone: "danger" }),
    });
    setText($("detail-title"), linked() ? `${title} · ${machine()}` : title);
    patch($("detail-body"), body);
    fit($("detail-body"));
    return;
  }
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
    who: who(),
    since: ticking(),
  });
  patch($("detail-body"), view);
  fit($("detail-body"));
}

async function refreshDetail(api) {
  const { detail, data } = state;
  if (detail?.part) return;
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

function openPart(event) {
  const segment = event.target.closest("[data-seg]")?.dataset.seg;
  const part = segment && state.data && partOf(state.data, segment);
  if (!part) return;
  if (part.kind === "workload") {
    const { workloads } = state.data.status;
    const workload = workloads.find((each) => each.workload_id === part.id);
    if (workload) showDetail(workload.spec_name, part.id);
    return;
  }
  state.detail = { part };
  $("detail-body").replaceChildren();
  renderDetail();
  if (!$("detail").open) $("detail").showModal();
}

function notify(level, text) {
  const dismiss = h("button", { type: "button" }, "Dismiss");
  const notice = h("div", { class: "notice", "data-level": level }, h("span", null, text), dismiss);
  dismiss.addEventListener("click", () => notice.remove());
  const place = ["detail", "about"].find((id) => $(id).open);
  const area = $(place ? `${place}-notices` : "notices");
  if (level === "ok") {
    for (const old of [...area.children]) if (old.dataset.level === "ok") old.remove();
  }
  area.append(notice);
  while (area.children.length > 3) area.firstChild.remove();
  if (level === "ok") setTimeout(() => notice.remove(), 6000);
}

const LOOPBACK = new Set(["127.0.0.1", "localhost", "[::1]"]);

const whichDaemon = () =>
  LOOPBACK.has(location.hostname)
    ? `${location.host} always means the computer you are using now. So this is the ballastd of this computer, and it has its own token, different from your other machines.`
    : `This is the ballastd at ${location.host}. It has its own token, different from your other machines.`;

function endSession({ locked, message = "", selected = null, phone = false }) {
  state.selected = selected;
  fleet.reset();
  if (selected == null) {
    ideas.reset();
    state.inbound = [];
    state.environments = [];
    state.snapshots.clear();
    sessionStorage.removeItem(TOKEN_KEY);
    sessionStorage.removeItem(SIGNED_IN_KEY);
    state.links = null;
  }
  state.signing = null;
  state.phone = phone;
  pair.close();
  handset.close();
  tour.close();
  if ($("placement").open) $("placement").close();
  $("choices").replaceChildren();
  $("readout").hidden = true;
  state.session += 1;
  state.pending = new Set();
  state.locked = locked;
  unpick();
  state.about = null;
  state.activity = null;
  state.focus = null;
  forget();
  state.offline = null;
  state.data = null;
  $("token").value = "";
  $("login-error").textContent = message;
  $("login-where").textContent = whichDaemon();
  $("login-where").hidden = phone;
  $("login-way").hidden = phone;
  if ($("confirm").open) $("confirm").close();
  if ($("about").open) $("about").close();
  state.detail = null;
  if ($("detail").open) $("detail").close();
  $("notices").replaceChildren();
  $("detail-notices").replaceChildren();
  $("about-notices").replaceChildren();
  render();
  if (locked) focusLogin();
}

function focusLogin() {
  if (state.phone) $("login-title").focus();
  else $($("login-advanced").open ? "token" : "login-summary").focus();
}

const ENDED = "Your sign-in has ended: it lasts 12 hours, or until ballastd restarts.";

function rejectToken() {
  const signed = sessionStorage.getItem(SIGNED_IN_KEY);
  const phone = signed === "phone";
  const message = phone
    ? `${ENDED} ${PAIR_AGAIN}`
    : signed != null
      ? `${ENDED} Open the dashboard from the tray again.`
      : sessionStorage.getItem(TOKEN_KEY) != null
        ? "This ballastd did not accept the token. Each machine has its own."
        : "";
  endSession({ locked: true, message, phone });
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

for (const id of ["environments", "fleet", "machine-panel", "sheet-body"]) {
  $(id).addEventListener("click", (event) => {
    const selected = event.target.closest("[data-environment]")?.dataset.environment;
    if (selected) selectEnvironment(selected);
  });
}

$("fleet").addEventListener("click", (event) => {
  const selected = cardClicked(event);
  if (selected) selectEnvironment(selected);
});

async function sample(api, environment, issued) {
  const prior = state.snapshots.get(environment);
  const { session } = state;
  let result;
  try {
    const status = await api("GET", "status", undefined, { environment });
    if (!readable(status)) throw new Error();
    result = { status, receivedAt: performance.now() };
  } catch (error) {
    result = { ...prior, failed: true, reason: error.reason };
  }
  if (session !== state.session || issued !== state.applied) return;
  state.snapshots.set(environment, result);
  render();
}

function offerWaits(machine) {
  const targets = state.links?.targets ?? [];
  return targets.some((item) => item.fingerprint === machine && item.offer === "pending");
}

async function refresh() {
  const { session } = state;
  const issued = ++state.issued;
  let data = null;
  let about = null;
  let failure = null;
  try {
    const { environments, inbound } = await openSession()("GET", "environments", undefined, {
      environment: "local",
    });
    if (session !== state.session || issued < state.applied) return;
    state.applied = issued;
    state.environments = environments;
    state.inbound = Array.isArray(inbound) ? inbound : [];
    for (const id of state.snapshots.keys()) {
      if (!environments.some((item) => item.id === id)) state.snapshots.delete(id);
    }
    state.selected ??= linked() ? "all" : "local";
    refreshLinks();
    if (state.selected === "all") {
      state.offline = null;
      render();
      welcome();
      await Promise.all(environments.map(({ id }) => sample(openSession(), id, issued)));
      return;
    }
    if (!environments.some(({ id }) => id === state.selected)) {
      return selectEnvironment("local");
    }
    const api = openSession();
    refreshActivity(api);
    refreshLive(api);
    for (const { id } of environments) {
      if (id !== state.selected && ($("about").open || offerWaits(id))) {
        sample(openSession(), id, issued);
      }
    }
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
  if (data) {
    welcome();
    refreshDetail(openSession());
  }
}

async function poll() {
  try {
    if ($("auto-refresh").checked && !document.hidden && !state.locked) await refresh();
  } finally {
    const hurry =
      startingSoon(state.data?.status) ||
      [...state.pending].some((key) => key.startsWith("start:"));
    setTimeout(poll, hurry ? STARTING_POLL_MS : POLL_MS);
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
  lead = [],
  more = [],
  advising = false,
}) {
  const dialog = $("confirm");
  if (dialog.open) return Promise.resolve(false);
  $("metrics-help").hidden = !metricsHelp;
  $("confirm-title").textContent = linked() ? `${machine(environment)} · ${title}` : title;
  $("confirm-text").textContent = text;
  $("confirm-text").hidden = !text;
  $("confirm-lead").replaceChildren(...lead);
  $("confirm-more").replaceChildren(...more);
  $("fleet-suggestions").replaceChildren();
  $("fleet-suggestions").hidden = !advising;
  dialog.dataset.size = advising ? "wide" : "";
  fit(dialog);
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
  if (advising) ideas.draw();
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
  return { name: id, detail: workload ? `held by ${holderText(workload.owner, who())}` : null };
};

const stopping = (ids) => ({ tone: "stop", heading: "Will stop", items: ids.map(describe) });

const dependants = (ids) => ({
  tone: "keep",
  heading: "Keeps running, but may stop working",
  items: ids.map(describe),
});

async function approveStart(name, plan, changed) {
  const running = state.data?.status.workloads.some((w) => w.spec_name === name);
  if (!linked() && !plan.victims.length && !running && !changed && !plan.startup_warning) return true;
  const reasons = [];
  if (changed) reasons.push("Memory use changed before it could start, so nothing was stopped.");
  if (running) reasons.push(`A copy of ${name} is already running, and this starts another one.`);
  reasons.push(
    plan.victims.length
      ? "There is not enough free memory, so other work has to stop first."
      : "Nothing has to stop to make room.",
  );
  if (plan.startup_warning) reasons.push(`It may fail to start: ${plan.startup_warning}.`);
  return confirmAction({
    title: `Start ${running ? "another " : ""}${name}?`,
    text: reasons.join(" "),
    groups: [stopping(plan.victims), dependants(plan.dependants ?? [])],
    action: plan.victims.length ? "Stop these and start" : "Start",
  });
}

async function standingUnlessTimed(api, name, where) {
  const profiles = await api("GET", "profiles", undefined, where);
  const profile = profiles.find((item) => item.name === name);
  const open = profile && profile.ttl_s == null && profile.idle_ttl_s == null;
  return open ? { idle_ttl_s: "never" } : {};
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
        owner: ownerFor(state.selected, localName()),
        approved_victims: plan.victims,
        ...(await standingUnlessTimed(api, name)),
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

async function place(api, name, { from = state.selected, to = null, started = null } = {}) {
  const { selected, environments, session } = state;
  const { candidates } = await api(
    "POST",
    "placement",
    {
      environment: from,
      workload: name,
    },
    { environment: "local" },
  );
  const usable = candidates.filter(
    (plan) =>
      !(started && plan.environment === from) &&
      environments.some((item) => item.id === plan.environment && item.access !== "read"),
  );
  if (!usable.length) throw new Error(`No reachable machine can run ${name} with your access.`);
  if (to) usable.sort((a, b) => (b.environment === to) - (a.environment === to));
  const plan = await choose(
    $("placement"),
    $("choices"),
    name,
    environments,
    usable,
    state.snapshots,
    to,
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
        ? `${started ? `${id} runs there already, so nothing is started.` : `Open ${id}.`} Its existing lease stays with its owner.`
        : victims.length
          ? "These workloads have to stop to make room."
          : "Nothing has to stop to make room.") + left,
    groups: [
      group("Will stop", "stop", victims),
      group("Keeps running, but may stop working", "keep", plan.dependants ?? []),
    ],
    look: victims.length ? "danger" : "primary",
    action: plan.reuse
      ? started
        ? "Use the running copy"
        : "Open running workload"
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
    if (started) {
      started(environment, id);
      return `${workload} already runs on ${target}.`;
    }
    await selectEnvironment(environment);
    if (state.selected === environment && state.data) showDetail(workload, id);
    return null;
  }
  const timers = await standingUnlessTimed(api, workload, { environment });
  if (state.session !== session || unavailable()) return null;
  try {
    const result = await api(
      "POST",
      "leases",
      {
        workload,
        owner: ownerFor(environment, localName()),
        approved_victims: victims,
        placement_group,
        ...timers,
      },
      { environment },
    );
    const message = `Started ${result.workload_id} on ${target}.`;
    started?.(environment, result.workload_id);
    if (started || environment === selected || state.session !== session) return message;
    await selectEnvironment(environment);
    if (state.selected === environment) notify("ok", message);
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
    const owner = findLease(workload.lease_id)?.owner ?? workload.owner;
    const approved = await confirmAction({
      title: `Stop ${workload.spec_name}?`,
      text: `This releases the lease held by ${holderText(owner, who())} and stops ${id}.`,
      groups: [dependants(workload.dependants)],
      action: "Stop workload",
    });
    if (!approved) return null;
    const result = await api("DELETE", `leases/${segment(workload.lease_id)}`, { owner });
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
        `This stops ${id} as the operator. ${holderText(workload.owner, who())} loses its lease without being asked.` +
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
      text: `${holderText(lease.owner, who())} loses ${id}, and ${lease.workload_id} stops.`,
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
        `The ${gib(reservation.bytes)} set aside for ${holderText(reservation.owner, who())} become available to ` +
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
          items: leases.map((l) => ({
            name: l.workload_id,
            detail: `held by ${holderText(l.owner, who())}`,
          })),
        },
        {
          tone: "stop",
          heading: "Reservations to release",
          items: reservations.map((r) => ({
            name: r.reservation_id,
            detail: `${gib(r.bytes)}, held by ${holderText(r.owner, who())}`,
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
    const view = optimiseView(plan, state.data.status, state.data.profiles, {
      who: who(),
      readOnly: readOnly(),
      readOnlyText: READ_ONLY,
    });
    const approved = await confirmAction({ ...view, look: "primary", advising: true });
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
          `If ${gib(body.bytes)} are not free, the daemon stops workloads of priority 0 or ` +
          "lower, whoever holds them.",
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

const fleet = fleetView({ redraw: () => render() });

const ideas = suggestions({
  call: (environment, method, path, body) => openSession()(method, path, body, { environment }),
  confirm: confirmAction,
  notify,
  context: () => ({
    visible: state.selected === "all" && !state.locked,
    open: state.selected,
    canControl: mayLink(),
  }),
  run: {
    move: ({ id, spec_name: name, environment: from, target: to, ...rest }) => {
      const idea = { id, spec_name: name, environment: from, target: to, ...rest };
      const started = (environment, made) => ideas.started(idea, environment, made);
      return perform(`move:${id}`, (api) => place(api, name, { from, to, started }));
    },
    optimise: async (environment) => {
      await selectEnvironment(environment);
      if (state.selected === environment && state.data) await runAction("optimise");
    },
    twoWay: (id) => twoWay(id),
    pairAgain: (id, name) => pair.add({ name, fingerprint: id }),
    retry: () => refresh(),
  },
});

const twoWay = (id) => {
  const target = state.links?.targets.find((item) => item.fingerprint === id);
  if (target) pair.twoWay(target, state.links);
};

const pair = pairing({
  links: () => state.links,
  begin: () => {
    const api = openSession();
    return (method, path, body) => api(method, path, body, { environment: "local" });
  },
  open: (id) => {
    tour.close();
    selectEnvironment(id);
  },
  notify,
  changed: () => !state.locked && refresh(),
});

const tour = introduction(() => ({
  links: mayLink() ? state.links : null,
  machines: state.environments.length,
  open: state.about?.access === "open" || state.links?.may_share === false,
}));
$("tour-open").addEventListener("click", tour.open);

const handset = phonePairing({
  begin: () => {
    const api = openSession();
    return (method, path, body) => api(method, path, body, { environment: "local" });
  },
  canControl: mayLink,
});
$("phone-open").addEventListener("click", () => {
  if (!state.locked) handset.open();
});

const DIALOGS = ["tour", "pairing", "phone", "about", "detail", "confirm", "placement", "sheet"];
const welcome = () => {
  if (!DIALOGS.some((id) => $(id).open)) tour.offer();
};

const dashboardOf = (id) => {
  const found = state.links?.dashboards.find((item) => item.fingerprint === id);
  return found?.name || `dashboard ${id.slice(0, 8)}`;
};

async function allow(call, id, access) {
  const known = state.links?.dashboards.find((item) => item.fingerprint === id)?.access;
  const name = dashboardOf(id);
  const agreed =
    access !== "control" ||
    !known ||
    (await confirmAction({
      environment: "local",
      title: `Give ${name} full control?`,
      text: "It can then start, stop and evict workloads on this machine.",
      action: "Allow full control",
      look: "primary",
    }));
  if (!agreed) return null;
  await call("POST", `links/dashboards/${id}/approve`, { access });
  return `${name} now has ${accessName(access)}${known ? "" : " of this machine"}.`;
}

const linkActions = {
  "allow-read": (call, id) => allow(call, id, "read"),
  "allow-control": (call, id) => allow(call, id, "control"),

  async refuse(call, id) {
    await call("POST", `links/dashboards/${id}/refuse`);
    return "Refused. That dashboard cannot see this machine.";
  },

  async revoke(call, id) {
    const name = dashboardOf(id);
    const agreed = await confirmAction({
      environment: "local",
      title: `Revoke the access of ${name}?`,
      text: "It can no longer see or control this machine. To let it in again, you need a new invitation.",
      action: "Revoke access",
    });
    if (!agreed) return null;
    await call("DELETE", `links/dashboards/${id}`);
    return `${name} can no longer see this machine.`;
  },

  async disconnect(call, id) {
    const name = machine(id);
    const agreed = await confirmAction({
      environment: "local",
      title: `Remove ${name} from this dashboard?`,
      text: `Nothing stops on ${name}. To see it here again, you need a new invitation from it.`,
      action: "Remove machine",
    });
    if (!agreed) return null;
    await call("DELETE", `links/targets/${id}`);
    return `Removed ${name}.`;
  },
};

Object.assign(
  linkActions,
  fleetActions({ confirm: confirmAction, links: () => state.links, label: machine }),
);

async function machineAction(event) {
  const target = event.target.closest("[data-machine]");
  if (!target) return;
  const { machine: action, id, value } = target.dataset;
  if (action === "machines") return openSettings();
  if (action === "open-map") {
    $("about").close();
    fleet.open("map");
    return state.selected === "all" ? render() : selectEnvironment("all");
  }
  if (action === "two-way") return twoWay(id);
  if (action === "fleet") return state.links && pair.fleet(state.links.introducible ?? []);
  if (action === "see-too") {
    const found = state.inbound.find((item) => item.fingerprint === id);
    return found && pair.seeToo(found.name || "that machine", state.links?.name);
  }
  if (action === "prefer") {
    const member = state.environments.find((item) => item.id === id);
    if (member) member.preference = value;
    render();
  }
  if (action === "add") return pair.add();
  if (action === "pair-again") return pair.add({ name: machine(id), fingerprint: id });
  if (action === "share") return state.links && pair.share(state.links);
  if (action === "review") {
    const found = state.links?.dashboards.find((item) => item.fingerprint === id);
    return found && pair.review(found);
  }
  const { session } = state;
  const api = openSession();
  const call = (method, path, body) => api(method, path, body, { environment: "local" });
  try {
    const message = await linkActions[action](call, id, value);
    if (message) notify("ok", message);
  } catch (error) {
    if (session === state.session) notify("error", explain(error));
  }
  if (session === state.session) refresh();
}

for (const id of [
  "requests",
  "environments",
  "fleet",
  "fleet-bar",
  "fleet-map",
  "machine-panel",
  "sheet-body",
  "machines",
  "tour-body",
  "unreachable",
]) {
  $(id).addEventListener("click", machineAction);
}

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

const point = (event) => pick(event) && render();
for (const type of ["pointerover", "pointerleave", "focusin", "focusout", "click"]) {
  $("pools").addEventListener(type, point);
}
$("pools").addEventListener("click", (event) => {
  if (event.target.closest("[data-advise]")) advise();
  else openPart(event);
});
$("confirm").addEventListener("click", async (event) => {
  const button = event.target.closest("[data-copy]");
  if (!button) return;
  try {
    await navigator.clipboard.writeText(button.dataset.copy);
    button.textContent = "Copied";
  } catch {
    button.textContent = "Select the line to copy";
  }
});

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
  openSettings();
  if (readOnly()) $($("unlock-advanced").open ? "control-token" : "unlock-summary").focus();
});
for (const [area, input] of [
  ["login-advanced", "token"],
  ["unlock-advanced", "control-token"],
]) {
  $(area).addEventListener("toggle", () => {
    if ($(area).open) $(input).focus();
  });
}
$("metrics-help").addEventListener("click", () => {
  $("confirm").close();
  openSettings();
  $("about").querySelector(".links a").focus();
});
let unlockAttempt = 0;
$("about").addEventListener("close", () => {
  $("notices").append(...$("about-notices").children);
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
        : "Could not verify full control. ") + TOKEN_HELP;
    return;
  }
  endSession({ locked: false });
  sessionStorage.setItem(TOKEN_KEY, candidate);
  refresh();
});
const openSettings = () => {
  if (!$("about").open) $("about").showModal();
  render();
  if (!state.locked) guard.panel.open();
  if (!state.locked) refresh();
};
$("about-open").addEventListener("click", openSettings);
$("about-close").addEventListener("click", () => $("about").close());

const runAction = (name) =>
  perform(name, async (api) => {
    const { session } = state;
    await refresh();
    if (session !== state.session || unavailable()) return null;
    return actions[name](api);
  });
const advise = () => runAction("optimise");

$("auto-optimise").addEventListener("click", (event) => {
  const button = event.target.closest("[data-auto]");
  const mode = button?.dataset.auto;
  const current = state.data?.status.auto_optimise;
  if (!mode || button.disabled || state.selected !== "local" || current === mode) return;
  perform("auto", async (api) => {
    if (mode !== "off") {
      const approved = await confirmAction({
        title: `Turn on Auto Optimise (${mode})?`,
        text: autoWarning(state.data.status, mode),
        action: "Turn on",
        look: "primary",
      });
      if (!approved) return null;
    }
    await api("POST", "optimise/auto", { mode });
    return `Auto Optimise is ${mode === "off" ? "off" : `on, ${mode}`}.`;
  });
});

$("auto-advanced").addEventListener("toggle", async () => {
  if (!$("auto-advanced").open || Object.keys(tuning.draft).length) return;
  const { session } = state;
  try {
    const found = await openSession()("GET", "optimise/settings", undefined, {
      environment: "local",
    });
    if (session === state.session && !Object.keys(tuning.draft).length) takeTuning(found);
  } catch (error) {
    if (session === state.session) notify("error", explain(error));
  }
});

owners.panel = ownershipPanel({
  details: $("owner-advanced"),
  form: $("owner-settings"),
  async load() {
    const { session } = state;
    try {
      const found = await openSession()("GET", "ownership", undefined, { environment: "local" });
      return session === state.session ? found : null;
    } catch (error) {
      if (session === state.session) notify("error", explain(error));
      return null;
    }
  },
  save: (changes, take) =>
    perform("ownership", async (api) => {
      const { session } = state;
      const found = await api("POST", "ownership", changes, { environment: "local" });
      if (session === state.session) take(found);
      return "Saved. It applies to the next reservation.";
    }),
});

guard.panel = advancedPanel({
  form: $("advanced-settings"),
  async load() {
    const { session } = state;
    try {
      const found = await openSession()("GET", "settings/advanced", undefined, {
        environment: "local",
      });
      return session === state.session ? found : null;
    } catch (error) {
      if (session === state.session) notify("error", explain(error));
      return null;
    }
  },
  save: (changes, take) =>
    perform("guard", async (api) => {
      const { session } = state;
      const found = await api("POST", "settings/advanced", changes, { environment: "local" });
      if (session === state.session) take(found);
      return "Saved. It applies now.";
    }),
});

for (const [button, area] of [
  ["advanced-auto", "auto-advanced"],
  ["advanced-owners", "owner-advanced"],
]) {
  $(button).addEventListener("click", async () => {
    $("about").close();
    if (state.selected !== "local") await selectEnvironment("local");
    if ($(area).hidden) return;
    const around = $(area).parentElement.closest("details");
    if (around) around.open = true;
    $(area).open = true;
    $(area).scrollIntoView({ block: "start" });
  });
}

$("start").addEventListener("click", ({ target }) => {
  if (target.closest("[data-start]")) tour.open();
});

recorder.panel = recorderPanel({
  body: $("recorder"),
  load: (query) =>
    openSession()("GET", `flight-recorder?${new URLSearchParams(query)}`, undefined, {
      environment: "local",
    }),
});

$("auto-tuning").addEventListener("input", ({ target }) => {
  const name = target.dataset.tune ?? target.dataset.slide;
  const setting = tuning.found?.settings.find((each) => each.name === name);
  if (!setting) return;
  const slid = target.dataset.slide != null;
  const next = slid ? String(valueAt(setting, target.value)) : target.value;
  if (!problemOf(setting, next) && Number(next) === setting.value) delete tuning.draft[name];
  else tuning.draft[name] = next;
  renderTuning(true);
  const other = slid ? "data-tune" : "data-slide";
  const twin = $("auto-tuning").querySelector(`[${other}=${name}]`);
  if (slid) twin.value = next;
  else if (!problemOf(setting, target.value)) {
    twin.value = String(position(setting, Number(target.value)));
  }
});

const saveTuning = (changes, message) =>
  perform("tuning", async (api) => {
    takeTuning(await api("POST", "optimise/settings", changes, { environment: "local" }));
    return message;
  });

$("auto-tuning").addEventListener("submit", (event) => {
  event.preventDefault();
  if (!tuning.found || readOnly()) return;
  const { changes, wrong } = pendingTuning(tuning.found.settings, tuning.draft);
  if (!wrong && Object.keys(changes).length) saveTuning(changes, "Saved. It applies now.");
});

$("auto-tuning").addEventListener("click", ({ target }) => {
  const button = target.closest("button");
  if (!button || button.disabled || !tuning.found) return;
  if (button.dataset.undo != null) {
    takeTuning(tuning.found);
  } else if (button.dataset.reset != null) {
    const names = button.dataset.reset
      ? [button.dataset.reset]
      : tuning.found.settings.map(({ name }) => name);
    const message = "Back to the configuration file or the default.";
    saveTuning(Object.fromEntries(names.map((name) => [name, null])), message);
  }
});

for (const name of ["optimise", "drain"]) {
  $(name).addEventListener("click", () => runAction(name));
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
  if (sessionStorage.getItem(SIGNED_IN_KEY) != null) {
    send(sessionStorage.getItem(TOKEN_KEY), "POST", "sign-in/end").catch(() => null);
  }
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

function signingView(phone, done) {
  $("signing-wait").hidden = done;
  $("signing-done").hidden = !done;
  $("signing-tray").hidden = phone;
  $("signing-phone").hidden = !phone;
  $("signing-cancel").textContent = phone ? "Cancel" : "Use a token instead";
}

const sentence = (text) =>
  `${text.charAt(0).toUpperCase()}${text.slice(1)}${/[.?!]$/.test(text) ? "" : "."}`;
function phoneError({ status, message }) {
  if (status === 409) return `This code has expired or was used already. ${PAIR_AGAIN}`;
  return status === 429 ? sentence(message) : `${sentence(message)} ${PAIR_AGAIN}`;
}

async function startSigningIn({ id, phone }) {
  endSession({ locked: true, phone });
  const { session } = state;
  state.signing = "";
  signingView(phone, false);
  render();
  try {
    const token = await signIn(
      id,
      send,
      (number) => setText($("signing-number"), number),
      () => session === state.session,
    );
    if (session !== state.session) return;
    if (phone) {
      signingView(phone, true);
      await new Promise((resolve) => setTimeout(resolve, SIGNED_MS));
      if (session !== state.session) return;
    }
    endSession({ locked: false });
    sessionStorage.setItem(TOKEN_KEY, token);
    sessionStorage.setItem(SIGNED_IN_KEY, phone ? "phone" : "1");
    refresh();
  } catch (error) {
    if (session !== state.session) return;
    const message = phone ? phoneError(error) : error.message;
    endSession({ locked: true, message, phone });
  }
}

$("signing-cancel").addEventListener("click", () => {
  const { phone } = state;
  if (!phone) $("login-advanced").open = true;
  endSession({ locked: true, message: phone ? PAIR_AGAIN : "", phone });
});

const requested = takeSignIn();
if (requested) startSigningIn(requested);

setInterval(render, 1000);
poll();
