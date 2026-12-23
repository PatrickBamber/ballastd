import { duration, h, svg } from "./dom.js";

const ICONS = {
  start: "M5 3.5v9l7.5-4.5z",
  stop: "M4 4h8v8H4z",
  evict: "M3 11.5h10M8 2.5 3.5 8.5h9z",
  drain: "M8 2c2.6 3.2 4 5.2 4 7a4 4 0 0 1-8 0c0-1.800 1.400-3.800 4-7z",
  optimise: "M8 1.5 9.6 6.400 14.500 8 9.600 9.600 8 14.500 6.400 9.600 1.500 8 6.400 6.400z",
  renew: "M13 8a5 5 0 1 1-1.500-3.600M13 2.500v3h-3",
  release: "M4.500 7.500V5a3.500 3.500 0 0 1 6.700-1.400M3.500 7.500h9v6h-9z",
  refresh: "M13 8a5 5 0 1 1-1.500-3.600M13 2.500v3h-3",
  cpu: "M4.500 4.500h7v7h-7zM6 1.500v3M10 1.500v3M6 11.500v3M10 11.500v3M1.500 6h3M1.500 10h3M11.500 6h3M11.500 10h3",
  down: "M8 2.500v9M4 8l4 4 4-4",
  up: "M8 13.500v-9M4 8l4-4 4 4",
};
const SOLID = new Set(["start", "stop"]);

export const icon = (name) =>
  svg(
    "svg",
    { class: SOLID.has(name) ? "icon solid" : "icon", viewBox: "0 0 16 16", "aria-hidden": "true" },
    svg("path", { d: ICONS[name] }),
  );

const KEEP_MS = 5 * 60 * 1000;
const LEAST_MS = 15 * 1000;
const GAP_MS = 15 * 1000;
const HEIGHT = 100;
const WIDTH = 300;

const histories = new Map();

export function record(name, value, format, at = performance.now()) {
  if (value == null) return;
  const history = histories.get(name) ?? { points: [], format };
  history.points = history.points.filter((point) => at - point.at <= KEEP_MS);
  history.points.push({ at, value });
  histories.set(name, history);
}

export const forget = () => histories.clear();

function place(points, limit) {
  const last = points.at(-1).at;
  const span = Math.max(LEAST_MS, last - points[0].at);
  const top = limit ?? Math.max(...points.map(({ value }) => value));
  return points.map(({ at, value }) => ({
    at,
    value,
    x: WIDTH * (1 - (last - at) / span),
    y: HEIGHT - 4 - (HEIGHT - 8) * (top > 0 ? Math.min(1, Math.max(0, value / top)) : 0),
  }));
}

export function sparkline(name, { label, limit = null }) {
  const history = histories.get(name);
  if (!history || history.points.length < 2) {
    return h(
      "div",
      { class: "spark waiting", "data-key": `spark:${name}` },
      "Collecting history\u2026",
    );
  }
  const runs = [];
  let before = null;
  for (const point of place(history.points, limit)) {
    if (!before || point.at - before.at > GAP_MS) runs.push([]);
    runs.at(-1).push(point);
    before = point;
  }
  const trace = (run) => run.map(({ x, y }) => `${x.toFixed(1)} ${y.toFixed(1)}`).join(" L ");
  const line = runs.map((run) => `M ${trace(run)}`).join(" ");
  const area = runs
    .map((run) => `M ${run[0].x.toFixed(1)} ${HEIGHT} L ${trace(run)} V ${HEIGHT} Z`)
    .join(" ");
  const minutes = duration((before.at - history.points[0].at) / 1000);
  return h(
    "div",
    {
      class: "spark",
      "data-key": `spark:${name}`,
      "data-history": name,
      "data-limit": limit,
      role: "img",
      "aria-label": `${label} over the last ${minutes}, now ${history.format(before.value)}`,
    },
    svg(
      "svg",
      { viewBox: `0 0 ${WIDTH} ${HEIGHT}`, preserveAspectRatio: "none", "aria-hidden": "true" },
      svg("path", { class: "spark-area", d: area }),
      svg("path", { class: "spark-line", d: line }),
      svg("path", { class: "spark-end", d: `M ${before.x.toFixed(1)} ${before.y.toFixed(1)} h 0` }),
    ),
  );
}

export function readAt(element, share) {
  const history = histories.get(element.dataset.history);
  if (!history) return null;
  const limit = element.dataset.limit == null ? null : Number(element.dataset.limit);
  const points = place(history.points, limit);
  const nearest = points.reduce((best, point) =>
    Math.abs(point.x - share * WIDTH) < Math.abs(best.x - share * WIDTH) ? point : best,
  );
  const ago = (performance.now() - nearest.at) / 1000;
  return {
    left: nearest.x / WIDTH,
    top: nearest.y / HEIGHT,
    text: `${history.format(nearest.value)}, ${duration(ago)} ago`,
  };
}

const RADIUS = 26;
const AROUND = 2 * Math.PI * RADIUS;

export function ring(share, { text, of, measured, title }) {
  const drawn = Math.min(1, Math.max(0, share));
  return h(
    "div",
    {
      class: "ring",
      "data-key": "ring",
      "data-measured": measured ? "true" : null,
      role: "img",
      "aria-label": title,
      title,
    },
    svg(
      "svg",
      { viewBox: "0 0 64 64" },
      svg("circle", { class: "ring-track", cx: 32, cy: 32, r: RADIUS }),
      svg("circle", {
        class: "ring-fill",
        cx: 32,
        cy: 32,
        r: RADIUS,
        "stroke-dasharray": AROUND.toFixed(2),
        "stroke-dashoffset": (AROUND * (1 - drawn)).toFixed(2),
      }),
    ),
    h("span", null, text, h("small", null, of)),
  );
}
