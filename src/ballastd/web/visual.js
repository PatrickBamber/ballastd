import { gauge, icon, ring, sparkline } from "./charts.js";
import { capitalize, duration, gib, gibAvailable, h, svg } from "./dom.js";
import { hueOf, levelOf, splitBar } from "./memory.js";
import { chip, holder, holderText } from "./owners.js";
import {
  progress,
  readinessText,
  startBadge,
  startingSoon,
  startRing,
  startWords,
} from "./starting.js";

const BADGES = {
  reserved: "Starting",
  starting: "Starting",
  running: "Running",
  stopping: "Stopping",
};

const REASONS = {
  evicted: "to make room for another workload",
  operator_stop: "by the operator",
  lease_released: "its lease was released",
  lease_expired: "its lease expired",
  ttl_expired: "its lease expired",
  idle_expired: "it was idle for too long",
  start_failed: "it did not start",
  drain: "drained",
  orphan_process_dead: "its process ended by itself",
  idle_reclaimed: "it was idle, freed by Optimise",
};

export function badge(workload, ending = null, later = 0) {
  if (workload) {
    const info = progress(workload, later);
    if (info) return startBadge(workload.state, info);
    const text = BADGES[workload.state] ?? capitalize(workload.state);
    return h("span", { class: "state", "data-state": workload.state }, text);
  }
  if (!ending) return h("span", { class: "state", "data-state": "idle" }, "Not running");
  return h("span", { class: "state", "data-state": ending.outcome }, capitalize(ending.outcome));
}

export const reasonText = (reason) => REASONS[reason] ?? reason;

export function endingText(ending) {
  const by = ending.reason === "evicted" && ending.evicted_for;
  const why = by?.id
    ? `to make room for ${by.kind === "reservation" ? "reservation " : ""}${by.id}`
    : reasonText(ending.reason);
  const reason = ending.reason ? `: ${why}` : "";
  const wait =
    ending.retry_after_s == null
      ? ""
      : `. For ${duration(ending.retry_after_s)} it starts only if it stops nothing else`;
  return `${duration(ending.age_s)} ago${reason}${wait}`;
}

function meter(domain, charge, used) {
  const share = charge && used != null ? Math.min(100, (100 * used) / charge) : 0;
  const text = used == null ? `${gib(charge)} declared` : `${gib(used)} of ${gib(charge)}`;
  return h(
    "div",
    { class: "meter", "data-key": domain },
    h("span", { class: "soft" }, domain),
    h("span", { class: "num" }, text),
    used == null
      ? null
      : h(
          "div",
          { class: "track", role: "img", "aria-label": `${domain}: ${text}` },
          h("div", { class: "fill", "data-fill": share }),
        ),
  );
}

export const rate = (value) => (value >= 100 ? value.toFixed(0) : value.toFixed(1));

function fact(name, value) {
  return h("div", { "data-key": name }, h("dt", null, name), h("dd", null, value));
}

function serverFacts(activity) {
  if (!activity) return null;
  const found = [
    ["Tokens/s", activity.generated_tokens_per_s, rate],
    ["Prompt tokens/s", activity.prompt_tokens_per_s, rate],
    ["Requests running", activity.requests_running, (n) => n.toFixed(0)],
    ["Queued", activity.requests_waiting, (n) => n.toFixed(0)],
    ["KV cache", activity.kv_cache_percent, (n) => `${n.toFixed(1)}%`],
  ].filter(([, value]) => value != null);
  const models = (activity.models ?? []).map((model) => [
    model.name,
    model.bytes == null
      ? "loaded"
      : model.vram_bytes == null
        ? gib(model.bytes)
        : `${gib(model.bytes)}, ${gib(model.vram_bytes)} on the GPU`,
  ]);
  if (activity.models && !models.length) models.push(["Models", "none loaded"]);
  if (!found.length && !models.length) return null;
  const speed = activity.generated_tokens_per_s != null;
  return h(
    "div",
    { class: "live", "data-key": "live" },
    speed ? sparkline(`tokens:${activity.workload_id}`, { label: "Tokens per second" }) : null,
    h(
      "dl",
      { class: "facts" },
      found.map(([name, value, format]) => fact(name, format(value))),
      models.map(([name, value]) => fact(name, value)),
    ),
  );
}

