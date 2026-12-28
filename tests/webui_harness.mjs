import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const GIB = 2 ** 30;
const TOKEN_A = "a".repeat(24);
const TOKEN_B = "b".repeat(24);
const [, , script, scenario] = process.argv;
const scripted = JSON.parse(readFileSync(0, "utf-8"));

class FakeNode {
  constructor(nodeType, nodeName) {
    this.nodeType = nodeType;
    this.nodeName = nodeName;
    this.parent = null;
    this.childNodes = [];
  }

  get firstChild() {
    return this.childNodes[0] ?? null;
  }

  get nextSibling() {
    const siblings = this.parent.childNodes;
    return siblings[siblings.indexOf(this) + 1] ?? null;
  }

  remove() {
    if (this.parent) this.parent.childNodes = this.parent.childNodes.filter((n) => n !== this);
    this.parent = null;
  }
}

class FakeText extends FakeNode {
  constructor(value) {
    super(3, "#text");
    this.nodeValue = value;
  }

  get textContent() {
    return this.nodeValue;
  }
}

const datasetName = (name) => `data-${name.replace(/[A-Z]/g, (c) => `-${c.toLowerCase()}`)}`;

class FakeElement extends FakeNode {
  constructor(tag) {
    super(1, tag.toUpperCase());
    this.values = new Map();
    this.listeners = [];
    this.style = {};
    this.value = "";
    this.checked = false;
    this.disabled = false;
    this.open = false;
    this.returnValue = "";
    this.classList = { toggle() {}, add() {}, remove() {} };
    this.scrollLeft = 0;
    this.dataset = new Proxy(this, {
      get: (element, name) => element.values.get(datasetName(name)),
      set: (element, name, value) => element.values.set(datasetName(name), String(value)) && true,
    });
  }

  get attributes() {
    return [...this.values].map(([name, value]) => ({ name, value }));
  }

  get children() {
    return this.childNodes.filter((node) => node.nodeType === 1);
  }

  get textContent() {
    return this.childNodes.map((node) => node.textContent).join("");
  }

  set textContent(value) {
    this.replaceChildren(String(value));
  }

  hasAttribute(name) {
    return this.values.has(name);
  }

  getAttribute(name) {
    return this.values.get(name) ?? null;
  }

  setAttribute(name, value) {
    this.values.set(name, String(value));
  }

  removeAttribute(name) {
    this.values.delete(name);
  }

  append(...nodes) {
    for (const node of nodes) this.insertBefore(node, null);
  }

  insertBefore(node, before) {
    const added = typeof node === "string" ? new FakeText(node) : node;
    added.remove();
    const index = before ? this.childNodes.indexOf(before) : this.childNodes.length;
    this.childNodes.splice(index, 0, added);
    added.parent = this;
  }

  replaceChildren(...nodes) {
    for (const node of [...this.childNodes]) node.remove();
    this.append(...nodes);
  }

  descendants() {
    return this.children.flatMap((child) => [child, ...child.descendants()]);
  }

  querySelectorAll(selector) {
    const [name, value] = selector.slice(1, -1).split("=");
    return this.descendants().filter((element) =>
      value === undefined ? element.hasAttribute(name) : element.getAttribute(name) === value,
    );
  }

  querySelector(selector) {
    return this.querySelectorAll(selector)[0] ?? null;
  }

  matches(selector) {
    return selector.split(",").some((part) => {
      const wanted = part.trim();
      if (!wanted.startsWith("[")) return this.nodeName === wanted.toUpperCase();
      const [name, value] = wanted.slice(1, -1).split("=");
      return value === undefined ? this.hasAttribute(name) : this.getAttribute(name) === value;
    });
  }

  closest(selector) {
    for (let element = this; element; element = element.parent) {
      if (element.matches(selector)) return element;
    }
    return null;
  }

  getBoundingClientRect() {
    const index = this.parent?.children.indexOf(this) ?? 0;
    return { left: index * 100 - (this.parent?.scrollLeft ?? 0), width: 100 };
  }

  focus() {
    focused = this;
  }

  select() {}

  addEventListener(type, listener, { once = false } = {}) {
    this.listeners.push({ type, listener, once });
  }

  emit(type, target = this, more = {}) {
    const matching = this.listeners.filter((entry) => entry.type === type);
    this.listeners = this.listeners.filter((entry) => !(entry.type === type && entry.once));
    for (const { listener } of matching) listener({ type, target, preventDefault() {}, ...more });
  }

