import { icon, ring } from "./charts.js";
import {
  DIRECTIONS,
  saysDirection,
  PREFERENCES,
  ROUTES,
  ROUTE_STATES,
  glyph,
  latency,
  linkState,
  matches,
  routeChips,
  tightLevel,
} from "./environments.js";
import { trouble } from "./machines.js";
import { duration, gib, gibAvailable, h, patch, svg } from "./dom.js";

const VIEW_KEY = "ballastd.view";
const PAD = 14;
const NODE = { w: 236, h: 116 };
const CENTRE = { w: 232, h: 128 };
const TREE = { centre: 124, node: 108, gap: 12, indent: 56, trunk: 18 };
const STAR = {
  2: [[162, 18], 240],
  3: [[-90, 28, 152], 178],
  4: [[-152, -28, 28, 152], 164],
  5: [[-90, -18, 52, 128, 198], 226],
  6: [[-90, -32, 32, 90, 148, 212], 228],
};

const box = (x, y, w, h) => ({ x: Math.round(x), y: Math.round(y), w, h });

function tree(count, width) {
  const centre = box(0, 0, width, TREE.centre);
  const nodes = Array.from({ length: count }, (_, index) =>
    box(
      TREE.indent,
      TREE.centre + 20 + index * (TREE.node + TREE.gap),
      width - TREE.indent,
      TREE.node,
    ),
  );
  const last = nodes.at(-1) ?? centre;
  return { mode: "tree", width, height: last.y + last.h + 4, centre, nodes };
}

function star(count, width) {
  const points = [];
  let middle = 0;
  if (count === 1) {
    const apart = Math.min(250, width * 0.24);
    middle = -apart;
    points.push([apart, 0]);
  } else if (count > 1) {
    const [angles, ry] = count === 2 && width < 960 ? [[138, 42], 330] : STAR[count];
    const rx = Math.min(420, (width - NODE.w) / 2 - 4);
    const beside = (CENTRE.w + NODE.w) / 2 + 8;
    const clear = (CENTRE.h + NODE.h) / 2 + 8;
    for (const degrees of angles) {
      const turn = (degrees * Math.PI) / 180;
      const x = rx * Math.cos(turn);
      const y = ry * Math.sin(turn);
      const under = Math.abs(x) < beside && Math.abs(y) < clear;
      points.push([x, under ? Math.sign(y || 1) * clear : y]);
    }
  }
  const halves = [CENTRE.h / 2, ...points.map(([, y]) => NODE.h / 2 + Math.abs(y))];
  const top = Math.max(CENTRE.h / 2, ...points.map(([, y]) => NODE.h / 2 - y));
  const bottom = Math.max(CENTRE.h / 2, ...points.map(([, y]) => NODE.h / 2 + y));
  const pad = count < 3 ? Math.max(40, 150 - Math.max(...halves)) : 14;
  const x = width / 2;
  const y = top + pad;
  return {
    mode: "star",
    width,
    height: Math.round(top + bottom + 2 * pad),
    centre: box(x + middle - CENTRE.w / 2, y - CENTRE.h / 2, CENTRE.w, CENTRE.h),
    nodes: points.map(([px, py]) => box(x + px - NODE.w / 2, y + py - NODE.h / 2, NODE.w, NODE.h)),
  };
}

function columns(count, width) {
  const usable = Math.min(width, 1040);
  const offset = (width - usable) / 2;
  const hub = Math.min(CENTRE.w, Math.max(176, Math.floor(usable * 0.22)));
  const wide = Math.min(236, Math.floor((usable - hub - 2 * 52) / 2));
  const left = Math.ceil(count / 2);
  const step = NODE.h + 16;
  const height = Math.max(left * step, CENTRE.h + 48) + 8;
  const nodes = Array.from({ length: count }, (_, index) => {
    const first = index < left;
    const rows = first ? left : count - left;
    const row = first ? index : index - left;
    const top = (height - rows * step + 16) / 2;
    const x = first ? offset : offset + usable - wide;
    return box(x, top + row * step, wide, NODE.h);
  });
  return {
    mode: "columns",
    width,
    height,
    centre: box(width / 2 - hub / 2, height / 2 - CENTRE.h / 2, hub, CENTRE.h),
    nodes,
  };
}