function poolShare(charges, workload, pools) {
  const shares = pools.map((pool) => {
    const domains = pool.domains.filter((domain) => domain in charges);
    const used = domains.map((domain) => workload?.usage[domain]);
    const measured = domains.length > 0 && used.every((bytes) => bytes != null);
    const bytes = measured ? used : domains.map((domain) => charges[domain]);
    const taken = bytes.reduce((sum, each) => sum + each, 0);
    const share = pool.capacity_bytes ? taken / pool.capacity_bytes : null;
    return { pool: pool.pool, charged: domains.length > 0, measured, share };
  });
  const charged = shares.filter((found) => found.charged);
  const { pool, share, measured } = (charged.length ? charged : shares).reduce((a, b) =>
    b.share > a.share ? b : a,
  );
  if (share == null) {
    return ring(0, { text: "?", measured: false, title: `Size of ${pool} not measured` });
  }
  const percent = `${Math.round(100 * share)}%`;
  const title = measured
    ? `Uses ${percent} of ${pool}, measured`
    : `${workload ? "Is promised" : "Would be promised"} ${percent} of ${pool}, as declared`;
  return ring(share, { text: percent, measured, title });
}

const USES = { in_use: "In use", idle: "Idle", unknown: "Use not known" };

export function useLine(use) {
  if (!use) return null;
  const advice = use.reclaimable
    ? "Optimise can free its memory"
    : use.reason?.replace(/^idle, but /, "");
  return h(
    "p",
    { class: "use", "data-use": use.state },
    h("span", { class: "state", "data-state": use.state }, USES[use.state]),
    use.last_used_s == null
      ? null
      : h("span", { class: "soft" }, `last used ${duration(use.last_used_s)} ago`),
    advice ? h("span", { class: "soft why" }, advice) : null,
  );
}

function amount(charges, workload) {
  const total = (figures) => Object.values(figures).reduce((sum, each) => sum + each, 0);
  const used = Object.keys(charges).map((domain) => workload?.usage[domain]);
  const measured = used.length > 0 && used.every((bytes) => bytes != null);
  const [value, unit] = gib(measured ? total(used) : total(charges)).split(" ");
  return h(
    "p",
    { class: "amount" },
    h("strong", null, value),
    h("span", { class: "soft" }, `${unit} ${measured ? "in use" : "declared"}`),
  );
}

export const sources = (charges, pools) =>
  pools
    .filter((pool) => pool.domains.some((domain) => domain in charges))
    .map(({ pool }) => pool)
    .join(" and ");

const opener = (text) =>
  h("button", { type: "button", class: "opener", title: "Show details", "data-key": "open" }, text);

function memoryBlock(workload, charges, hue) {
  const declared = Object.values(charges).reduce((sum, each) => sum + each, 0);
  const split = workload && splitBar(workload, declared, hue);
  if (split) return split;
  return h(
    "div",
    { class: "meters", "data-key": "meters" },
    Object.entries(charges).map(([domain, charge]) =>
      meter(domain, charge, workload?.usage[domain]),
    ),
  );
}

function memoryNotes(profile, workload, pools) {
  const notes = [];
  if (workload?.outstanding_bytes != null) {
    notes.push(`${gib(workload.outstanding_bytes)} still held for this workload`);
  }
  for (const [pool, peak] of Object.entries(workload?.pool_peak_bytes ?? {})) {
    notes.push(`Sampled peak in ${pool} since monitoring began · ${gib(peak)}`);
  }
  const argv = Array.isArray(profile?.argv) ? profile.argv : [];
  const flag = /^--gpu[-_]memory[-_]utilization(?:=|$)/;
  const index = argv.findLastIndex((arg) => typeof arg === "string" && flag.test(arg));
  if (index >= 0) {
    const raw = argv[index].includes("=")
      ? argv[index].split("=").slice(1).join("=")
      : argv[index + 1];
    const fraction = Number(raw);
    if (fraction > 0 && fraction <= 1) {
      const percent = Number((fraction * 100).toFixed(3));
      const unified = pools.find((pool) =>
        pool.kind === "unified" && pool.domains.some((d) => d in profile.charges),
      );
      const comparison = unified?.capacity_bytes
        ? ` (${gib(fraction * unified.capacity_bytes)} at this pool’s capacity)`
        : "";
      notes.push(
        `Configured GPU target · ${percent}% of device memory${comparison}. ` +
          "vLLM may require this much free at startup.",
      );
    }
  }
  return notes.length
    ? h(
        "div",
        { class: "soft memory-notes", "data-key": "memory-notes" },
        notes.map((note) => h("p", null, note)),
      )
    : null;
}