  showModal() {
    this.open = true;
  }

  close(value) {
    this.open = false;
    if (value !== undefined) this.returnValue = value;
    queueMicrotask(() => this.emit("close"));
  }
}

let focused = null;
const elements = new Map();
const $ = (id) => {
  if (!elements.has(id)) elements.set(id, new FakeElement("div"));
  return elements.get(id);
};
$("auto-refresh").checked = true;
elements.set("confirm", new FakeElement("dialog"));
$("confirm").append($("fleet-suggestions"));
$("reserve-owner").value = "web-ui";

const stored = new Map();
globalThis.Node = { TEXT_NODE: 3 };
globalThis.document = {
  hidden: false,
  getElementById: $,
  createElement: (tag) => new FakeElement(tag),
  createElementNS: (_, tag) => new FakeElement(tag),
  addEventListener() {},
};
const kept = new Map(
  scripted.firstVisit ? [] : [["ballastd.introduced", "1"]],
);
globalThis.localStorage = {
  getItem: (key) => kept.get(key) ?? null,
  setItem: (key, value) => kept.set(key, value),
};
let selection = "";
globalThis.getSelection = () => selection;
globalThis.matchMedia = () => ({ matches: process.env.PHONE === "1" });
globalThis.sessionStorage = {
  getItem: (key) => stored.get(key) ?? null,
  setItem: (key, value) => stored.set(key, value),
  removeItem: (key) => stored.delete(key),
};
const intervals = [];
globalThis.setInterval = (action) => intervals.push(action);
let polls = 0;
let pollDelay = null;
let poller = null;
let timers = [];
globalThis.setTimeout = (action, delay) => {
  if (action.name === "poll") {
    polls += 1;
    pollDelay = delay;
    poller = action;
  } else timers.push(action);
  return 0;
};

const world = {
  calls: [],
  gets: [],
  dialogs: [],
  plans: [],
  leases: [],
  access: "control",
  activity: { host: {}, workloads: [] },
  pool: {
    domains: ["host"],
    pool: "unified",
    kind: "unified",
    capacity_bytes: 64 * GIB,
    floor_bytes: 4 * GIB,
    observed_available_bytes: 64 * GIB,
    release_credit_bytes: 0,
    debt_bytes: 0,
    observed_headroom_bytes: 64 * GIB,
    headroom_bytes: 64 * GIB,
    admissible_bytes: 60 * GIB,
    reserved_bytes: 0,
    reservation_debt_bytes: 0,
  },
};

const given = scenario === "scripted" ? scripted : {};
if (given.view !== null) stored.set("ballastd.view", given.view ?? "list");
globalThis.location = {
  origin: "http://127.0.0.1:7433",
  host: given.host ?? "127.0.0.1:7433",
  hostname: (given.host ?? "127.0.0.1:7433").split(":")[0],
  pathname: "/ui",
  hash: given.hash ?? "",
};
const addresses = [];
globalThis.history = { replaceState: (_state, _title, address) => addresses.push(address) };
const replies = given.replies ?? [];

const views = {
  environments: () => ({
    environments: given.environments ?? [{ id: "local", name: "Local", access: world.access }],
    ...(given.inbound && { inbound: given.inbound }),
  }),
  about: () => ({
    version: "0",
    commit: null,
    driver: "fake",
    host_os: "Test",
    access: world.access,
    ...given.about,
  }),
  activity: () => world.activity,
  status: () => ({
    version: "0",
    driver: "fake",
    host_os: "Test",
    pools: [world.pool],
    workloads: [],
    leases: [],
    reservations: [],
    endings: [],
    unverified: {},
    inconsistent: null,
    psi: { thrashing: null },
    last_sweep_age_s: 0,
    last_sweep_error: null,
    sweep_stale: false,
    ...given.status,
    pools: [{ ...world.pool, ...given.pool }],
  }),
  profiles: () =>
    given.profiles ?? [
      {
        name: "big",
        driver: "process",
        charges: { host: 45 * GIB },
        evictable: true,
        active: [],
        depends_on: [],
      },
    ],
  ready: () => given.ready ?? { ready: true, checks: {} },
};

const reply = (status, body) => ({
  ok: status < 300,
  status,
  json: async () => JSON.parse(JSON.stringify(body)),
});