export function layout(count, width) {
  if (width < 700) return tree(count, width);
  if (count <= 2 || (count <= 6 && width >= (count === 6 ? 800 : 760))) return star(count, width);
  return columns(count, width);
}

const mid = ({ x, y, w, h }) => [x + w / 2, y + h / 2];

function clip(area, towards, margin = 7) {
  const [cx, cy] = mid(area);
  const [dx, dy] = [towards[0] - cx, towards[1] - cy];
  const reach = Math.min(
    (area.w / 2 + margin) / Math.max(1e-6, Math.abs(dx)),
    (area.h / 2 + margin) / Math.max(1e-6, Math.abs(dy)),
  );
  return [cx + dx * reach, cy + dy * reach];
}

export function curve(found, index, bow = 0) {
  const { mode, centre, nodes } = found;
  const node = nodes[index];
  const [cx, cy] = mid(centre);
  const [nx, ny] = mid(node);
  if (mode === "tree") {
    const from = [TREE.trunk, ny + bow];
    const to = [node.x - 4, ny + bow];
    return [from, from, to, to];
  }
  if (mode === "columns") {
    const side = nx < cx ? -1 : 1;
    const beside = nodes.filter((other) => mid(other)[0] < cx === side < 0);
    const row = beside.indexOf(node);
    const spread = Math.min(20, (centre.h - 36) / Math.max(1, beside.length - 1));
    const from = [cx + side * (centre.w / 2 + 7), cy + (row - (beside.length - 1) / 2) * spread];
    const to = [side < 0 ? node.x + node.w + 7 : node.x - 7, ny];
    const lean = (to[0] - from[0]) / 2;
    return [from, [from[0] + lean, from[1] + bow], [to[0] - lean, to[1] + bow], to];
  }
  const from = clip(centre, [nx, ny]);
  const to = clip(node, [cx, cy]);
  const [dx, dy] = [to[0] - from[0], to[1] - from[1]];
  const length = Math.hypot(dx, dy) || 1;
  const [px, py] = [(-dy / length) * bow, (dx / length) * bow];
  return [
    from,
    [from[0] + dx / 3 + px, from[1] + dy / 3 + py],
    [from[0] + (2 * dx) / 3 + px, from[1] + (2 * dy) / 3 + py],
    to,
  ];
}

const point = ([x, y]) => `${x.toFixed(1)} ${y.toFixed(1)}`;
const trace = ([a, b, c, d]) => `M ${point(a)} C ${point(b)} ${point(c)} ${point(d)}`;

function head(tip, from) {
  const [dx, dy] = [tip[0] - from[0], tip[1] - from[1]];
  const length = Math.hypot(dx, dy) || 1;
  const [ux, uy] = [dx / length, dy / length];
  const back = [tip[0] - ux * 10, tip[1] - uy * 10];
  const wings = [-5.5, 5.5].map((side) => [back[0] - uy * side, back[1] + ux * side]);
  return `M ${point(tip)} L ${point(wings[0])} L ${point(wings[1])} Z`;
}

const sees = (item) => item.direction === "out" || item.direction === "both";
const seenBy = (item) => item.direction === "in" || item.direction === "both";

