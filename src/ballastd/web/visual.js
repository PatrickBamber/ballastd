import { icon, ring, sparkline } from "./charts.js";
import { capitalize, duration, gib, h, svg } from "./dom.js";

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
};

export function badge(workload, ending = null) {
  if (workload) {
    const text = BADGES[workload.state] ?? capitalize(workload.state);
    return h("span", { class: "state", "data-state": workload.state }, text);
  }
  if (!ending) return h("span", { class: "state", "data-state": "idle" }, "Not running");
  return h("span", { class: "state", "data-state": ending.outcome }, capitalize(ending.outcome));
}

function endingText(ending) {
  const reason = ending.reason ? `: ${REASONS[ending.reason] ?? ending.reason}` : "";
  return `${duration(ending.age_s)} ago${reason}`;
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
    const taken = pool.domains
      .filter((domain) => domain in charges)
      .reduce((sum, domain) => sum + Math.max(charges[domain], workload?.usage[domain] ?? 0), 0);
    const measured = pool.domains.some((domain) => workload?.usage[domain] != null);
    return {
      pool: pool.pool,
      measured,
      share: pool.capacity_bytes ? taken / pool.capacity_bytes : 0,
    };
  });
  const { pool, share, measured } = shares.reduce((a, b) => (b.share > a.share ? b : a));
  const percent = `${Math.round(100 * share)}%`;
  const basis = measured ? "" : ", as declared";
  return ring(share, {
    text: percent,
    of: pool,
    measured,
    title: `${workload ? "Takes" : "Would take"} ${percent} of ${pool}${basis}`,
  });
}

function card(pools, key, profile, workload, ending, activity, buttons) {
  const charges = (workload ?? profile).charges;
  const depends = profile?.depends_on ?? [];
  return h(
    "article",
    {
      class: "card",
      "data-key": key,
      "data-state": workload?.state ?? ending?.outcome ?? "idle",
    },
    h(
      "header",
      { class: "card-head", "data-key": "head" },
      poolShare(charges, workload, pools),
      h(
        "div",
        { class: "card-name" },
        h("h3", null, workload?.spec_name ?? profile.name),
        badge(workload, ending),
      ),
    ),
    h(
      "p",
      { class: "soft", "data-key": "holder" },
      profile?.driver === "docker" ? "Container" : profile ? "Process" : "Profile removed",
      workload ? `, held by ${workload.owner}` : "",
      !workload && ending ? `, ended ${endingText(ending)}` : "",
      workload?.readiness ? `, ${workload.readiness}` : "",
    ),
    h(
      "div",
      { class: "meters", "data-key": "meters" },
      Object.entries(charges).map(([domain, charge]) =>
        meter(domain, charge, workload?.usage[domain]),
      ),
    ),
    depends.length
      ? h("p", { class: "soft", "data-key": "depends" }, `Depends on ${depends.join(", ")}`)
      : null,
    serverFacts(activity),
    h("div", { class: "actions", "data-key": "actions" }, buttons),
  );
}