globalThis.fetch = async (path, { method, headers, body }) => {
  if (world.offline) throw new TypeError("offline");
  if (method === "GET") {
    world.gets.push(path);
    if (world.expired) return reply(401, {});
  }
  if (method === "GET" && path.startsWith("environments/")) {
    const [, id, ...rest] = path.split("/");
    const route = rest.join("/");
    const peer = given.peers?.[id];
    const down = { error: { code: "peer_unavailable", message: "Machine unavailable." } };
    if (peer?.reason) down.error.details = [{ reason: peer.reason }];
    if (!peer || peer.offline || peer.reason) return reply(503, down);
    if (!(route in peer) && !(route in views)) return reply(404, {});
    return reply(200, route in peer ? peer[route] : views[route]());
  }
  if (method === "GET" && path.startsWith("phone-pairing/")) {
    const waiting = [200, { state: "waiting", expires_in_s: 100 }];
    return reply(...(given.looks?.shift() ?? waiting));
  }
  if (method === "GET") {
    if (path === "activity" && world.activityFails) return reply(500, {});
    if (path === "optimise/settings") return reply(200, given.tuning);
    if (path === "settings/advanced") return given.advanced ? reply(200, given.advanced) : reply(404, {});
    if (path === "ownership") return reply(200, given.ownership);
    if (path === "links") return given.links ? reply(200, given.links) : reply(404, {});
    if (path === "fleet/suggestions") {
      const suggestions = given.suggestions;
      return suggestions ? reply(200, { suggestions }) : reply(404, {});
    }
    if (path.startsWith("workloads/")) {
      const detail = given.details?.[decodeURIComponent(path.slice("workloads/".length))];
      return detail ? reply(200, detail) : reply(404, { error: { code: "unknown_workload" } });
    }
    if (path === "about" && given.unlock && headers.Authorization === `Bearer ${TOKEN_B}`) {
      if (world.slow) await world.slow.promise;
      return reply(200, { ...views.about(), access: "control" });
    }
    const found = views[path]();
    return reply(path === "ready" && !found.ready ? 503 : 200, found);
  }
  const call = {
    path,
    token: headers.Authorization ?? null,
    body: body === undefined ? null : JSON.parse(body),
  };
  if (scenario === "scripted") {
    world.calls.push({ method, ...call });
    if (world.late) await world.late.promise;
    return reply(...(replies.shift() ?? [200, {}]));
  }
  world.calls.push(call);
  const queue = { plan: world.plans, leases: world.leases }[path];
  return queue.shift()(call);
};

const settle = async () => {
  for (let turn = 0; turn < 20; turn += 1) await new Promise((done) => setImmediate(done));
};
const login = async (token) => {
  $("token").value = token;
  $("login-form").emit("submit");
  await settle();
};
const clearToken = async () => {
  $("clear-token").emit("click");
  await settle();
};
const press = async (key) => {
  const target = $("main").pressable(key);
  $("main").emit("click", target);
  await settle();
};
const dialog = () => ({
  open: $("confirm").open,
  title: $("confirm-title").textContent,
  text: $("confirm-text").textContent,
  action: $("confirm-ok").hidden ? null : $("confirm-ok").textContent,
  groups: $("confirm-items").children.map((group) => ({
    tone: group.getAttribute("data-tone"),
    heading: group.children[0].textContent,
    items: group.children[1].children.map((item) => item.children.map((part) => part.textContent)),
  })),
});
const answer = async (id) => {
  $(id).emit("click");
  await settle();
};
$("main").pressable = (key) =>
  ["workloads", "cards", "leases", "reservations"]
    .flatMap((id) => $(id).descendants())
    .find((element) => element.dataset.key === key);

const plan = (...victims) => reply(200, { feasible: true, victims, summary: "" });
const started = reply(201, { workload_id: "big-1", evicted: [] });
const refused = reply(409, {
  error: { code: "eviction_not_approved", message: "not approved", details: [] },
});
const deferred = () => {
  let resolve;
  const promise = new Promise((done) => (resolve = done));
  return { promise, resolve };
};

const serialise = (node) =>
  node.nodeType === 3
    ? node.nodeValue
    : {
        tag: node.nodeName,
        attrs: Object.fromEntries(node.values),
        children: node.childNodes.map(serialise),
      };