function sizeBlock(pools, profile, workload, later) {
  const charges = (workload ?? profile).charges;
  const info = progress(workload, later);
  const name = workload?.spec_name ?? profile.name;
  return h(
    "div",
    { class: "card-size", "data-key": "size" },
    info ? startRing(info, name) : poolShare(charges, workload, pools),
    info
      ? h("div", null, startWords(info))
      : h("div", null, amount(charges, workload), useLine(workload?.use)),
  );
}

function card(pools, key, profile, workload, ending, activity, buttons, context) {
  const { machine, who, later, profiles } = context;
  const charges = (workload ?? profile).charges;
  const depends = profile?.depends_on ?? [];
  const name = workload?.spec_name ?? profile.name;
  const hue = hueOf(name, profiles);
  return h(
    "article",
    {
      class: "card",
      "data-key": key,
      "data-state": workload?.state ?? ending?.outcome ?? "idle",
      "data-open": name,
      "data-workload": workload?.workload_id,
    },
    h(
      "header",
      { class: "card-head", "data-key": "head" },
      h("h3", null, h("i", { class: "hue", "data-hue": hue, "aria-hidden": "true" }), opener(name)),
      badge(workload, ending, later),
    ),
    machine && h("p", { class: "soft", "data-key": "machine" }, machine),
    profile?.description
      ? h("p", { class: "what", "data-key": "what" }, profile.description)
      : null,
    sizeBlock(pools, profile, workload, later),
    h(
      "p",
      { class: "card-holder soft", "data-key": "holder" },
      workload ? h("span", null, "Held by") : null,
      workload ? chip(workload.owner, who) : null,
      h(
        "span",
        null,
        profile?.driver === "docker" ? "Container" : profile ? "Process" : "Profile removed",
        ` in ${sources(charges, pools)}`,
        !workload && ending ? `, ended ${endingText(ending)}` : "",
        workload?.readiness ? `, ${readinessText(workload)}` : "",
      ),
    ),
    memoryBlock(workload, charges, hue),
    memoryNotes(profile, workload, pools),
    depends.length
      ? h("p", { class: "soft", "data-key": "depends" }, `Depends on ${depends.join(", ")}`)
      : null,
    serverFacts(activity),
    h("div", { class: "actions", "data-key": "actions" }, buttons),
  );
}

export function workloadCards(status, profiles, activity, options) {
  const { startButton, activeButtons } = options;
  const context = { ...options, profiles };
  const live = new Map((activity?.workloads ?? []).map((found) => [found.workload_id, found]));
  const endings = new Map(status.endings.map((ending) => [ending.spec_name, ending]));
  const known = new Map(profiles.map((profile) => [profile.name, profile]));
  const names = new Set([...known.keys(), ...status.workloads.map((w) => w.spec_name)]);
  const cards = [...names].flatMap((name) => {
    const profile = known.get(name) ?? null;
    const active = status.workloads.filter((workload) => workload.spec_name === name);
    if (!active.length) {
      const ending = endings.get(name);
      return [
        card(
          status.pools,
          `card:${name}`,
          profile,
          null,
          ending,
          null,
          startButton(profile),
          context,
        ),
      ];
    }
    return active.map((workload, index) => {
      const id = workload.workload_id;
      const key = index ? `card:${name}/${id}` : `card:${name}`;
      const buttons = activeButtons(workload, profile, index === 0);
      return card(status.pools, key, profile, workload, null, live.get(id), buttons, context);
    });
  });
  const order = (element) => (element.getAttribute("data-key").includes("/") ? 1 : 0);
  if (!cards.length)
    return [calm("No workloads yet", "Add one to ballastd.toml and restart the daemon.")];
  return cards.sort((a, b) => order(a) - order(b));
}

export function perSecond(bytes) {
  if (bytes < 1e6) return `${(bytes / 1e3).toFixed(0)} kB/s`;
  return bytes < 1e9 ? `${(bytes / 1e6).toFixed(1)} MB/s` : `${(bytes / 1e9).toFixed(2)} GB/s`;
}