function linkShape(found, item, index, match) {
  const state = linkState(item);
  const bent = found.mode === "star" ? 16 : 0;
  const shape = curve(found, index, bent);
  const [a, b, c, d] = shape;
  const way = trace(shape);
  const live = state === "live";
  const centre = [0, 1].map((axis) => (a[axis] + 3 * b[axis] + 3 * c[axis] + d[axis]) / 8);
  const spare =
    live && found.mode !== "tree" ? item.routes.filter((route) => route.state !== "in_use") : [];
  const pulse = (name) =>
    svg("path", { class: `pulse ${name}`, "data-key": name, pathLength: 100, d: way });
  const straight = found.mode === "tree";
  const arrows = !(straight && state === "offline");
  return svg(
    "g",
    {
      class: "link",
      "data-key": `link:${item.id}`,
      "data-state": state,
      "data-direction": item.direction,
      "data-match": match,
    },
    spare.slice(0, 2).map((route, at) =>
        svg("path", {
          class: "link-spare",
          "data-key": `spare:${route.kind}`,
          "data-state": route.state,
          d: trace(curve(found, index, bent + (at ? -20 : 22))),
        }),
      ),
    svg("path", { class: "link-line", "data-key": "line", pathLength: 100, d: way }),
    live && sees(item) && pulse("out"),
    live && seenBy(item) && pulse("back"),
    state === "reconnecting" && pulse("seek"),
    arrows &&
      sees(item) &&
      svg("path", { class: "link-head", "data-key": "to", d: head(d, straight ? a : c) }),
    arrows &&
      seenBy(item) &&
      svg("path", { class: "link-head", "data-key": "from", d: head(a, straight ? d : b) }),
    state === "offline" &&
      svg(
        "g",
        { class: "link-cut", "data-key": "cut", transform: `translate(${point(centre)})` },
        svg("circle", { r: 9 }),
        svg("path", { d: "M -3.5 -3.5 L 3.5 3.5 M 3.5 -3.5 L -3.5 3.5" }),
      ),
  );
}

export function spoken(item) {
  const used = item.routes.find((route) => route.state === "in_use");
  const free = item.main?.share == null ? null : `${gibAvailable(item.main.room)} for new work`;
  return [
    item.self ? `${item.name}, this device` : item.name,
    item.word,
    item.self ? null : saysDirection(item, "long"),
    used && `${ROUTES[used.kind] ?? used.kind} in use ${latency(used.latency_ms) ?? ""}`.trim(),
    free,
    "Show details",
  ]
    .filter(Boolean)
    .join(". ");
}

function memoryRing(item) {
  if (item.main?.share == null) return null;
  const { share, pool, room, level } = item.main;
  return h(
    "span",
    { class: "node-ring", "data-key": "ring", "data-low": tightLevel(level) ? "" : null },
    ring(share, {
      measured: true,
      title: `${gibAvailable(room)} of ${pool} for new work`,
      text: `${Math.floor(share * 100)}%`,
    }),
  );
}

function node(item, area, chosen, query) {
  const sign = DIRECTIONS[item.direction];
  const main = item.main;
  const free = main?.share == null ? null : `${Math.floor(main.room / 2 ** 30)} GiB for new work`;
  return h(
    "li",
    {
      class: item.self ? "map-node hub" : "map-node",
      "data-key": `node:${item.id}`,
      "data-state": item.state,
      "data-direction": item.direction,
      "data-match": query ? (matches(item, query) ? "yes" : "no") : null,
      "data-chosen": chosen === item.id ? "" : null,
      "data-x": area.x,
      "data-y": area.y,
      "data-w": area.w,
      "data-h": area.h,
    },
    h(
      "button",
      {
        type: "button",
        class: "node-main",
        "data-key": "main",
        "data-node": item.id,
        "data-cx": area.x + area.w / 2,
        "data-cy": area.y + area.h / 2,
        "aria-label": spoken(item),
        "aria-expanded": String(chosen === item.id),
      },
      h(
        "span",
        { class: "node-top" },
        h("span", { class: "node-icon" }, glyph(item.kind)),
        h("span", { class: "node-name" }, item.name),
      ),
      h(
        "span",
        { class: "node-state" },
        h("i", { "aria-hidden": "true" }),
        h("span", { class: "node-word" }, item.word),
        !item.self && sign && h("span", { class: "node-sign" }, `${sign.sign} ${sign.short}`),
        item.self && h("span", { class: "node-sign" }, "This device"),
      ),
      h(
        "span",
        { class: "node-foot" },
        item.routes.length && !item.self ? routeChips(item.routes, 2, true) : null,
        (item.self || !item.routes.length) &&
          h(
            "span",
            { class: "node-free" },
            free ??
              (item.inbound
                ? item.seen == null
                  ? "Not seen yet"
                  : `Seen ${duration(item.seen)} ago`
                : "No reading yet"),
          ),
      ),
    ),
    memoryRing(item),
    item.inbound &&
      h(
        "button",
        {
          type: "button",
          class: "node-extra",
          "data-key": "extra",
          "data-machine": "see-too",
          "data-id": item.id,
          "aria-label": `See ${item.name} too`,
        },
        "See it too",
      ),
  );
}