const control = (id) => ({ disabled: $(id).disabled, title: $(id).title });
const areas = [
  "auto-advanced",
  "auto-tuning",
  "advanced-settings",
  "start",
  "owner-settings",
  "reservations-coverage",
  "about-notices",
  "machines",
  "pairing-body",
  "phone-body",
  "tour-body",
  "requests",
  "choices",
  "detail-body",
  "detail-notices",
  "environments",
  "fleet",
  "fleet-bar",
  "fleet-map",
  "machine-panel",
  "sheet-body",
  "suggestions",
  "fleet-suggestions",
  "about-facts",
  "activity",
  "live",
  "recorder",
  "alerts",
  "cards",
  "confirm-items",
  "confirm-lead",
  "confirm-more",
  "graph",
  "leases",
  "notices",
  "pools",
  "reservations",
  "summary",
  "workloads",
];
const page = () => ({
  access: $("access-level").textContent,
  machine: $("machine").textContent,
  placing: $("placement").open,
  unlockError: $("unlock-error").textContent,
  address: addresses.at(-1) ?? null,
  token: stored.get("ballastd.token") ?? null,
  login: {
    hidden: $("login").hidden,
    error: $("login-error").textContent,
    where: $("login-where").textContent,
  },
  signing: { hidden: $("signing").hidden, number: $("signing-number").textContent },
  tour: {
    open: $("tour").open,
    title: $("tour-title").textContent,
    skip: !$("tour-skip").hidden,
    count: $("tour-count").textContent,
  },
  pairing: { open: $("pairing").open, title: $("pairing-title").textContent },
  phone: { open: $("phone").open, title: $("phone-title").textContent },
  signedIn: {
    wait: $("signing-wait").hidden !== true,
    done: $("signing-done").hidden === false,
    tray: $("signing-tray").hidden !== true,
    cancel: $("signing-cancel").textContent,
    way: $("login-way").hidden !== true,
    advanced: $("login-advanced").open,
  },
  focus: [...elements].find(([, element]) => element === focused)?.[0] ?? null,
  sheet: $("sheet").open,
  focused: focused?.getAttribute("data-node") ?? null,
  stored: Object.fromEntries(stored),
  scrolled: $("environments").scrollLeft,
  kept: [...kept.keys()],
  replaced: stored.get("ballastd.token") === TOKEN_B,
  areas: Object.fromEntries(areas.map((id) => [id, serialise($(id))])),
  banner: { hidden: $("read-only").hidden, text: $("read-only").textContent },
  drain: control("drain"),
  optimise: { ...control("optimise"), text: $("optimise").textContent },
  unreachable: { hidden: $("unreachable").hidden, text: $("unreachable-text").textContent },
  reserve: control("reserve-submit"),
  logo: { health: $("page").dataset.health, label: $("logo").getAttribute("aria-label") },
  favicon: $("favicon").getAttribute("href"),
  dialog: dialog(),
  wide: $("confirm").dataset.size === "wide",
  suggestions: {
    hidden: $("fleet-suggestions").hidden === true,
    children: $("fleet-suggestions").children.length,
  },
  reserveOwner: $("reserve-owner").value,
  pollDelay,
  detail: { open: $("detail").open, title: $("detail-title").textContent },
});
const refreshTwice = async () => {
  await answer("refresh");
  await answer("refresh");
};
let clock = 0;
const now = performance.now.bind(performance);
performance.now = () => now() + clock;
const find = (area, wanted) => {
  const found = $(area)
    .descendants()
    .find((element) =>
      Object.entries(wanted).every(([name, value]) => element.getAttribute(name) === value),
    );
  if (!found) throw new Error(`nothing in ${area} matches ${JSON.stringify(wanted)}`);
  return found;
};
const steps = {
  async selectText(value) {
    selection = value;
  },
  async hit([area, wanted]) {
    $(area).emit("click", find(area, wanted));
    await settle();
  },
  async type([area, wanted, value]) {
    const field = find(area, wanted);
    field.value = value;
    $(area).emit("input", field);
    await settle();
  },
  async key([area, wanted, key]) {
    $(area).emit("keydown", find(area, wanted), { key });
    await settle();
  },
  async check([area, value]) {
    const box = find(area, { type: "checkbox" });
    box.checked = value;
    box.emit("change");
    await settle();
  },
  async machine([area, action, id = null]) {
    const target = $(area)
      .descendants()
      .find((e) => e.dataset.machine === action && (id === null || e.dataset.id === id));
    $(area).emit("click", target);
    await settle();
  },
  async fill([tag, value]) {
    const field = $("pairing-body")
      .descendants()
      .find((element) => element.nodeName === tag);
    field.value = value;
    field.emit("input");
    await settle();
  },
  async submitPairing() {
    $("pairing-body")
      .descendants()
      .find((element) => element.nodeName === "FORM")
      .emit("submit");
    await settle();
  },
  async submitThenClose() {
    $("pairing-body")
      .descendants()
      .find((element) => element.nodeName === "FORM")
      .emit("submit");
    $("pairing").close();
    await settle();
  },
  async tap([area, label]) {
    const target = $(area)
      .descendants()
      .find((element) => element.nodeName === "BUTTON" && element.textContent === label);
    target.emit("click");
    await settle();
  },
  async login(token) {
    await login(token);
  },
  async expire() {
    world.expired = true;
    await answer("refresh");
  },
  async linksBecome(change) {
    Object.assign(given.links, change);
    await answer("refresh");
  },
  async elapse(seconds = 0) {
    clock += 1000 * seconds;
    const due = timers;
    timers = [];
    for (const action of due) action();
    await settle();
  },
  async unlock(mode) {
    if (!$("about").open) await answer("access-level");
    const submit = (value) => {
      $("control-token").value = value;
      $("unlock-form").emit("submit");
    };
    if (mode === "close" || mode === "race") world.slow = deferred();
    submit(mode === "read" ? TOKEN_A : mode === "list" ? TOKEN_A + "," + TOKEN_B : TOKEN_B);
    if (mode === "close") $("about").close();
    if (mode === "race") submit(TOKEN_A);
    world.slow?.resolve();
    await settle();
  },
  press,
  click: answer,
  async dismiss(id) {
    $(id).close();
    await settle();
  },
  async toggle(id) {
    $(id).open = true;
    $(id).emit("toggle");
    await settle();
  },
  async delay() {
    world.late = deferred();
  },
  async arrive() {
    world.late.resolve();
    world.late = null;
    await settle();
  },
  async autoMode(mode) {
    const buttons = $("auto-optimise").descendants();
    $("auto-optimise").emit("click", buttons.find((each) => each.dataset.key === `auto-${mode}`));
    await settle();
  },
  async advanced() {
    $("auto-advanced").open = true;
    $("auto-advanced").emit("toggle");
    await settle();
  },
  async owners() {
    $("owner-advanced").open = true;
    $("owner-advanced").emit("toggle");
    await settle();
  },
  async own([name, value]) {
    const input = $("owner-settings").querySelector(`[data-own=${name}]`);
    if (typeof value === "boolean") input.checked = value;
    else input.value = value;
    $("owner-settings").emit("input", input);
    await settle();
  },
  async owned(key) {
    const button = $("owner-settings").querySelector(`[data-key=${key}]`);
    const how = button.getAttribute("type") === "submit" ? "submit" : "click";
    $("owner-settings").emit(how, button);
    await settle();
  },
  async adjust([name, value]) {
    const input = $("advanced-settings").querySelector(`[data-adv=${name}]`);
    if (typeof value === "boolean") input.checked = value;
    else input.value = value;
    $("advanced-settings").emit("input", input);
    await settle();
  },
  async adjusted(key) {
    const button = $("advanced-settings").querySelector(`[data-key=${key}]`);
    $("advanced-settings").emit(button.getAttribute("type") === "submit" ? "submit" : "click", button);
    await settle();
  },
  async tune([kind, name, value]) {
    const input = $("auto-tuning").querySelector(`[data-${kind}=${name}]`);
    input.value = value;
    $("auto-tuning").emit("input", input);
    await settle();
  },
  async tuned(key) {
    const button = $("auto-tuning").querySelector(`[data-key=${key}]`);
    $("auto-tuning").emit(button.getAttribute("type") === "submit" ? "submit" : "click", button);
    await settle();
  },
  async heldBack(hold) {
    if (!hold) world.late?.resolve();
    world.late = hold ? deferred() : null;
    await settle();
  },
  async tuningBecomes(change) {
    given.tuning = change;
  },
  async open([area, key, how = "click"]) {
    const card = $(area)
      .descendants()
      .find((element) => element.dataset.key === key);
    const target = card.descendants().find((element) => element.dataset.key === "open") ?? card;
    $(area).emit(how, target, { key: "Enter" });
    await settle();
  },
  async pressIn([area, key]) {
    const target = $(area)
      .descendants()
      .find((element) => element.dataset.key === key);
    $(area === "detail-body" ? "detail" : "main").emit("click", target);
    await settle();
  },
  async detailsBecome(change) {
    given.details = change;
    await answer("refresh");
  },
  async backdrop(id) {
    $(id).emit("click");
    await settle();
  },
  async statusBecomes(change) {
    Object.assign((given.status ??= {}), change);
  },
  async poolBecomes(change) {
    Object.assign((given.pool ??= {}), change);
  },
  async wait(seconds) {
    clock += 1000 * seconds;
  },
  async autoRefresh(on) {
    $("auto-refresh").checked = on;
    $("auto-refresh").emit("change");
    await settle();
  },
  async reserve({ gib, evict }) {
    const fields = { pool: "unified", size: gib, minutes: 60, owner: "web-ui", label: "" };
    for (const [name, value] of Object.entries(fields)) $(`reserve-${name}`).value = value;
    $("reserve-evict").checked = evict;
    $("reserve-form").emit("submit");
    await settle();
  },
  async offline() {
    world.offline = true;
    await refreshTwice();
  },
  async choose(index) {
    const target = $("choices").children[index];
    $("choices").emit("click", target);
    await settle();
  },
  async poll() {
    await poller();
    await settle();
  },
  async tick(seconds) {
    clock += 1000 * seconds;
    for (const action of intervals) action();
    await settle();
  },
  async emit([area, attribute, value, type = "click", on = area]) {
    const target = $(area)
      .descendants()
      .find((element) => element.getAttribute(attribute) === value);
    $(on).emit(type, target);
    await settle();
  },
  async select(id) {
    const target = $("environments").children.find((tab) => tab.dataset.environment === id);
    $("environments").emit("click", target);
    await settle();
  },
  async peerBecomes([id, change]) {
    Object.assign(given.peers[id], change);
    await answer("refresh");
  },
  async activityFails() {
    world.activityFails = true;
    await refreshTwice();
  },
};

