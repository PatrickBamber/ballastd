const TOKEN_KEY = "ballastd.token";
const OWNER = "web-ui";
const POLL_MS = 3000;
const READ_TIMEOUT_MS = 10000;
const GIB = 2 ** 30;

const $ = (id) => document.getElementById(id);

const state = {
  session: 0,
  issued: 0,
  applied: 0,
  locked: false,
  readOnly: false,
  offline: null,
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
  const { session } = state;
  const token = sessionStorage.getItem(TOKEN_KEY);
  const check = () => {
    if (session !== state.session) throw new SessionEnded();
  };
  return async (...request) => {
    check();
    const reply = await send(token, ...request);
    check();
    return reply;
  };
}

const segment = (value) => encodeURIComponent(value);

function explain(error) {
  if (error.lacksScope) {
    return (
      "Not allowed: your token is read-only. This action needs a token with the mutate scope. " +
      "Press Clear Token and enter a mutate token."
    );
  }
  return error.message;
}

function h(tag, props, ...children) {
  const element = document.createElement(tag);
  for (const [name, value] of Object.entries(props ?? {})) {
    if (value === true) element.setAttribute(name, "");
    else if (value !== false && value != null) element.setAttribute(name, value);
  }
  element.append(...children.flat().filter((child) => child != null && child !== false));
  return element;
}

function sync(current, next) {
  if (current.nodeType === Node.TEXT_NODE) {
    if (current.nodeValue !== next.nodeValue) current.nodeValue = next.nodeValue;
    return;
  }
  for (const { name } of [...current.attributes]) {
    if (name !== "style" && !next.hasAttribute(name)) current.removeAttribute(name);
  }
  for (const { name, value } of next.attributes) {
    if (current.getAttribute(name) !== value) current.setAttribute(name, value);
  }
  patch(current, [...next.childNodes]);
}

function patch(parent, children) {
  const keyed = new Map();
  for (const child of parent.children) {
    if (child.dataset.key) keyed.set(child.dataset.key, child);
  }
  let cursor = parent.firstChild;
  for (const next of children) {
    const key = next.dataset?.key;
    const match = key ? keyed.get(key) : cursor?.dataset?.key ? null : cursor;
    if (match?.nodeName !== next.nodeName) {
      parent.insertBefore(next, cursor);
      continue;
    }
    if (match === cursor) cursor = cursor.nextSibling;
    else parent.insertBefore(match, cursor);
    sync(match, next);
  }
  while (cursor) {
    const after = cursor.nextSibling;
    cursor.remove();
    cursor = after;
  }
}

function gib(bytes, round = Math.round) {
  if (bytes == null) return "unknown";
  const hundredths = round((bytes * 100) / GIB);
  const text = `${(Math.abs(hundredths) / 100).toFixed(2)} GiB`;
  return hundredths < 0 ? `\u2212${text}` : text;
}

const gibAvailable = (bytes) => gib(bytes, Math.floor);