function ghost(area) {
  return h(
    "li",
    {
      class: "map-node ghost",
      "data-key": "node:add",
      "data-x": area.x,
      "data-y": area.y,
      "data-w": area.w,
      "data-h": area.h,
    },
    h(
      "button",
      { type: "button", class: "node-main", "data-key": "main", "data-machine": "add" },
      icon("add"),
      h("span", { class: "node-name" }, "Add a machine"),
    ),
  );
}

function spine(found, items) {
  if (found.mode !== "tree" || !items.length) return null;
  const [, last] = mid(found.nodes.at(-1));
  return svg("path", {
    class: "link-spine",
    "data-key": "spine",
    d: `M ${TREE.trunk} ${found.centre.h + 4} V ${last}`,
  });
}

const sample = (state, direction) => {
  const line = svg("path", { class: "link-line", d: "M 4 7 H 30" });
  return svg(
    "svg",
    { class: "legend-line", viewBox: "0 0 34 14", "aria-hidden": "true" },
    svg(
      "g",
      { class: "link", "data-state": state },
      line,
      direction && svg("path", { class: "link-head", d: head([33, 7], [20, 7]) }),
      direction === "both" && svg("path", { class: "link-head", d: head([1, 7], [14, 7]) }),
    ),
  );
};

const legend = () =>
  h(
    "ul",
    { class: "map-legend", "data-key": "legend", "aria-hidden": "true" },
    [
      ["live", "both", "See each other"],
      ["live", "out", "Arrow: can see"],
      ["standby", null, "Standby"],
      ["offline", null, "Offline"],
    ].map(([state, direction, text]) => h("li", null, sample(state, direction), text)),
  );

function meter({ pool, room, capacity, share, level }) {
  return h(
    "div",
    { class: "mem-meter", "data-key": pool, "data-low": tightLevel(level) ? "" : null },
    h(
      "p",
      null,
      h("strong", null, share == null ? "Not measured" : `${gibAvailable(room)} for new work`),
      h("span", { class: "soft" }, capacity == null ? pool : `of ${gib(capacity)} ${pool}`),
    ),
    share != null &&
      svg(
        "svg",
        { viewBox: "0 0 100 8", preserveAspectRatio: "none", "aria-hidden": "true" },
        svg("rect", { class: "mem-track", width: 100, height: 8, rx: 2 }),
        svg("rect", {
          class: "mem-used",
          width: (100 * (1 - share)).toFixed(1),
          height: 8,
          rx: 2,
        }),
      ),
  );
}

const ACCESS = { control: "Full control", read: "View only" };

const accessRow = (from, to, access, key) =>
  h(
    "li",
    { "data-key": key, "data-open": access === null || access === "unknown" ? null : "" },
    h("span", { class: "access-from" }, from),
    h("span", { class: "access-arrow", "aria-label": "may see" }, access === null ? "✕" : access === "unknown" ? "?" : "→"),
    h("span", { class: "access-to" }, to),
    h("span", { class: "tag" }, access === null ? "No access" : access === "unknown" ? "Not known" : (ACCESS[access] ?? "Allowed")),
  );

const actionButton = (action, id, text, tone = null) =>
  h(
    "button",
    {
      type: "button",
      class: tone,
      "data-key": `${action}:${id}`,
      "data-machine": action,
      "data-id": id,
    },
    text,
  );

function panelActions(item, canControl) {
  const found = [];
  if (!item.inbound) {
    found.push(
      h(
        "button",
        { type: "button", class: "primary", "data-key": "open", "data-environment": item.id },
        "Open",
      ),
    );
  }
  if (!canControl || item.self) return found;
  if (item.inbound) {
    found.push(actionButton("see-too", item.id, "See it too", "primary"));
    found.push(actionButton("revoke", item.id, "Revoke its access", "danger"));
    return found;
  }
  if (item.linkable && item.offer !== "pending" && item.theirs !== "control") {
    found.push(actionButton("two-way", item.id, "Make it two-way"));
  }
  if (item.reason && trouble(item.reason, item.name).pair) {
    found.push(actionButton("pair-again", item.id, "Pair again"));
  }
  found.push(
    actionButton(item.unlinkable ? "unlink" : "disconnect", item.id, "Unlink", "danger"),
  );
  return found;
}