export function workloadCards(status, profiles, activity, { startButton, activeButtons }) {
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
        card(status.pools, `card:${name}`, profile, null, ending, null, startButton(profile)),
      ];
    }
    return active.map((workload, index) => {
      const id = workload.workload_id;
      const key = index ? `card:${name}/${id}` : `card:${name}`;
      const buttons = activeButtons(workload, profile, index === 0);
      return card(status.pools, key, profile, workload, null, live.get(id), buttons);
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

const COLUMN = { holder: 0, workload: 345, pool: 690 };
const WIDTH = 210;
const HEIGHT = 40;
const STEP = 56;
const TOP = 28;
const FULL_WIDTH = COLUMN.pool + WIDTH;

const shorten = (text, most) => (text.length > most ? `${text.slice(0, most - 1)}\u2026` : text);

const HEADINGS = [
  ["holder", "Held by"],
  ["workload", "Workloads and reservations"],
  ["pool", "Memory pools"],
];

const columns = {
  width: FULL_WIDTH,
  node: WIDTH,
  letters: 26,
  place: placeInColumns,
  link: across,
  depend: around,
};

const layers = {
  width: 340,
  node: 158,
  letters: 20,
  place: placeInLayers,
  link: down,
  depend: between,
};

function placeInLayers(nodes) {
  const places = new Map();
  const headings = [];
  let top = 0;
  for (const [kind, text] of HEADINGS) {
    const found = nodes.filter((node) => node.kind === kind);
    if (!found.length) continue;
    headings.push([0, top + 14, text]);
    const first = top + TOP;
    const last = first + Math.floor((found.length - 1) / 2) * STEP;
    found.forEach((node, index) => {
      const x = (index % 2) * (layers.width - layers.node);
      const y = first + Math.floor(index / 2) * STEP;
      places.set(node.id, { ...node, x, y, first, last });
    });
    top = last + STEP + 12;
  }
  return { places, headings, height: top };
}

function placeInColumns(nodes) {
  const counts = {};
  for (const { kind } of nodes) counts[kind] = (counts[kind] ?? 0) + 1;
  const rows = Math.max(1, ...Object.values(counts));
  const seen = {};
  const places = new Map();
  for (const node of nodes) {
    const index = seen[node.kind] ?? 0;
    seen[node.kind] = index + 1;
    const offset = ((rows - counts[node.kind]) * STEP) / 2;
    places.set(node.id, { ...node, x: COLUMN[node.kind], y: TOP + offset + index * STEP });
  }
  const headings = HEADINGS.map(([kind, text]) => [COLUMN[kind], 14, text]);
  return { places, headings, height: TOP + rows * STEP };
}

const inner = ({ x }, gap = 0) => (x ? x - gap : x + layers.node + gap);

function down(from, to) {
  const gutter = layers.width / 2;
  const middle = ({ x }) => x + layers.node / 2;
  const [y1, y2] = [from.y + HEIGHT / 2, to.y + HEIGHT / 2];
  const [bottom, top] = [from.last + HEIGHT, to.first];
  const [leaves, enters] = [from.y === from.last, to.y === to.first];
  const [x1, x2] = [leaves ? middle(from) : gutter, enters ? middle(to) : gutter];
  const half = (bottom + top) / 2;
  const start = leaves
    ? `M ${x1} ${bottom}`
    : `M ${inner(from)} ${y1} Q ${gutter} ${y1}, ${gutter} ${y1 + 12} V ${bottom}`;
  const end = enters ? "" : ` V ${y2 - 12} Q ${gutter} ${y2}, ${inner(to)} ${y2}`;
  return `${start} C ${x1} ${half}, ${x2} ${half}, ${x2} ${top}${end}`;
}

function between(from, to) {
  const gutter = layers.width / 2;
  const [y1, y2] = [from.y + HEIGHT * 0.7, to.y + HEIGHT * 0.3];
  return `M ${inner(from)} ${y1} C ${gutter} ${y1}, ${gutter} ${y2}, ${inner(to, 7)} ${y2}`;
}

function across(from, to) {
  const [x1, y1] = [from.x + WIDTH, from.y + HEIGHT / 2];
  const [x2, y2] = [to.x, to.y + HEIGHT / 2];
  const middle = (x1 + x2) / 2;
  return `M ${x1} ${y1} C ${middle} ${y1}, ${middle} ${y2}, ${x2} ${y2}`;
}

function around(from, to) {
  const x = from.x + WIDTH;
  const [y1, y2] = [from.y + HEIGHT * 0.75, to.y + HEIGHT * 0.25];
  const reach = x + 34 + Math.abs(y2 - y1) / 8;
  return `M ${x} ${y1} C ${reach} ${y1}, ${reach} ${y2}, ${x + 7} ${y2}`;
}

function edge([kind, fromId, toId, width, title], places, focus, shape) {
  const [from, to] = [places.get(fromId), places.get(toId)];
  const d = kind === "depends" ? shape.depend(from, to) : shape.link(from, to);
  const flows = kind === "memory" && ["running", "reservation"].includes(from.state);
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
      "marker-end": kind === "depends" ? "url(#arrow)" : null,
    }),
    flows ? svg("path", { class: "flow", d }) : null,
  );
}

function drawNode({ id, kind, name, detail, state, x, y }, near, { node, letters }) {
  return svg(
    "g",
    {
      class: `node node-${kind}`,
      "data-key": id,
      "data-node": id,
      "data-state": state ?? null,
      "data-dim": near && !near.has(id) ? "true" : null,
    },
    svg("title", null, `${name}, ${detail}`),
    svg("rect", { x, y, width: node, height: HEIGHT, rx: 5 }),
    svg("text", { x: x + 10, y: y + 17 }, shorten(name, letters)),
    svg("text", { class: "node-detail", x: x + 10, y: y + 32 }, shorten(detail, letters + 2)),
  );
}

