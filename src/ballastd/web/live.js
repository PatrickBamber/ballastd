import { sparkline } from "./charts.js";
import { capitalize, duration, gib, h, svg } from "./dom.js";

const KIB = 1024;
const STALE_S = 20;

const FIGURES = {
  pressure: "pressure state",
  memory: "memory",
  compressor: "memory compressor",
  psi: "memory stalls (PSI)",
  commit: "commit charge",
  swap: "swap",
  swapfiles: "swap files",
  disk: "disk room for swap",
  programs: "heavy programs",
};
const UNSAID = { not_measured: "Not measured yet", failed: "Could not be read" };
const MADE_UP = "This daemon runs with made-up memory, so there is nothing real to show.";

export const LEVELS = {
  normal: { word: "Normal", shape: "M4.500 12.500 10 18l9.500-11" },
  warning: { word: "Warning", shape: "M12 3 2 21h20zM12 9.500v5M12 17.500v.200" },
  critical: { word: "Critical", shape: "M12 2 22 12 12 22 2 12zM12 7v6M12 16.500v.200" },
};
const BASES = {
  system: "The system says so",
  stall: "From memory stalls (PSI)",
  room: "From the room that is left",
};
export const KINDS = {
  test_runner: "Tests",
  model_server: "Model server",
  vm: "VM",
  node: "Node",
  compiler: "Compiler",
  other: "Other",
};

export function size(bytes, round = Math.round) {
  if (bytes == null || bytes < 1000 * KIB ** 3) return gib(bytes, round);
  return `${(round((bytes * 100) / KIB ** 4) / 100).toFixed(2)} TiB`;
}

export const sizeAvailable = (bytes) => size(bytes, Math.floor);

export function amount(bytes) {
  if (bytes == null) return "unknown";
  if (bytes === 0) return "0 B";
  if (bytes >= KIB ** 3) return size(bytes);
  if (bytes >= KIB ** 2) return `${(bytes / KIB ** 2).toFixed(1)} MiB`;
  if (bytes >= KIB) return `${(bytes / KIB).toFixed(0)} KiB`;
  return `${Math.round(bytes)} B`;
}

export const percent = (value) =>
  value > 0 && value < 1 ? "under 1%" : `${Math.round(value * 10) / 10}%`;

export const counted = (value) => String(value).replace(/\B(?=(\d{3})+(?!\d))/g, ",");

const plural = (count, one, many = `${one}s`) => `${counted(count)} ${count === 1 ? one : many}`;

const shareOf = (part, whole) => (whole > 0 ? Math.min(100, (100 * part) / whole) : null);

const SERIES = [
  ["ram", (live) => live.memory?.used_bytes, size],
  ["compressor", (live) => live.compressor?.percent, percent],
  ["psi", (live) => live.psi?.some_avg10, percent],
  ["commit", (live) => live.commit?.used_bytes, size],
  ["swap", (live) => live.swap?.used_bytes, size],
  ["disk", (live) => live.disk?.free_bytes, size],
];

export function recordLive(live, record) {
  for (const [name, read, format] of SERIES) record(`live:${name}`, read(live), format);
}

export function fullness(share) {
  if (share >= 95) return { tone: "critical", word: "Almost full" };
  return share >= 85 ? { tone: "warning", word: "Filling up" } : null;
}

function capacity(share, marks) {
  const full = fullness(share);
  return [
    bar(share, { marks, tone: full?.tone }),
    full
      ? h("p", { class: "live-line", "data-key": "full" }, h("strong", null, `${full.word}.`))
      : null,
  ];
}

function bar(value, { marks = [], tone = null } = {}) {
  if (value == null) return null;
  return h(
    "div",
    { class: "live-bar", "data-key": "bar", "data-tone": tone, "aria-hidden": "true" },
    svg(
      "svg",
      { viewBox: "0 0 100 10", preserveAspectRatio: "none" },
      svg("rect", {
        class: "live-bar-fill",
        x: 0,
        y: 0,
        width: Math.max(0, Math.min(100, value)).toFixed(2),
        height: 10,
      }),
      marks.map((mark) =>
        svg("path", { class: "live-bar-mark", "data-key": `mark:${mark}`, d: `M ${mark} 0 V 10` }),
      ),
    ),
  );
}

const line = (key, ...parts) => h("p", { class: "live-line", "data-key": key }, ...parts);

function card(name, title, hero, unit, ...rest) {
  return h(
    "article",
    { class: "panel live-card", "data-key": name },
    h("h3", { "data-key": "title" }, title),
    h(
      "p",
      { class: "live-value", "data-key": "value" },
      hero,
      unit ? h("small", null, ` ${unit}`) : null,
    ),
    ...rest,
  );
}