function offerLine(item) {
  const text = {
    pending: `${item.name} still has to accept the way back.`,
    needs_update: `${item.name} needs ballastd 0.5.3 before it can see this device.`,
  }[item.offer];
  return text && h("p", { class: "panel-note", "data-key": "offer" }, text);
}

export function panelView(item, { canControl, links }) {
  const why = item.reason ? trouble(item.reason, item.name) : null;
  const sign = DIRECTIONS[item.direction];
  const watchers = item.self ? (links?.dashboards ?? []).filter((entry) => entry.access) : [];
  const workloads = item.status?.workloads ?? [];
  return [
    h(
      "header",
      { class: "panel-head", "data-key": "head", "data-state": item.state },
      h("span", { class: "node-icon" }, glyph(item.kind)),
      h(
        "div",
        null,
        h("h2", { id: "panel-name", tabindex: "-1", "data-name": "" }, item.name),
        h(
          "p",
          { class: "node-state" },
          h("i", { "aria-hidden": "true" }),
          h("span", null, item.word),
          sign && h("span", { class: "node-sign" }, `${sign.sign} ${sign.short}`.trim()),
        ),
      ),
      h(
        "button",
        { type: "button", class: "square", "data-close": "", "aria-label": "Close details" },
        "×",
      ),
    ),
    why &&
      h(
        "p",
        { class: "todo panel-why", "data-key": "why" },
        h("strong", null, why.title),
        h("span", null, why.todo),
      ),
    item.lastOk != null &&
      item.state !== "online" &&
      h("p", { class: "soft", "data-key": "last" }, `Last answered ${duration(item.lastOk)} ago`),
    offerLine(item),
    item.routes.length > 0 &&
      h(
        "section",
        { "data-key": "routes" },
        h("h3", null, "Reached by"),
        h(
          "ul",
          { class: "route-list" },
          item.routes.map((route) =>
            h(
              "li",
              { "data-key": `${route.kind}:${route.address ?? ""}`, "data-state": route.state },
              h("i", { "aria-hidden": "true" }),
              h("strong", null, ROUTES[route.kind] ?? route.kind),
              h("span", { class: "soft" }, ROUTE_STATES[route.state] ?? route.state),
              h("span", { class: "route-figure" }, latency(route.latency_ms) ?? ""),
              route.address && h("code", { class: "soft" }, route.address),
            ),
          ),
        ),
      ),
    !item.self &&
      h(
        "section",
        { "data-key": "access" },
        h("h3", null, "Access"),
        h(
          "ul",
          { class: "access-list" },
          !item.inbound && accessRow("You", item.name, item.access, "mine"),
          accessRow(item.name, "You", item.theirs, "theirs"),
          item.inbound && accessRow("You", item.name, null, "mine"),
        ),
      ),
    watchers.length > 0 &&
      h(
        "section",
        { "data-key": "watchers" },
        h("h3", null, "Can see this device"),
        h(
          "ul",
          { class: "access-list" },
          watchers.map((entry) =>
            accessRow(
              entry.name || `Dashboard ${entry.fingerprint.slice(0, 8)}`,
              "You",
              entry.access,
              entry.fingerprint,
            ),
          ),
        ),
      ),
    item.pools.length > 0 &&
      h(
        "section",
        { "data-key": "memory" },
        h("h3", null, "Memory"),
        item.pools.map(meter),
      ),
    item.status &&
      h(
        "section",
        { "data-key": "workloads" },
        h("h3", null, "Workloads"),
        workloads.length
          ? h(
              "ul",
              { class: "panel-workloads" },
              workloads.slice(0, 5).map((workload) =>
                h(
                  "li",
                  { "data-key": workload.workload_id, "data-state": workload.state },
                  h("strong", null, workload.spec_name),
                  h("span", { class: "soft" }, workload.state),
                ),
              ),
              workloads.length > 5 &&
                h("li", { class: "soft", "data-key": "more" }, `${workloads.length - 5} more`),
            )
          : h("p", { class: "soft" }, "Nothing is running"),
      ),
    canControl &&
      !item.inbound &&
      item.preference &&
      h(
        "section",
        { "data-key": "preference" },
        h("h3", null, "When new work needs a machine"),
        h(
          "div",
          { class: "segmented", role: "group", "aria-label": "Preference" },
          Object.entries(PREFERENCES).map(([value, text]) =>
            h(
              "button",
              {
                type: "button",
                "data-key": value,
                "data-machine": "prefer",
                "data-id": item.id,
                "data-value": value,
                "aria-pressed": String(item.preference === value),
              },
              text,
            ),
          ),
        ),
      ),
    h("div", { class: "panel-actions", "data-key": "actions" }, panelActions(item, canControl)),
  ].filter(Boolean);
}