function duration(seconds) {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min ${s % 60} s`;
  return `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min`;
}

const elapsed = () => (performance.now() - state.receivedAt) / 1000;

function expiry(seconds) {
  if (seconds == null) return "Never";
  const left = seconds - elapsed();
  return left > 0 ? `in ${duration(left)}` : "Expired";
}

function button(action, id, label, { tone = "", disabled = false, title = null } = {}) {
  const key = `${action}:${id}`;
  const busy = state.pending.has(key);
  return h(
    "button",
    {
      type: "button",
      class: tone || null,
      "data-key": key,
      "data-action": action,
      "data-id": id,
      disabled: disabled || busy,
      title,
    },
    busy ? "Working\u2026" : label,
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
    null,
    h("dt", null, label),
    h("dd", { class: bytes < 0 ? "negative" : null }, format(bytes)),
    h("dd", { class: "hint" }, hint),
  );
}

function poolCard(pool, status) {
  const measured = pool.observed_available_bytes != null && pool.capacity_bytes != null;
  const age = status.last_sweep_age_s;
  const old = status.sweep_stale || status.last_sweep_error != null;
  const parts = measured ? poolParts(pool) : [];
  const summary = parts.map(({ label, text }) => `${label} ${text}`).join(", ");
  return h(
    "article",
    { class: "pool", "data-key": pool.pool },
    h(
      "div",
      { class: "pool-head" },
      h("h3", null, pool.pool),
      h("span", { class: "soft" }, POOL_KINDS[pool.kind] ?? pool.kind),
      h(
        "span",
        { class: old ? "age old" : "age soft" },
        age == null ? "Not measured yet" : `Measured ${duration(age + elapsed())} ago`,
        old && age != null ? " (out of date)" : "",
      ),
    ),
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
      figure("Reservation debt (held)", pool.reservation_debt_bytes, "Reserved, not used yet"),
      figure(
        "Admission bound",
        pool.admissible_bytes,
        "Largest start that fits now",
        gibAvailable,
      ),
    ),
    measured &&
      h(
        "div",
        { class: "bar", role: "img", "aria-label": summary },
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

function idleRow(profile) {
  return h(
    "tr",
    { "data-key": `profile:${profile.name}` },
    h("td", null, h("div", null, profile.name)),
    h("td", null, h("span", { class: "state", "data-state": "idle" }, "Not running")),
    h("td", null, profile.driver),
    memoryCell(profile.charges, profile.charges),
    memoryCell(profile.charges, {}),
    h("td", null, h("div", { class: "actions" }, button("start", profile.name, "Start"))),
  );
}

const capitalize = (text) => text.charAt(0).toUpperCase() + text.slice(1);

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
      h("span", { class: "state", "data-state": workload.state }, capitalize(workload.state)),
      workload.readiness ? h("div", { class: "soft" }, workload.readiness) : null,
    ),
    h("td", null, profile?.driver ?? "Profile removed"),
    memoryCell(workload.charges, workload.charges),
    memoryCell(workload.charges, workload.usage, "Not measured"),
    h(
      "td",
      null,
      h(
        "div",
        { class: "actions" },
        first && profile ? button("start", profile.name, "Start another") : null,
        button("stop", id, "Stop", {
          disabled: workload.lease_id == null,
          title: "Release the lease and stop it normally",
        }),
        button("evict", id, "Evict", {
          tone: "danger",
          title: "Stop it as the operator, whoever holds it",
        }),
      ),
    ),
  );
}

function workloadRows({ status, profiles }) {
  const byName = new Map(profiles.map((profile) => [profile.name, profile]));
  const rows = profiles.flatMap((profile) => {
    const active = status.workloads.filter((w) => w.spec_name === profile.name);
    if (!active.length) return [idleRow(profile)];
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

function renderFacts(status) {
  const token = sessionStorage.getItem(TOKEN_KEY);
  const access = !token ? "No token used" : state.readOnly ? "Read-only token" : "Token set";
  const facts = [
    ["Version", status.version],
    ["Host", status.host_os ?? "unknown"],
    ["Memory", topologyName(status.pools)],
    ["Driver", status.driver],
    ["Access", access],
  ];
  return facts.map(([name, value]) =>
    h("div", { "data-key": name }, h("dt", null, name), h("dd", null, value)),
  );
}

function connection() {
  if (state.locked) return ["locked", "Token needed"];
  const age = state.data ? `, updated ${duration(elapsed())} ago` : "";
  if (state.offline) return ["offline", `Offline${age}`];
  if (!state.data) return ["connecting", "Connecting"];
  return $("auto-refresh").checked ? ["live", `Live${age}`] : ["paused", `Paused${age}`];
}

function render() {
  const { data } = state;
  const [name, text] = connection();
  $("connection").dataset.state = name;
  if ($("connection").textContent !== text) $("connection").textContent = text;
  $("login").hidden = !state.locked;
  $("main").hidden = !data;
  $("main").classList.toggle("stale", state.offline != null);
  $("clear-token").hidden = sessionStorage.getItem(TOKEN_KEY) == null;
  if (!data) {
    for (const id of ["facts", "alerts", "pools", "workloads", "leases", "reservations"]) {
      patch($(id), []);
    }
    return;
  }
  const { status } = data;
  patch($("facts"), renderFacts(status));
  patch($("alerts"), alerts(data));
  patch(
    $("pools"),
    status.pools.map((pool) => poolCard(pool, status)),
  );
  for (const part of $("pools").querySelectorAll("[data-share]")) {
    part.style.flexGrow = part.dataset.share;
  }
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
  $("reserve-submit").disabled = state.pending.has("reserve");
  $("drain").disabled = state.pending.has("drain");
}

function notify(level, text) {
  const dismiss = h("button", { type: "button" }, "Dismiss");
  const notice = h("div", { class: "notice", "data-level": level }, h("span", null, text), dismiss);
  dismiss.addEventListener("click", () => notice.remove());
  $("notices").append(notice);
  while ($("notices").children.length > 3) $("notices").firstChild.remove();
  if (level === "ok") setTimeout(() => notice.remove(), 6000);
}

function endSession({ locked, message = "" }) {
  state.session += 1;
  state.pending = new Set();
  state.locked = locked;
  state.readOnly = false;
  state.offline = null;
  state.data = null;
  sessionStorage.removeItem(TOKEN_KEY);
  $("token").value = "";
  $("login-error").textContent = message;
  if ($("confirm").open) $("confirm").close();
  $("notices").replaceChildren();
  render();
  if (locked) $("token").focus();
}

function rejectToken() {
  const hadToken = sessionStorage.getItem(TOKEN_KEY) != null;
  endSession({ locked: true, message: hadToken ? "The daemon did not accept this token." : "" });
}

async function refresh() {
  const { session } = state;
  const issued = ++state.issued;
  const api = openSession();
  let data = null;
  let failure = null;
  try {
    const [status, profiles, ready] = await Promise.all([
      api("GET", "status"),
      api("GET", "profiles"),
      api("GET", "ready", undefined, { alsoAccept: 503 }),
    ]);
    data = { status, profiles, ready };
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
    state.receivedAt = performance.now();
  }
  if (failure && !state.offline) notify("error", explain(failure));
  state.offline = failure;
  render();
}

async function poll() {
  if ($("auto-refresh").checked && !document.hidden && !state.locked) await refresh();
  setTimeout(poll, POLL_MS);
}

function confirmAction({ title, text, items = [], action }) {
  const dialog = $("confirm");
  if (dialog.open) return Promise.resolve(false);
  $("confirm-title").textContent = title;
  $("confirm-text").textContent = text;
  $("confirm-items").replaceChildren(...items.map((item) => h("li", null, item)));
  $("confirm-items").hidden = items.length === 0;
  $("confirm-ok").textContent = action;
  dialog.returnValue = "";
  dialog.showModal();
  $("confirm-cancel").focus();
  return new Promise((resolve) => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "ok"), { once: true });
  });
}

async function perform(key, work) {
  const { session, pending } = state;
  if (pending.has(key)) return false;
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
        if (error.lacksScope) state.readOnly = true;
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
  return workload ? `${id}, held by ${workload.owner}` : id;
};

async function approveStart(name, plan, changed) {
  const running = state.data?.status.workloads.some((w) => w.spec_name === name);
  if (!plan.victims.length && !running && !changed) return true;
  const reasons = [];
  if (changed) reasons.push("Memory use changed before it could start, so nothing was stopped.");
  if (running) reasons.push(`A copy of ${name} is already running, and this starts another one.`);
  reasons.push(
    plan.victims.length
      ? "There is not enough free memory. Starting it will first stop:"
      : "Nothing has to stop to make room.",
  );
  return confirmAction({
    title: `Start ${running ? "another " : ""}${name}?`,
    text: reasons.join(" "),
    items: plan.victims.map(describe),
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

const actions = {
  async start(api, name) {
    const result = await startApproved(api, name);
    if (!result) return null;
    const stopped = result.evicted.length ? ` Stopped to make room: ${result.evicted.join(", ")}.` : "";
    return `Started ${result.workload_id}. The lease is held by ${OWNER}.${stopped}`;
  },

  async stop(api, id) {
    const workload = findWorkload(id);
    if (!workload?.lease_id) return null;
    const approved = await confirmAction({
      title: `Stop ${workload.spec_name}?`,
      text: `This releases the lease held by ${workload.owner} and stops ${id}.`,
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
    const approved = await confirmAction({
      title: "Release this lease?",
      text: `${lease.owner} loses ${id}, and ${lease.workload_id} stops.`,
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
    const approved = await confirmAction({
      title: "Drain everything?",
      text: "This stops every leased workload and releases every reservation, whoever holds them:",
      items: [`Leases: ${leases.length}`, `Reservations: ${reservations.length}`],
      action: "Drain everything",
    });
    if (!approved) return null;
    const result = await api("POST", "drain", { close: false });
    if (!result.ok) {
      const failures = result.errors.map((e) => `${e.kind} ${e.id}: ${e.message}`);
      throw new Error(["The drain did not finish:", ...failures].join("\n"));
    }
    return (
      `Drained. Stopped ${result.stopped_workloads.length} workloads and released ` +
      `${result.released_reservations.length} reservations.`
    );
  },

  async reserve(api, body) {
    if (body.evict) {
      const approved = await confirmAction({
        title: "Reserve and stop workloads if needed?",
        text:
          `If ${gib(body.bytes)} are not free, the daemon stops lower-priority workloads, ` +
          "whoever holds them.",
        action: "Reserve",
      });
      if (!approved) return null;
    }
    const { reservation, evicted } = await api("POST", "reservations", body);
    const stopped = evicted.length ? ` Stopped to make room: ${evicted.join(", ")}.` : "";
    return `Reserved ${gib(reservation.bytes)} as ${reservation.reservation_id}.${stopped}`;
  },
};

$("main").addEventListener("click", (event) => {
  const target = event.target.closest("button[data-action]");
  if (!target) return;
  const { action, id, key } = target.dataset;
  perform(key, (api) => actions[action](api, id));
});

$("drain").addEventListener("click", () => perform("drain", actions.drain));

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
  if (!/^[\x20-\x7e]{16,}$/.test(token)) {
    $("login-error").textContent = "Tokens are at least 16 plain characters. Check what you pasted.";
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
