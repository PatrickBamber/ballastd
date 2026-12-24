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
  lock: "M4 7.500h8v6H4zM5.500 7.500V5.500a2.500 2.500 0 0 1 5 0v2",
  settings:
    "M8 5.800a2.200 2.200 0 1 0 0 4.400 2.200 2.200 0 0 0 0-4.400M8 1.800v2M8 12.200v2M1.800 8h2M12.200 8h2M3.600 3.600l1.400 1.400M11 11l1.400 1.400M12.400 3.600 11 5M5 11l-1.400 1.400",
  cpu: "M4.500 4.500h7v7h-7zM6 1.500v3M10 1.500v3M6 11.500v3M10 11.500v3M1.500 6h3M1.500 10h3M11.500 6h3M11.500 10h3",
  down: "M8 2.500v9M4 8l4 4 4-4",
  up: "M8 13.500v-9M4 8l4-4 4 4",
  key: "M10 2.500a3.500 3.500 0 1 0 0 7 3.500 3.500 0 0 0 0-7M7.500 8.500 2.500 13.500M4.500 11.500l1.500 1.500",
  tick: "M3 8.500l3.500 3.500L13 4.500",
  add: "M8 3v10M3 8h10",
  share: "M8 10V2.500M5 5l3-3 3 3M4 7.500H3v6h10v-6h-1",
  shrink: "M3 8h10M8 2v3.500M6 4l2 2 2-2M8 14v-3.500M6 12l2-2 2 2",
  grow: "M3 8h10M8 6V2M6 4l2-2 2 2M8 10v4M6 12l2 2 2-2",
  clock: "M8 2a6 6 0 1 0 0 12A6 6 0 0 0 8 2M8 5v3.500l2.500 1.500",
  layers: "M8 2 2 5.500 8 9l6-3.500zM2 10l6 3.500L14 10",
  floor: "M2 12.500h12M4 12.500v-3M8 12.500v-3M12 12.500v-3M2 6h12",
  warn: "M8 2 1.500 13.500h13zM8 6.500v3M8 11.500v.200",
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

export function replay(name, points, format, gap) {
  histories.set(name, { points, format, gap });
}

export const forget = () => histories.clear();

const topOf = (points, limit) => Math.max(limit ?? 0, ...points.map(({ value }) => value));

function place(points, limit) {
  const last = points.at(-1).at;
  const span = Math.max(LEAST_MS, last - points[0].at);
  const top = topOf(points, limit);
  return points.map(({ at, value }) => ({
    at,
    value,
    x: WIDTH * (1 - (last - at) / span),
    y: level(top > 0 ? value / top : 0),
  }));
}

const level = (share) => HEIGHT - 4 - (HEIGHT - 8) * Math.min(1, Math.max(0, share));

export function sparkline(name, { label, limit = null, mark = null }) {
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
    if (!before || point.at - before.at > (history.gap ?? GAP_MS)) runs.push([]);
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
      mark == null || !limit
        ? null
        : svg("path", {
            class: "spark-mark",
            d: `M 0 ${level(mark / topOf(history.points, limit)).toFixed(1)} H ${WIDTH}`,
          }),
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

const ARC = Math.PI * 26;

export function gauge(share) {
  const d = "M 6 32 A 26 26 0 0 1 58 32";
  const drawn = Math.min(1, Math.max(0, share));
  return svg(
    "svg",
    { class: "gauge", viewBox: "0 0 64 36", "aria-hidden": "true" },
    svg("path", { class: "gauge-track", d }),
    svg("path", {
      class: "gauge-fill",
      d,
      "stroke-dasharray": ARC.toFixed(2),
      "stroke-dashoffset": (ARC * (1 - drawn)).toFixed(2),
    }),
  );
}

const RADIUS = 26;
const AROUND = 2 * Math.PI * RADIUS;

export function ring(share, { text, measured, title }) {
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
    h("span", null, text),
  );
}