const narrow = () => matchMedia("(max-width: 69.99rem)").matches;

export function fleetView({ redraw }) {
  const $ = (id) => document.getElementById(id);
  let view = sessionStorage.getItem(VIEW_KEY) === "list" ? "list" : "map";
  let query = "";
  let chosen = null;
  let shown = false;

  const show = (next) => {
    view = next;
    sessionStorage.setItem(VIEW_KEY, next);
  };

  const buttons = () => [...$("fleet-map").querySelectorAll("[data-node]")];

  function close({ refocus = false } = {}) {
    const last = chosen;
    chosen = null;
    if ($("sheet").open) $("sheet").close();
    redraw();
    if (refocus) buttons().find((button) => button.dataset.node === last)?.focus();
  }

  function choose(id, keyboard) {
    chosen = chosen === id && !narrow() ? null : id;
    redraw();
    if (chosen && keyboard) {
      const panel = narrow() ? $("sheet-body") : $("machine-panel");
      panel.querySelector("[data-name]")?.focus();
    }
  }

  function toolbar(items, pairs, canControl) {
    const found = items.filter((item) => matches(item, query)).length;
    return [
      h(
        "div",
        { class: "segmented", "data-key": "views", role: "group", "aria-label": "Show as" },
        [
          ["map", "Map"],
          ["list", "List"],
        ].map(([name, text]) =>
          h(
            "button",
            {
              type: "button",
              "data-key": name,
              "data-view": name,
              "aria-pressed": String(view === name),
            },
            text,
          ),
        ),
      ),
      h("input", {
        type: "search",
        class: "find",
        "data-key": "find",
        "data-find": "",
        placeholder: "Find a machine",
        "aria-label": "Find a machine",
        autocomplete: "off",
      }),
      h(
        "p",
        { class: "find-count soft", "data-key": "count", role: "status" },
        !query.trim() ? "" : found ? `${found} of ${items.length}` : "No machine matches",
      ),
      canControl &&
        pairs > 0 &&
        h(
          "button",
          { type: "button", class: "fleet-all", "data-key": "fleet", "data-machine": "fleet" },
          icon("share"),
          h("span", null, "Connect the whole fleet"),
          h("span", { class: "count" }, String(pairs)),
        ),
    ].filter(Boolean);
  }

  function drawMap(items, offerAdd) {
    const area = $("fleet-map");
    const hub = items.find((item) => item.self);
    const others = items.filter((item) => !item.self);
    const lonely = !others.length && offerAdd;
    const found = layout(others.length + (lonely ? 1 : 0), (area.clientWidth || 988) - 2 * PAD);
    const wanted = query.trim();
    const links = others.map((item, index) =>
      linkShape(found, item, index, wanted ? (matches(item, wanted) ? "yes" : "no") : null),
    );
    patch(
      area,
      hub
        ? [
            h(
              "div",
              { class: "map-canvas", "data-key": "canvas", "data-mode": found.mode },
              svg(
                "svg",
                {
                  class: "map-links",
                  "data-key": "links",
                  width: found.width,
                  height: found.height,
                  viewBox: `0 0 ${found.width} ${found.height}`,
                  "aria-hidden": "true",
                },
                spine(found, others),
                links,
              ),
              h(
                "ul",
                { class: "map-nodes", "data-key": "nodes", "aria-label": "Machines" },
                node(hub, found.centre, chosen, wanted),
                others.map((item, index) => node(item, found.nodes[index], chosen, wanted)),
                lonely && ghost(found.nodes[0]),
              ),
            ),
            others.length > 0 && legend(),
          ].filter(Boolean)
        : [],
    );
    for (const canvas of area.querySelectorAll("[data-mode]")) {
      canvas.style.height = `${found.height + 2 * PAD}px`;
    }
    for (const item of area.querySelectorAll("[data-x]")) {
      item.style.left = `${item.dataset.x}px`;
      item.style.top = `${item.dataset.y}px`;
      item.style.width = `${item.dataset.w}px`;
      item.style.height = `${item.dataset.h}px`;
    }
  }

  function draw({ all, items, links, canControl, pairs }) {
    shown = all;
    $("fleet-bar").hidden = !all;
    $("fleet-stage").hidden = !all || view !== "map";
    patch($("fleet-bar"), all ? toolbar(items, pairs, canControl) : []);
    const item = all && view === "map" ? items.find((found) => found.id === chosen) : null;
    if (!item) chosen = null;
    const sheet = narrow();
    const panel = $("machine-panel");
    panel.hidden = !item || sheet;
    patch(panel, item && !sheet ? panelView(item, { canControl, links }) : []);
    patch($("sheet-body"), item && sheet ? panelView(item, { canControl, links }) : []);
    if (item && sheet && !$("sheet").open) $("sheet").showModal();
    if ((!item || !sheet) && $("sheet").open) $("sheet").close();
    if (all && view === "map") drawMap(items, canControl && links?.enabled);
    else patch($("fleet-map"), []);
  }

  $("fleet-bar").addEventListener("click", (event) => {
    const next = event.target.closest("[data-view]")?.dataset.view;
    if (!next) return;
    show(next);
    redraw();
  });
  $("fleet-bar").addEventListener("input", (event) => {
    query = event.target.value;
    redraw();
  });
  $("fleet-bar").addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || !query.trim()) return;
    event.preventDefault();
    const first =
      view === "map"
        ? buttons().find((button) => button.closest("[data-match=yes]"))
        : $("fleet").querySelector("[data-environment]");
    first?.focus();
  });
  $("fleet-map").addEventListener("click", (event) => {
    const id = event.target.closest("[data-node]")?.dataset.node;
    if (id) choose(id, event.detail === 0);
  });
  $("fleet-map").addEventListener("keydown", (event) => {
    if (event.key === "Escape" && chosen) return close({ refocus: true });
    const way = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[
      event.key
    ];
    const from = event.target.closest("[data-node]");
    if (!way || !from) return;
    event.preventDefault();
    const [x, y] = [Number(from.dataset.cx), Number(from.dataset.cy)];
    let best = null;
    let least = Infinity;
    for (const button of buttons()) {
      const dx = Number(button.dataset.cx) - x;
      const dy = Number(button.dataset.cy) - y;
      const along = dx * way[0] + dy * way[1];
      if (button === from || along <= 4) continue;
      const cost = along + 2 * Math.abs(dx * way[1] + dy * way[0]);
      if (cost < least) [best, least] = [button, cost];
    }
    best?.focus();
  });
  $("machine-panel").addEventListener("keydown", (event) => {
    if (event.key === "Escape") close({ refocus: true });
  });
  $("machine-panel").addEventListener("click", (event) => {
    if (event.target.closest("[data-close]")) close({ refocus: true });
  });
  $("sheet").addEventListener("click", (event) => {
    const action = event.target.closest("[data-machine]")?.dataset.machine;
    if (event.target === $("sheet") || event.target.closest("[data-close]")) close();
    else if (action && action !== "prefer") close();
  });
  $("sheet").addEventListener("close", () => {
    if (!$("sheet").open && chosen && narrow()) {
      chosen = null;
      redraw();
    }
  });
  globalThis.addEventListener?.("resize", () => shown && redraw());

  return {
    draw,
    listed: () => (view === "list" ? query : null),
    open(next = "map") {
      show(next);
    },
    reset() {
      chosen = null;
      query = "";
      for (const field of $("fleet-bar").querySelectorAll("[data-find]")) field.value = "";
      if ($("sheet").open) $("sheet").close();
      $("sheet-body").replaceChildren();
    },
  };
}