function relations(status, profiles) {
  const nodes = new Map();
  const edges = [];
  const add = (kind, name, detail, state) => {
    const id = `${kind}:${name}`;
    if (!nodes.has(id)) nodes.set(id, { id, kind, name, detail, state });
    return id;
  };
  const poolOf = new Map();
  for (const pool of status.pools) {
    const left =
      pool.headroom_bytes == null ? "not measured" : `${gib(pool.headroom_bytes)} headroom`;
    add("pool", pool.pool, left);
    for (const domain of pool.domains) poolOf.set(domain, pool);
  }
  const memory = (from, pool, bytes, name) => {
    const width = 1.5 + (pool.capacity_bytes ? (12 * bytes) / pool.capacity_bytes : 0);
    edges.push([
      "memory",
      from,
      `pool:${pool.pool}`,
      width,
      `${name} takes ${gib(bytes)} of ${pool.pool}`,
    ]);
  };
  const dependsOn = new Map(profiles.map((profile) => [profile.name, profile.depends_on]));
  for (const workload of status.workloads) {
    const name = workload.workload_id;
    const id = add("workload", name, BADGES[workload.state] ?? workload.state, workload.state);
    const holder = add("holder", workload.owner, "Holder");
    edges.push(["lease", holder, id, 1.5, `${workload.owner} holds the lease of ${name}`]);
    const perPool = new Map();
    for (const [domain, charge] of Object.entries(workload.charges)) {
      const pool = poolOf.get(domain);
      if (pool)
        perPool.set(pool, (perPool.get(pool) ?? 0) + Math.max(charge, workload.usage[domain] ?? 0));
    }
    for (const [pool, bytes] of perPool) memory(id, pool, bytes, name);
  }
  for (const reservation of status.reservations) {
    const name = reservation.reservation_id;
    const id = add("workload", name, `Reservation, ${gib(reservation.bytes)}`, "reservation");
    const holder = add("holder", reservation.owner, "Holder");
    edges.push(["lease", holder, id, 1.5, `${reservation.owner} holds ${name}`]);
    const pool = status.pools.find((found) => found.pool === reservation.pool);
    if (pool) memory(id, pool, reservation.bytes, name);
  }
  for (const workload of status.workloads) {
    for (const needed of dependsOn.get(workload.spec_name) ?? []) {
      const running = status.workloads.filter((found) => found.spec_name === needed);
      const targets = running.length
        ? running.map((found) => `workload:${found.workload_id}`)
        : [add("workload", needed, "Not running", "idle")];
      for (const target of targets) {
        const title = `${workload.workload_id} depends on ${needed}`;
        edges.push(["depends", `workload:${workload.workload_id}`, target, 1.5, title]);
      }
    }
  }
  return { nodes: [...nodes.values()], edges };
}

export function graph(status, profiles, { focus = null, compact = false } = {}) {
  if (!status.workloads.length && !status.reservations.length) {
    return [calm("All quiet", "Nothing is running or reserved. Start a workload to see it here.")];
  }
  const { nodes, edges } = relations(status, profiles);
  const shape = compact ? layers : columns;
  const { places, headings, height } = shape.place(nodes);
  const touching = edges.filter(([, from, to]) => focus === from || focus === to);
  const near = places.has(focus)
    ? new Set([focus, ...touching.flatMap(([, from, to]) => [from, to])])
    : null;
  return [
    svg(
      "svg",
      {
        "data-key": compact ? "layers" : "columns",
        class: compact ? "layers" : null,
        viewBox: `-2 0 ${shape.width + 4} ${height}`,
        role: "img",
        "aria-label": edges.map(([, , , , title]) => title).join(". "),
      },
      svg(
        "defs",
        { "data-key": "defs" },
        svg(
          "marker",
          {
            id: "arrow",
            viewBox: "0 0 8 8",
            refX: 1,
            refY: 4,
            markerWidth: 8,
            markerHeight: 8,
            markerUnits: "userSpaceOnUse",
            orient: "auto",
          },
          svg("path", { class: "arrow", d: "M 0 0 L 8 4 L 0 8 z" }),
        ),
      ),
      headings.map(([x, y, text]) =>
        svg("text", { class: "column", x, y, "data-key": text }, text),
      ),
      edges.map((found) => edge(found, places, near && focus, shape)),
      [...places.values()].map((node) => drawNode(node, near, shape)),
    ),
  ];
}