const unsaid = (name, title, reason) =>
  h(
    "article",
    { class: "panel live-card live-unsaid", "data-key": name },
    h("h3", { "data-key": "title" }, title),
    h("p", { class: "live-line", "data-key": "why" }, UNSAID[reason] ?? UNSAID.not_measured),
  );

const history = (name, label, limit = null) => sparkline(`live:${name}`, { label, limit });

function memoryCard({ total_bytes, available_bytes, used_bytes }) {
  const share = shareOf(used_bytes, total_bytes);
  return card(
    "memory",
    "Memory (RAM)",
    size(used_bytes),
    `used of ${size(total_bytes)}`,
    capacity(share),
    line("facts", `Available: ${sizeAvailable(available_bytes)}`),
    history("ram", "Used memory", total_bytes),
  );
}

function compressorCard({ segments_used, segments_limit, percent: full, bytes }) {
  const known = segments_used != null && segments_limit != null;
  return card(
    "compressor",
    "Compressor segments",
    full == null ? "Not measured yet" : percent(full),
    full == null ? null : "of the limit",
    capacity(full ?? null, [80, 95]),
    full == null ? null : line("marks", "Marks at 80% and 95%."),
    known ? line("used", `${counted(segments_used)} of ${counted(segments_limit)} segments`) : null,
    bytes == null ? null : line("bytes", `The compressor itself uses ${amount(bytes)}`),
    full == null ? null : history("compressor", "Compressor segments", 100),
  );
}

const psiCard = ({ some_avg10, full_avg10 }) =>
  card(
    "psi",
    "Memory stalls (PSI)",
    percent(some_avg10),
    "of the time, some work waited",
    line("full", `All work waited: ${percent(full_avg10)}. Average of 10 s.`),
    history("psi", "Some work waited for memory", 10),
  );

const commitCard = ({ limit_bytes, available_bytes, used_bytes }) =>
  card(
    "commit",
    "Commit charge",
    size(used_bytes),
    `used of ${size(limit_bytes)}`,
    capacity(shareOf(used_bytes, limit_bytes)),
    line("facts", `Left: ${sizeAvailable(available_bytes)}`),
    history("commit", "Commit charge", limit_bytes),
  );

function swapCard(swap, files, missing) {
  const count =
    files != null
      ? line("files", plural(files, "swap file"))
      : missing.swapfiles && missing.swapfiles !== "platform"
        ? line("files", `Swap files: ${UNSAID[missing.swapfiles]?.toLowerCase()}`)
        : null;
  if (!swap) {
    return files == null
      ? unsaid("swap", "Swap", missing.swap)
      : card(
          "swap",
          "Swap",
          counted(files),
          files === 1 ? "swap file" : "swap files",
          line("why", `Swap use: ${UNSAID[missing.swap]?.toLowerCase() ?? "not on this system"}`),
        );
  }
  const { total_bytes, used_bytes, out_bytes_per_s } = swap;
  return card(
    "swap",
    "Swap",
    size(used_bytes),
    total_bytes > 0 ? `used of ${size(total_bytes)}` : "used",
    capacity(shareOf(used_bytes, total_bytes)),
    out_bytes_per_s == null ? null : line("rate", `Writing out: ${amount(out_bytes_per_s)} each second`),
    count,
    history("swap", "Used swap", total_bytes > 0 ? total_bytes : null),
  );
}

const diskCard = ({ total_bytes, free_bytes }) =>
  card(
    "disk",
    "Disk room for swap",
    size(free_bytes),
    `free of ${size(total_bytes)}`,
    capacity(shareOf(total_bytes - free_bytes, total_bytes)),
    line("facts", "The bar shows what is in use."),
    history("disk", "Free disk room", total_bytes),
  );

const sign = (level) =>
  svg(
    "svg",
    { class: "live-sign", viewBox: "0 0 24 24", "aria-hidden": "true", "data-key": "sign" },
    svg("path", { d: LEVELS[level]?.shape ?? "M5 12h14" }),
  );

function hero(pressure, reason) {
  const level = pressure?.level ?? "unknown";
  return h(
    "article",
    { class: "panel live-hero", "data-key": "pressure", "data-level": level, role: "status" },
    h("span", { class: "live-pulse", "data-key": "pulse" }, sign(level)),
    h(
      "div",
      { "data-key": "words" },
      h("h3", { "data-key": "title" }, "Memory pressure"),
      h(
        "p",
        { class: "live-level", "data-key": "level" },
        LEVELS[level]?.word ?? UNSAID[reason] ?? UNSAID.not_measured,
      ),
      pressure
        ? h("p", { class: "live-line", "data-key": "basis" }, BASES[pressure.basis] ?? "")
        : null,
    ),
  );
}