export function activityTiles(host) {
  return [
    ["cpu", "CPU", host?.cpu_percent, (n) => `${n.toFixed(0)}%`, 100],
    ["down", "Network in", host?.net_received_bytes_per_s, perSecond, null],
    ["up", "Network out", host?.net_sent_bytes_per_s, perSecond, null],
  ]
    .filter(([, , value]) => value != null)
    .map(([name, label, value, format, limit]) =>
      h(
        "div",
        { class: "tile", "data-key": label },
        h("span", { class: "tile-label" }, icon(name), label),
        h("strong", null, format(value)),
        sparkline(`host:${name}`, { label, limit }),
      ),
    );
}

export const recordHost = (host, keep) => {
  keep("host:cpu", host.cpu_percent, (n) => `${n.toFixed(1)}%`);
  keep("host:down", host.net_received_bytes_per_s, perSecond);
  keep("host:up", host.net_sent_bytes_per_s, perSecond);
};

export function calm(title, text) {
  return h(
    "div",
    { class: "calm", "data-key": "none" },
    svg(
      "svg",
      { viewBox: "0 0 120 60", "aria-hidden": "true" },
      svg("path", { class: "wave", d: "M0 34q15-10 30 0t30 0 30 0 30 0V60H0z" }),
      svg("path", { class: "wave near", d: "M0 42q15-8 30 0t30 0 30 0 30 0V60H0z" }),
    ),
    h("p", { class: "calm-title" }, title),
    h("p", { class: "soft" }, text),
  );
}

const figure = (name, label, tone, pill, big, side, text) =>
  h(
    "article",
    { class: "summary-card", "data-key": name, "data-tone": tone },
    h(
      "header",
      null,
      h("h2", { class: "label" }, label),
      pill == null ? null : h("span", { class: "pill" }, pill),
    ),
    h("div", { class: "summary-main" }, h("p", { class: "amount" }, big), side),
    h("p", { class: "summary-text" }, text),
  );

const HEALTH = {
  green: ["Healthy", "good"],
  amber: ["Low on memory", "warning"],
  red: ["Not healthy", "critical"],
};

function roomSummary(status) {
  const { pools } = status;
  const known = pools.filter((pool) => pool.admissible_bytes != null && pool.capacity_bytes);
  const total = (name) => known.reduce((sum, pool) => sum + pool[name], 0);
  const room = (pool) => Math.max(0, pool.admissible_bytes);
  const count = `${pools.length} ${pools.length === 1 ? "pool" : "pools"}`;
  if (!known.length) {
    const big = h("strong", null, "Unknown");
    return figure(
      "headroom",
      "Room for new work",
      "warning",
      null,
      big,
      null,
      `${count}, not measured`,
    );
  }
  const open = known.reduce((sum, pool) => sum + room(pool), 0);
  const share = open / total("capacity_bytes");
  const [value, unit] = gibAvailable(open).split(" ");
  const tight = known.some((pool) => ["low", "over"].includes(levelOf(pool, status)));
  return figure(
    "headroom",
    "Room for new work",
    tight ? "warning" : "brand",
    `${Math.floor(100 * share)}% of memory`,
    [h("strong", null, value), h("span", { class: "soft" }, unit)],
    gauge(share),
    pools.length > 1
      ? pools
          .map(
            (p) =>
              `${p.pool} ${p.admissible_bytes == null ? "?" : gibAvailable(Math.max(0, p.admissible_bytes))}`,
          )
          .join(" \u00b7 ")
      : `${gibAvailable(known[0].observed_available_bytes)} free now, of ${gib(total("capacity_bytes"))}`,
  );
}

