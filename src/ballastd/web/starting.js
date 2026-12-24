import { duration, h, svg } from "./dom.js";

const RADIUS = 26;
const AROUND = 2 * Math.PI * RADIUS;
const LATE = 1.15;

export const isStarting = (state) => state === "starting" || state === "reserved";

export const startingSoon = (status) =>
  Boolean(status?.workloads.some(({ state }) => isStarting(state)));

export function usually(seconds) {
  if (seconds == null) return null;
  const about =
    seconds < 90
      ? `${Math.max(1, Math.round(seconds / 5) * 5)} s`
      : `${Math.round(seconds / 60)} min`;
  return `usually about ${about}`;
}

export function progress(workload, later = 0) {
  if (!workload || !isStarting(workload.state)) return null;
  const since = workload.starting_for_s;
  const typical = workload.typical_start_s > 0 ? workload.typical_start_s : null;
  const elapsed = since == null ? null : since + later;
  const share =
    elapsed == null || typical == null
      ? null
      : elapsed < typical
        ? (0.9 * elapsed) / typical
        : 0.9 + 0.09 * (1 - typical / elapsed);
  const longer = share != null && elapsed > typical * LATE;
  return {
    elapsed,
    typical,
    share,
    longer,
    usual: longer ? "longer than usual" : usually(typical),
  };
}

const SILENT = /Connection(Reset|Refused|Aborted)Error|RemoteDisconnected|TimeoutError|timed out/;

export function readinessText(workload) {
  const detail = workload?.readiness;
  if (!detail) return null;
  return isStarting(workload.state) && SILENT.test(detail)
    ? "its server does not answer yet, which is normal while it loads"
    : detail;
}

const clock = (seconds) => {
  const s = Math.floor(seconds);
  return s < 3600 ? `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}` : duration(s);
};

export function startText({ elapsed, usual }) {
  return ["Starting", elapsed == null ? null : duration(elapsed), usual]
    .filter(Boolean)
    .join(" · ");
}

export function startRing(info, name) {
  const { elapsed, share, longer } = info;
  const arc = share ?? 0.28;
  return h(
    "div",
    {
      class: "ring start-ring",
      "data-key": "ring",
      "data-unknown": share == null ? "true" : null,
      "data-late": longer ? "true" : null,
      role: "progressbar",
      "aria-label": `${name} is starting`,
      "aria-valuemin": "0",
      "aria-valuemax": "100",
      "aria-valuenow": share == null ? null : String(Math.floor(100 * share)),
      "aria-valuetext": startText(info),
    },
    svg(
      "svg",
      { viewBox: "0 0 64 64", "aria-hidden": "true" },
      svg("circle", { class: "ring-track", cx: 32, cy: 32, r: RADIUS }),
      svg("circle", {
        class: "ring-fill",
        cx: 32,
        cy: 32,
        r: RADIUS,
        "stroke-dasharray": AROUND.toFixed(2),
        "stroke-dashoffset": (AROUND * (1 - arc)).toFixed(2),
      }),
    ),
    h("span", { "aria-hidden": "true" }, elapsed == null ? "…" : clock(elapsed)),
  );
}

export function startWords(info) {
  return h(
    "p",
    { class: "start-words", "data-key": "start", "data-late": info.longer ? "true" : null },
    h("strong", null, "Starting"),
    info.elapsed == null ? null : h("span", { class: "num" }, duration(info.elapsed)),
    info.usual ? h("span", { class: "soft" }, info.usual) : null,
  );
}

export function startBadge(state, info) {
  return h(
    "span",
    { class: "state", "data-state": state, title: startText(info) },
    info.elapsed == null ? "Starting" : `Starting ${clock(info.elapsed)}`,
  );
}