export const byRss = (programs) => [...programs].sort((a, b) => b.rss_bytes - a.rss_bytes);

export function programRows(programs, total) {
  const sorted = byRss(programs);
  const most = total ?? sorted[0]?.rss_bytes;
  const seen = new Map();
  return sorted.map((program) => {
    const base = `${program.kind}:${program.name}`;
    const nth = (seen.get(base) ?? 0) + 1;
    seen.set(base, nth);
    const share = total ? shareOf(program.rss_bytes, total) : null;
    return h(
      "li",
      { class: "live-program", "data-key": `${base}:${nth}`, "data-kind": program.kind },
      h("span", { class: "live-badge", "data-key": "kind" }, KINDS[program.kind] ?? KINDS.other),
      h("span", { class: "live-name", "data-key": "name" }, program.name),
      h("strong", { class: "live-rss", "data-key": "rss" }, amount(program.rss_bytes)),
      bar(shareOf(program.rss_bytes, most)),
      h(
        "span",
        { class: "live-line", "data-key": "facts" },
        plural(program.processes, "process", "processes"),
        share == null ? null : ` · ${percent(share)} of RAM`,
      ),
    );
  });
}

function programTable(programs, total) {
  const columns = ["Program", "Kind", "Processes", "Memory", ...(total ? ["Share of RAM"] : [])];
  return h(
    "details",
    { class: "live-details", "data-key": "table" },
    h("summary", null, "Show as a table"),
    h(
      "table",
      { class: "rec-stack", role: "table" },
      h("caption", { class: "live-hide" }, "Heavy programs, largest first"),
      h(
        "thead",
        { role: "rowgroup" },
        h(
          "tr",
          { role: "row" },
          columns.map((name) => h("th", { role: "columnheader", scope: "col" }, name)),
        ),
      ),
      h(
        "tbody",
        { role: "rowgroup" },
        byRss(programs).map((program) =>
          h(
            "tr",
            { role: "row" },
            [
              program.name,
              KINDS[program.kind] ?? KINDS.other,
              counted(program.processes),
              amount(program.rss_bytes),
              ...(total ? [percent(shareOf(program.rss_bytes, total))] : []),
            ].map((text, at) => h("td", { role: "cell", "data-label": columns[at] }, text)),
          ),
        ),
      ),
    ),
  );
}

function programsCard(live, reason) {
  const { programs, programs_at, at, memory } = live;
  const age = programs_at == null ? 0 : at - programs_at;
  let body;
  if (!programs) {
    body = [line("why", `The list of programs: ${(UNSAID[reason] ?? UNSAID.not_measured).toLowerCase()}.`)];
  } else if (!programs.length) {
    body = [line("none", "No heavy program is running.")];
  } else {
    const total = memory?.total_bytes ?? null;
    body = [
      h("ul", { class: "live-programs", "data-key": "list" }, programRows(programs, total)),
      programTable(programs, total),
    ];
  }
  return h(
    "article",
    { class: "panel live-wide", "data-key": "programs" },
    h("h3", { "data-key": "title" }, "Heavy programs"),
    programs && age > STALE_S ? line("age", `Read ${duration(age)} ago.`) : null,
    ...body,
  );
}

export function liveView(live) {
  const missing = live.missing ?? {};
  if (Object.values(missing).includes("made_up")) {
    return [h("p", { class: "panel live-note", "data-key": "made-up" }, MADE_UP)];
  }
  const absent = (name) => missing[name] === "platform" && live[name] == null;
  const cards = [
    ["memory", "Memory (RAM)", memoryCard],
    ["compressor", "Compressor segments", compressorCard],
    ["psi", "Memory stalls (PSI)", psiCard],
    ["commit", "Commit charge", commitCard],
    ["swap", "Swap", null],
    ["disk", "Disk room for swap", diskCard],
  ].map(([name, title, view]) => {
    if (name === "swap") {
      return absent("swap") && live.swapfiles == null
        ? null
        : swapCard(live.swap, live.swapfiles, missing);
    }
    if (absent(name)) return null;
    return live[name] ? view(live[name]) : unsaid(name, title, missing[name]);
  });
  const gone = Object.keys(FIGURES).filter(
    (name) => absent(name) && !(name === "swap" && live.swapfiles != null),
  );
  return [
    absent("pressure") ? null : hero(live.pressure, missing.pressure),
    ...cards,
    absent("programs") ? null : programsCard(live, missing.programs),
    gone.length
      ? h(
          "p",
          { class: "live-absent", "data-key": "absent" },
          `Not measured on this system: ${capitalize(gone.map((name) => FIGURES[name]).join(", "))}.`,
        )
      : null,
  ].filter(Boolean);
}