function workloadSummary({ workloads, endings }, profiles) {
  const states = workloads.map((workload) =>
    (BADGES[workload.state] ?? workload.state).toLowerCase(),
  );
  const active = new Set(workloads.map((workload) => workload.spec_name));
  states.push(...endings.filter((e) => !active.has(e.spec_name)).map((e) => e.outcome));
  const counts = new Map();
  for (const state of states) counts.set(state, (counts.get(state) ?? 0) + 1);
  const running = counts.get("running") ?? 0;
  counts.delete("running");
  const seen = new Set([...active, ...endings.map((ending) => ending.spec_name)]);
  const never = profiles.filter((profile) => !seen.has(profile.name)).length;
  if (never) counts.set("not running", never);
  const idle = workloads.filter((workload) => workload.use?.state === "idle").length;
  if (idle) counts.set("idle", idle);
  const text = [...counts].map(([state, count]) => `${count} ${state}`).join(" \u00b7 ");
  return figure(
    "loaded",
    "Loaded workloads",
    "good",
    `${profiles.length} configured`,
    [h("strong", null, String(running)), h("span", { class: "soft" }, "running")],
    h(
      "div",
      { class: "dots", "aria-hidden": "true" },
      workloads.map((w) =>
        h("i", { "data-state": w.use?.state === "idle" ? "idle" : w.state, title: w.spec_name }),
      ),
    ),
    text || (running ? "Every configured workload is running" : "Nothing is configured"),
  );
}

const flooredTenth = (value) => {
  const tenths = Math.floor(value * 10);
  return `${tenths < 0 ? "\u2212" : ""}${(Math.abs(tenths) / 10).toFixed(1)}`;
};

const lowRoom = ({ pool, headroom_bytes: room, capacity_bytes: capacity }) =>
  `${pool} (${flooredTenth(room / 2 ** 30)} GiB, ${flooredTenth((room * 100) / capacity)}%)`;

function healthSummary(colour, alerts, status) {
  const { pools } = status;
  const [name, tone] = HEALTH[colour];
  const unknown = pools.filter((p) => p.headroom_bytes == null);
  const low = pools.filter(
    (p) =>
      p.headroom_bytes != null && p.capacity_bytes > 0 && p.headroom_bytes / p.capacity_bytes < 0.1,
  );
  const room = [
    low.length ? `Low room: ${low.map(lowRoom).join(", ")}` : null,
    unknown.length ? `Unknown room: ${unknown.map((p) => p.pool).join(", ")}` : null,
  ].filter(Boolean);
  const settling = pools.some((pool) => levelOf(pool, status) === "settling");
  const loading =
    colour === "amber" &&
    !alerts.length &&
    settling &&
    [...low, ...unknown].every((pool) => levelOf(pool, status) === "settling");
  const text =
    alerts[0] ??
    (settling
      ? startingSoon(status)
        ? "A model is loading. The figures settle when it is ready."
        : "The last reading was incomplete. The figures settle with the next one."
      : room.join(" \u00b7 ") || "Every pool has room");
  const pill = alerts.length
    ? `${alerts.length} ${alerts.length === 1 ? "alert" : "alerts"}`
    : null;
  const big = h(
    "strong",
    { class: "words" },
    h("i", { class: "beat" }),
    loading ? (startingSoon(status) ? "Loading" : "Settling") : name,
  );
  return figure("health", "Overall health", tone, pill, big, null, text);
}

export function throughput(activity) {
  const sum = (name) => {
    const found = (activity?.workloads ?? []).map((each) => each[name]).filter((v) => v != null);
    return found.length ? found.reduce((a, b) => a + b, 0) : null;
  };
  return {
    tokens: sum("generated_tokens_per_s"),
    running: sum("requests_running"),
    waiting: sum("requests_waiting"),
  };
}

function throughputSummary(activity) {
  const { tokens, running, waiting } = throughput(activity);
  if (tokens == null) return null;
  const text = [
    running == null
      ? null
      : `${running.toFixed(0)} ${running === 1 ? "request" : "requests"} running`,
    waiting == null ? null : `${waiting.toFixed(0)} queued`,
  ];
  return figure(
    "throughput",
    "Live throughput",
    "brand",
    null,
    [h("strong", null, rate(tokens)), h("span", { class: "soft" }, "tokens/s")],
    sparkline("total:tokens", { label: "Tokens per second, all workloads" }),
    text.filter(Boolean).join(" \u00b7 "),
  );
}

export const summary = (status, profiles, activity, colour, alerts) =>
  [
    roomSummary(status),
    workloadSummary(status, profiles),
    healthSummary(colour, alerts, status),
    throughputSummary(activity),
  ].filter(Boolean);

const COLUMN = { holder: 0, workload: 345, pool: 690 };
const WIDTH = 220;
const LINE = 14;
const LINE_LETTERS = 25;
const GAP = 16;
const TOP = 28;
const FULL_WIDTH = COLUMN.pool + WIDTH;