const scenarios = {
  async scripted() {
    world.activity = given.activity ?? world.activity;
    await refreshTwice();
    const seen = [page()];
    for (const [step, argument] of given.steps ?? []) {
      await steps[step](argument);
      seen.push(page());
    }
    return { seen, gets: world.gets };
  },

  async token_switch_during_plan(late) {
    const slow = deferred();
    world.plans.push(() => slow.promise);
    world.leases.push(() => started);
    await login(TOKEN_A);
    await press("start:big");
    await clearToken();
    await login(TOKEN_B);
    const button = $("main").pressable("start:big").textContent;
    slow.resolve(late ?? plan());
    await settle();
    return { button, dialog: dialog(), pending: $("main").pressable("start:big").textContent };
  },

  async token_switch_during_plan_with_victims() {
    return scenarios.token_switch_during_plan(plan("small-1"));
  },

  async token_switch_during_dialog() {
    world.plans.push(() => plan("small-1"));
    world.leases.push(() => started);
    await login(TOKEN_A);
    await press("start:big");
    const before = dialog();
    await clearToken();
    await login(TOKEN_B);
    await answer("confirm-ok");
    return { before, dialog: dialog() };
  },

  async uninterrupted_start() {
    world.plans.push(() => plan());
    world.leases.push(() => started);
    await login(TOKEN_A);
    await press("start:big");
    return { notices: $("notices").textContent };
  },

  async victims_appear_after_plan(choice = "confirm-ok") {
    world.plans.push(
      () => plan(),
      () => plan("small-1"),
      () => plan("small-2"),
    );
    world.leases.push(
      () => refused,
      () => refused,
      () => started,
    );
    await login(TOKEN_A);
    await press("start:big");
    const first = dialog();
    await answer("confirm-ok");
    const second = dialog();
    await answer(choice);
    return { first, second, notices: $("notices").textContent };
  },

  async changed_victims_are_declined() {
    return scenarios.victims_appear_after_plan("confirm-cancel");
  },

  async figures() {
    const seen = {};
    for (const bytes of scripted) {
      world.pool.admissible_bytes = bytes;
      world.pool.observed_headroom_bytes = bytes;
      world.pool.observed_available_bytes = Math.max(0, bytes) + 4 * GIB;
      $("refresh").emit("click");
      await settle();
      const parts = $("pools").descendants();
      const figures = parts.find((element) => element.getAttribute("class") === "figures").children;
      const room = parts.find(
        (element) => element.nodeName === "TR" && element.dataset.key === "free/room",
      );
      seen[bytes] = {
        headroom: figures[1].children[1].textContent,
        bound: figures[3].children[1].textContent,
        free: room?.children[1].textContent ?? null,
      };
    }
    return seen;
  },
};

await import(pathToFileURL(script));
await settle();
const result = await scenarios[scenario]();
process.stdout.write(JSON.stringify({ calls: world.calls, polls, ...result }), () =>
  process.exit(0),
);