function broken(text, most) {
  const lines = [];
  for (let rest = text; rest;) {
    const dash = rest.length > most ? rest.lastIndexOf("-", most - 1) + 1 : 0;
    const end = dash > most / 2 ? dash : most;
    lines.push(rest.slice(0, end));
    rest = rest.slice(end);
  }
  return lines;
}

function layout(nodes) {
  const counts = {};
  for (const { kind } of nodes) counts[kind] = (counts[kind] ?? 0) + 1;
  const rows = Math.max(1, ...Object.values(counts));
  const seen = {};
  const places = new Map();
  const drawn = nodes.map((node) => ({ ...node, lines: broken(node.name, LINE_LETTERS) }));
  const tall = Math.max(1, ...drawn.map(({ lines }) => lines.length)) * LINE + 26;
  const step = tall + GAP;
  for (const node of drawn) {
    const index = seen[node.kind] ?? 0;
    seen[node.kind] = index + 1;
    const offset = ((rows - counts[node.kind]) * step) / 2;
    places.set(node.id, { ...node, tall, x: COLUMN[node.kind], y: TOP + offset + index * step });
  }
  return { places, height: TOP + rows * step };
}

const inset = (tall, y) => 10 * Math.abs((2 * y) / tall - 1);

function ports(edges, places) {
  const arriving = new Map();
  for (const found of edges.filter(([kind]) => kind === "memory")) {
    arriving.set(found[2], [...(arriving.get(found[2]) ?? []), found]);
  }
  const at = new Map();
  for (const [id, found] of arriving) {
    const { tall } = places.get(id);
    found.sort((a, b) => places.get(a[1]).y - places.get(b[1]).y);
    found.forEach((each, index) => at.set(each, (tall * (index + 1)) / (found.length + 1)));
  }
  return at;
}

function across(from, to, port) {
  const [x1, y1] = [from.x + WIDTH, from.y + from.tall / 2];
  const [x2, y2] = [
    to.x - 7 + (port == null ? 0 : inset(to.tall, port)),
    to.y + (port ?? to.tall / 2),
  ];
  const middle = (x1 + x2) / 2;
  return `M ${x1} ${y1} C ${middle} ${y1}, ${middle} ${y2}, ${x2} ${y2}`;
}

function around(from, to) {
  const x = from.x + WIDTH;
  const [y1, y2] = [from.y + from.tall * 0.75, to.y + to.tall * 0.25];
  const reach = x + 34 + Math.abs(y2 - y1) / 8;
  return `M ${x} ${y1} C ${reach} ${y1}, ${reach} ${y2}, ${x + 7} ${y2}`;
}

function edge([kind, fromId, toId, width, title], places, focus, port) {
  const [from, to] = [places.get(fromId), places.get(toId)];
  const d = kind === "depends" ? around(from, to) : across(from, to, port);
  const flows = kind !== "memory" || ["running", "reservation"].includes(from.state);
  return svg(
    "g",
    {
      class: `edge edge-${kind}`,
      "data-key": `${kind}:${fromId}>${toId}`,
      "data-dim": focus && focus !== fromId && focus !== toId ? "true" : null,
    },
    svg("title", null, title),
    svg("path", {
      d,
      "stroke-width": width,
      "marker-end": `url(#arrow-${kind})`,
    }),
    flows ? svg("path", { class: "flow", d }) : null,
  );
}

const hexagon = (x, y, tall) =>
  `M ${x + 10} ${y} H ${x + WIDTH - 10} L ${x + WIDTH} ${y + tall / 2} L ${x + WIDTH - 10} ${y + tall} H ${x + 10} L ${x} ${y + tall / 2} Z`;

function nodeMark({ start, x, y }) {
  const [cx, cy] = [x + WIDTH - 14, y + 13];
  if (!start) return svg("circle", { class: "node-dot", cx, cy, r: 3 });
  const around = 2 * Math.PI * 7;
  return svg(
    "g",
    { class: start.share == null ? "node-ring turning" : "node-ring" },
    svg("circle", { class: "ring-track", cx, cy, r: 7 }),
    svg("circle", {
      class: "ring-fill",
      cx,
      cy,
      r: 7,
      "stroke-dasharray": around.toFixed(2),
      "stroke-dashoffset": (around * (1 - (start.share ?? 0.3))).toFixed(2),
    }),
  );
}

function drawNode(node, near) {
  const { id, kind, name, spec, lines, detail, state, x, y, tall, raw } = node;
  return svg(
    "g",
    {
      class: `node node-${kind}`,
      "data-key": id,
      "data-node": id,
      "data-state": state ?? null,
      "data-dim": near && !near.has(id) ? "true" : null,
      "data-open": spec,
      "data-workload": spec && spec !== name ? name : null,
      ...(spec && {
        role: "button",
        tabindex: 0,
        "aria-label": `${name}, ${detail}. Show details`,
      }),
    },
    svg("title", null, raw ? `${name}, ${detail}. Owner id: ${raw}` : `${name}, ${detail}`),
    kind === "pool"
      ? svg("path", { class: "shape-of", d: hexagon(x, y, tall) })
      : svg("rect", { class: "shape-of", x, y, width: WIDTH, height: tall, rx: 6 }),
    nodeMark(node),
    lines.map((line, index) => svg("text", { x: x + 14, y: y + 17 + index * LINE }, line)),
    svg("text", { class: "node-detail", x: x + 14, y: y + 18 + lines.length * LINE }, detail),
  );
}

function nodeDetail(workload, start) {
  const { state, use } = workload;
  if (start?.elapsed != null) return `Starting ${duration(start.elapsed)}`;
  return (
    (BADGES[state] ?? state) + (use?.state === "idle" ? `, idle ${duration(use.last_used_s)}` : "")
  );
}

function poolDetail(pool, level) {
  const room = pool.admissible_bytes;
  if (level === "over") return "overcommitted";
  if (level === "settling") return "loading, settling";
  return room == null ? "not measured" : `${gibAvailable(Math.max(0, room))} for new work`;
}

const POOL_STATES = { roomy: "roomy", low: "low", over: "over", settling: "starting" };

const HOLDER_KINDS = { agent: "Agent", cli: "Command line", app: "App", other: "Holder" };

function relations(status, profiles, who, later) {
  const nodes = new Map();
  const edges = [];
  const add = (kind, name, detail, state, spec, more = {}) => {
    const id = `${kind}:${name}`;
    if (!nodes.has(id)) nodes.set(id, { id, kind, name, detail, state, spec, ...more });
    return id;
  };
  const addHolder = (owner) => {
    const found = holder(owner, who);
    return add("holder", owner, found.where ?? HOLDER_KINDS[found.kind] ?? "Holder", null, null, {
      name: found.name,
      raw: owner,
    });
  };
  const poolOf = new Map();
  for (const pool of status.pools) {
    const level = levelOf(pool, status);
    add("pool", pool.pool, poolDetail(pool, level), POOL_STATES[level] ?? "low");
    for (const domain of pool.domains) poolOf.set(domain, pool);
  }
  const memory = (from, pool, bytes, name) => {
    const width = 1.5 + (pool.capacity_bytes ? (6 * bytes) / pool.capacity_bytes : 0);
    edges.push([
      "memory",
      from,
      `pool:${pool.pool}`,
      width,
      `${name} takes ${gib(bytes)} of ${pool.pool}`,
      `${gib(bytes)} of ${pool.pool}`,
    ]);
  };
  const dependsOn = new Map(profiles.map((profile) => [profile.name, profile.depends_on]));
  for (const workload of status.workloads) {
    const name = workload.workload_id;
    const start = progress(workload, later);
    const detail = nodeDetail(workload, start);
    const id = add("workload", name, detail, workload.state, workload.spec_name, { start });
    const from = addHolder(workload.owner);
    const owner = holderText(workload.owner, who);
    edges.push(["lease", from, id, 1.5, `${owner} holds the lease of ${name}`]);
    const perPool = new Map();
    for (const [domain, charge] of Object.entries(workload.charges)) {
      const pool = poolOf.get(domain);
      if (!pool) continue;
      const [declared, used] = perPool.get(pool) ?? [0, 0];
      perPool.set(pool, [declared + charge, used + (workload.usage[domain] ?? 0)]);
    }
    for (const [pool, sums] of perPool) memory(id, pool, Math.max(...sums), name);
  }
  for (const reservation of status.reservations) {
    const name = reservation.reservation_id;
    const id = add("workload", name, `Reservation, ${gib(reservation.bytes)}`, "reservation");
    const from = addHolder(reservation.owner);
    const owner = holderText(reservation.owner, who);
    edges.push(["lease", from, id, 1.5, `${owner} holds ${name}`]);
    const pool = status.pools.find((found) => found.pool === reservation.pool);
    if (pool) memory(id, pool, reservation.bytes, name);
  }
  for (const workload of status.workloads) {
    for (const needed of dependsOn.get(workload.spec_name) ?? []) {
      const running = status.workloads.filter((found) => found.spec_name === needed);
      const targets = running.length
        ? running.map((found) => `workload:${found.workload_id}`)
        : [add("workload", needed, "Not running", "idle", needed)];
      for (const target of targets) {
        const title = `${workload.workload_id} depends on ${needed}`;
        edges.push([
          "depends",
          `workload:${workload.workload_id}`,
          target,
          1.5,
          title,
          `Depends on ${target.slice("workload:".length)}${running.length ? "" : " (not running)"}`,
        ]);
      }
    }
  }
  return { nodes: [...nodes.values()], edges };
}

function chains(nodes, edges, who) {
  const byId = new Map(nodes.map((node) => [node.id, node]));
  return nodes
    .filter(({ kind, state }) => kind === "workload" && state !== "idle")
    .map(({ id, name, spec, detail, state }) => {
      const from = edges.find(([kind, , to]) => kind === "lease" && to === id);
      const uses = edges.filter(([kind, from]) => kind !== "lease" && from === id);
      return h(
        "article",
        {
          class: "chain",
          "data-key": id,
          "data-state": state,
          "data-open": spec,
          "data-workload": spec && name,
        },
        h(
          "p",
          { class: "chain-holder", title: `Owner id: ${byId.get(from[1]).raw}` },
          `Held by ${holderText(byId.get(from[1]).raw, who)}`,
        ),
        h(
          "div",
          { class: "chain-node" },
          h("strong", null, spec ? opener(name) : name),
          h("span", { class: "soft" }, detail),
        ),
        h(
          "ul",
          null,
          uses.map(([kind, from, to, , , label]) =>
            h("li", { class: `use-${kind}`, "data-key": `${kind}:${from}>${to}` }, label),
          ),
        ),
      );
    });
}

export function graph(status, profiles, { focus = null, compact = false, who, later = 0 } = {}) {
  if (!status.workloads.length && !status.reservations.length) {
    return [calm("All quiet", "Nothing is running or reserved. Start a workload to see it here.")];
  }
  const { nodes, edges } = relations(status, profiles, who, later);
  if (compact) return chains(nodes, edges, who);
  const { places, height } = layout(nodes);
  const at = ports(edges, places);
  const touching = edges.filter(([, from, to]) => focus === from || focus === to);
  const near = places.has(focus)
    ? new Set([focus, ...touching.flatMap(([, from, to]) => [from, to])])
    : null;
  const heading = (x, text) => svg("text", { class: "column", x, y: 14, "data-key": text }, text);
  return [
    svg(
      "svg",
      {
        "data-key": "graph",
        viewBox: `-2 0 ${FULL_WIDTH + 4} ${height}`,
        role: "group",
        "aria-label": edges.map(([, , , , title]) => title).join(". "),
      },
      svg(
        "defs",
        { "data-key": "defs" },
        ["lease", "memory", "depends"].map((kind) =>
          svg(
            "marker",
            {
              id: `arrow-${kind}`,
              viewBox: "0 0 8 8",
              refX: 1,
              refY: 4,
              markerWidth: 8,
              markerHeight: 8,
              markerUnits: "userSpaceOnUse",
              orient: "auto",
            },
            svg("path", { class: `arrow arrow-${kind}`, d: "M 0 0 L 8 4 L 0 8 z" }),
          ),
        ),
      ),
      heading(COLUMN.holder, "Held by"),
      heading(COLUMN.workload, "Workloads and reservations"),
      heading(COLUMN.pool, "Memory pools"),
      edges.map((found) => edge(found, places, near && focus, at.get(found))),
      [...places.values()].map((node) => drawNode(node, near)),
    ),
  ];
}
