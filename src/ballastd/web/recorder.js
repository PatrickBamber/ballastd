import { capitalize, duration, h, patch, svg } from "./dom.js";
import {
  KINDS,
  LEVELS,
  amount,
  byRss,
  counted,
  percent,
  size,
  sizeAvailable,
} from "./live.js";

const LIMIT = 600;
const NONE = "\u2014";
const RUNS_SHOWN = 6;
const EVENTS_SHOWN = 30;
const SAMPLE_ROWS = 60;
const GAP_FACTOR = 4;
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const STEPS = [
  1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 172800,
  604800,
];
const FOUND_IN_SAMPLES = /^(pressure|compressor|swapfiles|disk|run)\./;

export const END_WORDS = {
  clean: "Clean end",
  computer: "Computer restarted",
  daemon: "Daemon restarted",
  running: "Running",
  unknown: "End not known",
};
const UNCLEAN = {
  computer: "No clean end was recorded. The computer restarted later.",
  daemon: "No clean end was recorded. The daemon started again later. The computer kept running.",
};
const TONES = { critical: "Critical", warning: "Warning", good: "Good", info: "Note" };
export const FILTERS = [
  ["all", "All"],
  ["alarms", "Alarms"],
  ["decisions", "Decisions"],
];

const LANES = [
  {
    name: "available",
    title: "Available memory",
    field: "memory_available_bytes",
    total: "memory_total_bytes",
    format: sizeAvailable,
    height: 64,
    core: true,
  },
  {
    name: "compressor",
    title: "Compressor segments",
    field: "compressor_percent",
    top: 100,
    format: percent,
    height: 52,
    core: true,
  },
  { name: "psi", title: "Memory stalls (PSI some)", field: "psi_some_avg10", format: percent, height: 44 },
  {
    name: "commit",
    title: "Commit room left",
    field: "commit_available_bytes",
    total: "commit_limit_bytes",
    format: sizeAvailable,
    height: 44,
  },
  {
    name: "swapfiles",
    title: "Swap files",
    field: "swapfiles",
    format: counted,
    height: 36,
    steps: true,
    core: true,
  },
  {
    name: "swap",
    title: "Swap used",
    field: "swap_used_bytes",
    total: "swap_total_bytes",
    format: size,
    height: 44,
    unless: "swapfiles",
  },
  {
    name: "disk",
    title: "Free disk",
    field: "disk_free_bytes",
    total: "disk_total_bytes",
    format: sizeAvailable,
    height: 44,
    core: true,
  },
];

const two = (value) => String(value).padStart(2, "0");

export function clock(at, now, seconds = true) {
  const date = new Date(at * 1000);
  const time = `${two(date.getHours())}:${two(date.getMinutes())}${seconds ? `:${two(date.getSeconds())}` : ""}`;
  const today = new Date(now * 1000).toDateString() === date.toDateString();
  return today ? time : `${date.getDate()} ${MONTHS[date.getMonth()]} ${time}`;
}

export function limitFor(distances) {
  if (!distances.length) return Infinity;
  const sorted = [...distances].sort((a, b) => a - b);
  return GAP_FACTOR * sorted[Math.floor((sorted.length - 1) / 2)];
}

export function unbroken(points) {
  const limit = limitFor(points.slice(1).map((point, index) => point.at - points[index].at));
  const runs = [];
  for (const point of points) {
    const run = runs.at(-1);
    if (run && point.at - run.at(-1).at <= limit) run.push(point);
    else runs.push([point]);
  }
  return runs;
}

export const pointsOf = (samples, field) =>
  samples.filter((sample) => sample[field] != null).map((sample) => ({ at: sample.at, value: sample[field] }));

export function phases(samples) {
  const found = [];
  for (const run of unbroken(pointsOf(samples, "pressure"))) {
    run.forEach(({ at, value }, index) => {
      if (value === "normal") return;
      const to = run[index + 1]?.at ?? at;
      const last = found.at(-1);
      if (last && last.level === value && last.to === at) last.to = to;
      else found.push({ level: value, from: at, to });
    });
  }
  return found;
}

export function lanesOf(samples) {
  const lanes = [];
  const absent = [];
  for (const lane of LANES) {
    if (lane.unless && lanes.some(({ name }) => name === lane.unless)) continue;
    const points = pointsOf(samples, lane.field);
    if (!points.length) {
      if (lane.core) absent.push(lane.title);
      continue;
    }
    const totals = lane.total ? pointsOf(samples, lane.total).map(({ value }) => value) : [];
    const top = Math.max(lane.top ?? 0, ...totals, ...points.map(({ value }) => value));
    lanes.push({ ...lane, points, top: top > 0 ? top : 1 });
  }
  return { lanes, absent };
}

export const filtered = (events, filter) =>
  events.filter((event) =>
    filter === "alarms"
      ? event.tone === "critical" || event.tone === "warning"
      : filter === "decisions"
        ? !FOUND_IN_SAMPLES.test(event.code)
        : true,
  );

export function figureText(name, value) {
  const label = capitalize(
    name
      .replace(/(^|_)(bytes_per_s|bytes|percent|s|avg10)$/, "")
      .replaceAll("_", " ")
      .trim(),
  );
  const said = name.endsWith("bytes_per_s")
    ? `${amount(value)} each second`
    : name.endsWith("bytes")
      ? amount(value)
      : name.endsWith("percent") || name.endsWith("avg10")
        ? percent(value)
        : name.endsWith("_s")
          ? duration(value)
          : counted(value);
  return `${label || (name.endsWith("bytes") ? "Size" : "Value")}: ${said}`;
}

const lastAtOrBefore = (rows, at) => rows.findLast((row) => row.at <= at) ?? null;

export const momentsOf = (answer) =>
  [...new Set([...answer.samples, ...answer.events].map(({ at }) => at))].sort((a, b) => a - b);

export function nearest(moments, at) {
  let low = 0;
  let high = moments.length - 1;
  while (low < high) {
    const middle = (low + high) >> 1;
    if (moments[middle] < at) low = middle + 1;
    else high = middle;
  }
  return low > 0 && at - moments[low - 1] <= moments[low] - at ? low - 1 : low;
}

export const thinned = (rows, most) =>
  rows.length <= most
    ? rows
    : Array.from({ length: most }, (_, index) => rows[Math.round((index * (rows.length - 1)) / (most - 1))]);

const runOf = (answer) => answer.runs.find(({ id }) => id === answer.run) ?? null;

export function recorderState() {
  let token = 0;
  const state = { answer: null, chosen: null, filter: "all", cursor: null, more: false, events: false };
  return {
    state,
    ask() {
      token += 1;
      return { token, query: state.chosen == null ? { limit: LIMIT } : { limit: LIMIT, run: state.chosen } };
    },
    take(mine, answer) {
      if (mine !== token || !answer) return false;
      if (answer.state === "ok") {
        if (state.chosen != null && answer.run !== state.chosen) {
          if (answer.runs.some(({ id }) => id === state.chosen)) return false;
          state.chosen = null;
          state.cursor = null;
        }
        if (state.answer && state.answer.run !== answer.run) state.cursor = null;
      }
      state.answer = answer;
      return true;
    },
    lost(mine, code) {
      if (mine !== token || state.chosen == null || code !== "unknown_run") return false;
      this.choose(null);
      return true;
    },
    choose(id) {
      state.chosen = id;
      state.cursor = null;
      state.events = false;
    },
    forget() {
      token += 1;
      Object.assign(state, {
        answer: null,
        chosen: null,
        filter: "all",
        cursor: null,
        more: false,
        events: false,
      });
    },
  };
}

function runsView(answer, { chosen, more }) {
  const picked = chosen ?? answer.run;
  const shown = more ? answer.runs : answer.runs.filter((run, index) => index < RUNS_SHOWN || run.id === picked);
  const hidden = answer.runs.length - shown.length;
  return h(
    "div",
    { class: "rec-runs", "data-key": "runs", role: "group", "aria-label": "Runs of the daemon, newest first" },
    shown.map((run) =>
      h(
        "button",
        {
          type: "button",
          class: "rec-run",
          "data-key": `run:${run.id}`,
          "data-run": run.id,
          "data-end": run.end,
          "aria-pressed": String(run.id === picked),
        },
        h("strong", null, clock(run.started_at, answer.now, false)),
        h("span", { class: "rec-length" }, `${duration(run.last_at - run.started_at)} long`),
        h("span", { class: "rec-end" }, END_WORDS[run.end] ?? END_WORDS.unknown),
        h("span", { class: "rec-alarms" }, run.alarms === 1 ? "1 alarm" : `${counted(run.alarms)} alarms`),
      ),
    ),
    hidden || more
      ? h(
          "button",
          { type: "button", class: "rec-more", "data-key": "more", "data-more": "" },
          more ? "Show fewer runs" : `Show ${hidden} older`,
        )
      : null,
  );
}

const fact = (label, value) =>
  value == null ? null : h("div", { "data-key": label }, h("dt", null, label), h("dd", null, value));

const programList = (programs) =>
  byRss(programs)
    .slice(0, 5)
    .map((program) =>
      h(
        "li",
        null,
        h("span", { class: "rec-program" }, program.name),
        h("span", { class: "soft" }, ` ${KINDS[program.kind] ?? KINDS.other} · ${amount(program.rss_bytes)}`),
      ),
    );

function banner(answer) {
  const run = runOf(answer);
  if (!run || !UNCLEAN[run.end]) return null;
  const all = (field) => pointsOf(answer.samples, field).map(({ value }) => value);
  const available = all("memory_available_bytes");
  const compressor = all("compressor_percent");
  const files = all("swapfiles");
  const programs = answer.programs.at(-1);
  return h(
    "section",
    { class: "rec-banner", "data-key": "banner", "data-end": run.end },
    h("h3", { "data-key": "title" }, UNCLEAN[run.end]),
    h(
      "dl",
      { class: "rec-facts", "data-key": "facts" },
      [
        fact("Last record", clock(run.last_at, answer.now)),
        fact("Worst pressure", run.worst ? LEVELS[run.worst].word : null),
        fact("Lowest available memory", available.length ? sizeAvailable(Math.min(...available)) : null),
        fact("Compressor segments, peak", compressor.length ? percent(Math.max(...compressor)) : null),
        fact("Swap files, most", files.length ? counted(Math.max(...files)) : null),
        fact(
          "Nothing recorded after it for",
          answer.before_s == null ? null : duration(answer.before_s),
        ),
      ].filter(Boolean),
    ),
    programs?.programs.length
      ? h(
          "div",
          { "data-key": "programs" },
          h("h4", null, `Biggest programs at ${clock(programs.at, answer.now)}`),
          h("ul", { class: "rec-programs" }, programList(programs.programs)),
        )
      : null,
  );
}

function mark(tone, x, y) {
  const shapes = {
    critical: `M ${x} ${y - 7} l 7 7 -7 7 -7 -7 z`,
    warning: `M ${x} ${y - 6} l 7 12 h -14 z`,
    good: `M ${x - 4} ${y} a 4 4 0 1 0 8 0 a 4 4 0 1 0 -8 0 z`,
    info: `M ${x - 3} ${y} a 3 3 0 1 0 6 0 a 3 3 0 1 0 -6 0 z`,
  };
  return shapes[tone] ?? shapes.info;
}

const domainOf = (answer) => {
  const moments = momentsOf(answer);
  const run = runOf(answer);
  const from = moments[0] ?? run?.started_at ?? 0;
  const to = Math.max(moments.at(-1) ?? from, run?.last_at ?? from);
  return { from, to: to > from ? to : from + 1 };
};

const round = (value) => Math.round(value * 10) / 10;

export function geometry(answer, width) {
  const { from, to } = domainOf(answer);
  const left = 2;
  const right = Math.max(left + 1, width - 8);
  const x = (at) => round(left + ((right - left) * (at - from)) / (to - from));
  const at = (position) => from + ((position - left) / (right - left)) * (to - from);
  return { from, to, left, right, x, at };
}

function ticks({ from, to, x }, width, now) {
  const most = Math.max(2, Math.floor(width / 90));
  const step = STEPS.find((each) => (to - from) / each <= most) ?? STEPS.at(-1);
  const shift = new Date(from * 1000).getTimezoneOffset() * 60;
  const found = [];
  for (let tick = Math.ceil((from - shift) / step) * step + shift; tick <= to; tick += step) {
    const place = x(tick);
    if (place < 26 || place > width - 26) continue;
    const text = step >= 86400 ? clock(tick, now, false).slice(0, -6) : clock(tick, tick, step < 60);
    found.push({ x: place, text });
  }
  return found;
}

export function chartView(answer, width) {
  const scale = geometry(answer, width);
  const { x, left, right } = scale;
  const { lanes } = lanesOf(answer.samples);
  const run = runOf(answer);
  const unclean = run && UNCLEAN[run.end];
  const shapes = [];
  let y = 0;
  const title = (name, text, top) => {
    shapes.push(
      svg("text", { class: "rec-lane-title", "data-key": `title:${name}`, x: left, y: top + 12 }, text),
    );
  };
  if (unclean) y += 16;
  const bandsTop = y;
  title("pressure", "Pressure", y);
  y += 16;
  const strip = y;
  y += 14;
  const laid = lanes.map((lane) => {
    y += 8;
    title(lane.name, lane.title, y);
    const top = y + 18;
    y = top + lane.height;
    return { ...lane, top_y: top, bottom: y };
  });
  y += 8;
  title("events", "Events", y);
  const events = y + 27;
  y += 36;
  const axis = y;
  const height = y + 18;

  const bands = phases(answer.samples).map(({ level, from, to }, index) => {
    const start = x(from);
    const wide = Math.max(2, round(x(to) - start));
    return svg(
      "g",
      { class: "rec-phase", "data-key": `phase:${index}`, "data-level": level },
      svg("rect", { class: "rec-band", x: start, y: strip, width: wide, height: axis - strip }),
      svg("rect", {
        class: "rec-strip",
        x: start,
        y: level === "critical" ? strip : strip + 5,
        width: wide,
        height: level === "critical" ? 10 : 5,
      }),
    );
  });

  for (const lane of laid) {
    const value = (amountOf) => round(lane.bottom - ((lane.bottom - lane.top_y - 2) * amountOf) / lane.top);
    const traces = unbroken(lane.points).map((points) => {
      let d = "";
      points.forEach((point, index) => {
        const place = `${x(point.at)} ${value(point.value)}`;
        if (!index) d = `M ${place}`;
        else d += lane.steps ? ` H ${x(point.at)} V ${value(point.value)}` : ` L ${place}`;
      });
      return { d, points };
    });
    shapes.push(
      svg("path", { class: "rec-base", "data-key": `base:${lane.name}`, d: `M ${left} ${lane.bottom} H ${right}` }),
      svg("text", {
        class: "rec-value",
        "data-key": `value:${lane.name}`,
        "data-value": lane.name,
        x: right - 6,
        y: lane.top_y - 6,
        "text-anchor": "end",
      }),
      svg(
        "g",
        { class: "rec-lane", "data-key": `lane:${lane.name}`, "data-lane": lane.name },
        svg("path", {
          class: "rec-area",
          d: traces
            .filter(({ points }) => points.length > 1)
            .map(
              ({ d, points }) =>
                `${d} V ${lane.bottom} H ${x(points[0].at)} Z`,
            )
            .join(" "),
        }),
        svg("path", {
          class: "rec-line",
          d: traces
            .filter(({ points }) => points.length > 1)
            .map(({ d }) => d)
            .join(" "),
        }),
        svg("path", {
          class: "rec-dot",
          d: traces
            .filter(({ points }) => points.length === 1)
            .map(({ points: [point] }) => `M ${x(point.at)} ${value(point.value)} h 0`)
            .join(" "),
        }),
      ),
    );
  }

  return svg(
    "svg",
    {
      class: "rec-svg",
      "data-key": "svg",
      viewBox: `0 0 ${width} ${height}`,
      width,
      height,
      "aria-hidden": "true",
    },
    svg("g", { "data-key": "bands" }, bands),
    ...shapes,
    svg("path", { class: "rec-base", "data-key": "base:events", d: `M ${left} ${events} H ${right}` }),
    svg(
      "g",
      { "data-key": "marks" },
      answer.events.map((event, index) =>
        svg("path", {
          class: "rec-mark",
          "data-key": `mark:${index}`,
          "data-tone": event.tone,
          d: mark(event.tone, x(event.at), events),
        }),
      ),
    ),
    svg(
      "g",
      { "data-key": "axis" },
      ticks(scale, width, answer.now).map((tick, index) =>
        svg(
          "text",
          { class: "rec-tick", "data-key": `tick:${index}`, x: tick.x, y: axis + 14, "text-anchor": "middle" },
          tick.text,
        ),
      ),
    ),
    unclean
      ? svg(
          "g",
          { class: "rec-stopped", "data-key": "stopped" },
          svg("path", { d: `M ${x(run.last_at)} ${bandsTop - 4} V ${axis}` }),
          svg(
            "text",
            { x: Math.min(width - 2, x(run.last_at) + 4), y: 11, "text-anchor": "end" },
            `${END_WORDS[run.end]} \u25BC`,
          ),
        )
      : null,
    svg("path", { class: "rec-cursor", "data-key": "cursor", "data-cursor": "" }),
  );
}

export function momentOf(answer, at) {
  const run = runOf(answer);
  const sample = lastAtOrBefore(answer.samples, at);
  const programs = lastAtOrBefore(answer.programs, at);
  const end = run?.last_at ?? at;
  const before = duration(end - at);
  const ending = run?.end === "running" ? "the last record" : "the end";
  return {
    sample,
    programs,
    events: answer.events.filter((event) => event.at === at),
    time: clock(at, answer.now),
    when: at >= end ? `At ${ending}` : `${before} before ${ending}`,
  };
}

const READINGS = [
  ["memory_available_bytes", "Available memory", sizeAvailable],
  ["compressor_percent", "Compressor segments", percent],
  ["compressor_bytes", "Compressor memory", amount],
  ["psi_some_avg10", "PSI some", percent],
  ["psi_full_avg10", "PSI full", percent],
  ["commit_available_bytes", "Commit room left", sizeAvailable],
  ["swapfiles", "Swap files", counted],
  ["swap_used_bytes", "Swap used", size],
  ["swapout_bytes_per_s", "Swap writing each second", amount],
  ["disk_free_bytes", "Free disk", sizeAvailable],
];

export function readoutView(answer, at) {
  const { sample, programs, events, time, when } = momentOf(answer, at);
  const level = sample?.pressure;
  return [
    h(
      "p",
      { class: "rec-moment", "data-key": "time" },
      h("strong", null, time),
      h("span", { class: "soft" }, ` ${when}`),
    ),
    h(
      "dl",
      { class: "rec-facts", "data-key": "values" },
      [
        fact("Pressure", level ? LEVELS[level].word : null),
        ...READINGS.map(([field, label, format]) =>
          fact(label, sample?.[field] == null ? null : format(sample[field])),
        ),
        fact("Guard", sample?.refusing ? "Refusing new work" : null),
      ].filter(Boolean),
    ),
    events.length
      ? h(
          "ul",
          { class: "rec-here", "data-key": "events" },
          events.map((event) =>
            h("li", { "data-tone": event.tone }, `${TONES[event.tone] ?? TONES.info}: ${event.title}`),
          ),
        )
      : null,
    programs?.programs.length
      ? h(
          "div",
          { "data-key": "programs" },
          h("h4", null, `Programs, read at ${clock(programs.at, answer.now)}`),
          h("ul", { class: "rec-programs" }, programList(programs.programs)),
        )
      : null,
  ].filter(Boolean);
}

function table(caption, columns, rows, kind = null) {
  return h(
    "table",
    { class: kind ? `rec-stack ${kind}` : "rec-stack", role: "table" },
    h("caption", { class: "live-hide" }, caption),
    h(
      "thead",
      { role: "rowgroup" },
      h("tr", { role: "row" }, columns.map((name) => h("th", { role: "columnheader", scope: "col" }, name))),
    ),
    h(
      "tbody",
      { role: "rowgroup" },
      rows.map(({ key, tone, cells }) =>
        h(
          "tr",
          { role: "row", "data-key": key, "data-tone": tone },
          cells.map((cell, index) =>
            h(
              "td",
              { role: "cell", "data-label": columns[index], "data-empty": cell === NONE },
              h("div", null, cell),
            ),
          ),
        ),
      ),
    ),
  );
}

function eventsView(answer, { filter, events: all }) {
  const found = filtered(answer.events, filter);
  const shown = all ? found : found.slice(-EVENTS_SHOWN);
  const seen = new Map();
  const rows = shown.map((event) => {
    const base = `${event.at}:${event.code}`;
    const nth = (seen.get(base) ?? 0) + 1;
    seen.set(base, nth);
    const figures = Object.entries(event.figures ?? {});
    return {
      key: `${base}:${nth}`,
      tone: event.tone,
      cells: [
        h(
          "button",
          { type: "button", class: "rec-jump", "data-at": event.at, "aria-label": `Show ${clock(event.at, answer.now)} in the chart` },
          clock(event.at, answer.now),
        ),
        [
          h("span", { class: "rec-tone", "data-tone": event.tone }, TONES[event.tone] ?? TONES.info),
          ` ${event.title}`,
        ],
        figures.length ? figures.map(([name, value]) => h("div", null, figureText(name, value))) : NONE,
        event.decision ?? NONE,
        event.reasons?.length ? event.reasons.join(", ").replaceAll("_", " ") : NONE,
      ],
    };
  });
  return h(
    "section",
    { class: "panel rec-block", "data-key": "events" },
    h(
      "div",
      { class: "rec-head", "data-key": "head" },
      h("h3", null, "Events"),
      h(
        "div",
        { class: "chips", role: "group", "aria-label": "Which events" },
        FILTERS.map(([name, label]) =>
          h(
            "button",
            { type: "button", class: "chip", "data-filter": name, "aria-pressed": String(filter === name) },
            label,
          ),
        ),
      ),
    ),
    found.length > shown.length
      ? h(
          "button",
          { type: "button", class: "rec-more", "data-key": "older", "data-older": "" },
          `Show ${found.length - shown.length} earlier events`,
        )
      : null,
    rows.length
      ? h(
          "div",
          { "data-key": "rows" },
          table("Events", ["Time", "Event", "Values", "Decision", "Reason"], rows, "rec-events"),
        )
      : h("p", { class: "soft", "data-key": "none" }, "No events of this kind."),
    answer.events_dropped
      ? h("p", { class: "soft", "data-key": "dropped" }, `${counted(answer.events_dropped)} events are not shown.`)
      : null,
  );
}

function samplesView(answer) {
  if (!answer.samples.length) return null;
  const columns = [
    ...READINGS.filter(([field]) => answer.samples.some((sample) => sample[field] != null)),
    ["pressure", "Pressure", (level) => LEVELS[level].word],
  ];
  const rows = thinned(answer.samples, SAMPLE_ROWS).map((sample) => ({
    key: String(sample.at),
    cells: [
      clock(sample.at, answer.now),
      ...columns.map(([field, , format]) => (sample[field] == null ? NONE : format(sample[field]))),
    ],
  }));
  return h(
    "details",
    { class: "panel rec-block rec-samples", "data-key": "samples" },
    h("summary", null, "Samples"),
    h(
      "div",
      { class: "rec-scroll", role: "region", "aria-label": "Table of samples", tabindex: 0 },
      table("Samples", ["Time", ...columns.map(([, label]) => label)], rows),
    ),
  );
}

const emptyView = (title, text) =>
  h(
    "div",
    { class: "panel rec-empty", "data-key": "empty" },
    h("h3", null, title),
    h("p", { class: "soft" }, text),
  );

const damaged = (count) =>
  count
    ? h(
        "p",
        { class: "rec-quiet", "data-key": "damaged" },
        count === 1
          ? "1 damaged line was left out, which is normal after a sudden stop."
          : `${counted(count)} damaged lines were left out, which is normal after a sudden stop.`,
      )
    : null;

export const chosenIndex = (moments, cursor) =>
  cursor == null ? moments.length - 1 : nearest(moments, cursor);

export function recorderView(state, width = 0) {
  const { answer, chosen } = state;
  if (!answer) return [h("p", { class: "soft", "data-key": "loading" }, "Loading\u2026")];
  if (answer.state === "failed") return [emptyView("The recorder log could not be read.", "ballastd tries again.")];
  if (answer.state === "empty") {
    return [
      emptyView(
        "No flight-recorder data yet",
        "ballastd records memory, pressure and decisions here once a daemon with the recorder runs.",
      ),
      damaged(answer.unreadable_lines),
    ].filter(Boolean);
  }
  const { lanes, absent } = lanesOf(answer.samples);
  const moments = momentsOf(answer);
  const waiting = chosen != null && chosen !== answer.run;
  return [
    runsView(answer, state),
    waiting ? h("p", { class: "soft", "data-key": "waiting", role: "status" }, "Loading that run\u2026") : null,
    banner(answer),
    h(
      "section",
      { class: "panel rec-block", "data-key": "chart", "aria-busy": String(waiting) },
      h(
        "div",
        { class: "rec-head", "data-key": "head" },
        h("h3", null, "Timeline"),
        h(
          "ul",
          { class: "rec-legend" },
          h("li", { "data-level": "warning" }, "Low block: Warning"),
          h("li", { "data-level": "critical" }, "Tall block: Critical"),
          h("li", { "data-tone": "critical" }, "Diamond: critical"),
          h("li", { "data-tone": "warning" }, "Triangle: warning"),
          h("li", { "data-tone": "info" }, "Dot: note"),
        ),
      ),
      moments.length
        ? h("div", { class: "rec-plot", "data-key": "plot" }, width > 0 ? chartView(answer, width) : null)
        : h("p", { class: "soft", "data-key": "none" }, "This run has no sample yet."),
      moments.length
        ? h("input", {
            type: "range",
            class: "rec-slider",
            "data-key": "slider",
            min: 0,
            max: moments.length - 1,
            step: 1,
            "aria-label": "Moment in the timeline",
          })
        : null,
      h(
        "div",
        { class: "rec-readout", "data-key": "readout" },
        moments.length ? readoutView(answer, moments[chosenIndex(moments, state.cursor)]) : null,
      ),
      lanes.length && absent.length
        ? h("p", { class: "rec-quiet", "data-key": "absent" }, `Not recorded in this run: ${absent.join(", ")}.`)
        : null,
      answer.thinned
        ? h("p", { class: "rec-quiet", "data-key": "thinned" }, "Samples are thinned out. Every peak stays.")
        : null,
    ),
    eventsView(answer, state),
    samplesView(answer),
    damaged(answer.unreadable_lines),
  ].filter(Boolean);
}

export function recorderPanel({ body, load }) {
  const kept = recorderState();
  const { state } = kept;
  let shown = false;
  let asked = false;
  let pending = null;
  let width = 0;

  const usable = () => state.answer?.state === "ok";

  const point = () => {
    const slider = body.querySelector(".rec-slider");
    if (!usable() || !slider) return;
    const answer = state.answer;
    const moments = momentsOf(answer);
    const index = chosenIndex(moments, state.cursor);
    const at = moments[index];
    const { time, when } = momentOf(answer, at);
    slider.value = String(index);
    slider.setAttribute("aria-valuetext", `${time}, ${when}`);
    patch(body.querySelector(".rec-readout"), readoutView(answer, at));
    const cursor = body.querySelector("[data-cursor]");
    if (!cursor) return;
    const scale = geometry(answer, width);
    cursor.setAttribute("d", `M ${scale.x(at)} 14 V ${Number(cursor.ownerSVGElement.getAttribute("height")) - 18}`);
    const sample = lastAtOrBefore(answer.samples, at);
    for (const lane of lanesOf(answer.samples).lanes) {
      const text = body.querySelector(`[data-value="${lane.name}"]`);
      if (text) text.textContent = sample?.[lane.field] == null ? "" : lane.format(sample[lane.field]);
    }
  };

  const measured = () => {
    const area = body.querySelector(".rec-plot");
    return area ? Math.floor(area.clientWidth) : 0;
  };

  const draw = () => {
    if (!shown) return;
    patch(body, recorderView(state, width));
    const found = measured();
    if (found > 0 && found !== width) {
      width = found;
      patch(body, recorderView(state, width));
    }
    point();
  };

  const fetchNow = () => {
    const { token, query } = kept.ask();
    asked = true;
    const run = (async () => {
      let code = null;
      const answer = await load(query).catch((error) => {
        code = error?.code;
        return null;
      });
      if (pending !== run) return;
      pending = null;
      if (kept.lost(token, code)) {
        await fetchNow();
        return;
      }
      if (kept.take(token, answer)) draw();
      else if (!state.answer) asked = false;
    })();
    pending = run;
    return run;
  };

  const select = (at) => {
    state.cursor = at;
    point();
  };

  const pointed = (event) => {
    const area = event.target.closest(".rec-plot");
    if (!area || !usable() || !width) return;
    const moments = momentsOf(state.answer);
    const { left } = area.getBoundingClientRect();
    select(moments[nearest(moments, geometry(state.answer, width).at(event.clientX - left))]);
  };

  body.addEventListener("pointermove", pointed);
  body.addEventListener("pointerdown", pointed);
  body.addEventListener("input", ({ target }) => {
    if (!target.classList.contains("rec-slider") || !usable()) return;
    const moments = momentsOf(state.answer);
    const index = Number(target.value);
    select(index === moments.length - 1 ? null : moments[index]);
  });
  body.addEventListener("click", ({ target }) => {
    const button = target.closest("button");
    if (!button || !body.contains(button)) return;
    const { run, more, older, filter, at } = button.dataset;
    if (run != null) {
      kept.choose(Number(run));
      draw();
      fetchNow();
    } else if (more != null) {
      state.more = !state.more;
      draw();
    } else if (older != null) {
      state.events = true;
      draw();
    } else if (filter != null) {
      state.filter = filter;
      draw();
    } else if (at != null) {
      select(Number(at));
      body.querySelector(".rec-slider")?.focus({ preventScroll: true });
      body.querySelector(".rec-plot")?.scrollIntoView({ block: "nearest" });
    }
  });

  if (typeof ResizeObserver === "function") {
    new ResizeObserver(() => {
      const found = measured();
      if (found > 0 && found !== width) draw();
    }).observe(body);
  }

  return {
    render(offered) {
      const appears = offered && !shown;
      shown = offered;
      body.hidden = !offered;
      if (!offered) return;
      if (!asked) fetchNow();
      if (appears) draw();
    },
    refresh() {
      if (!shown) return Promise.resolve();
      return pending ?? fetchNow();
    },
    forget() {
      kept.forget();
      asked = false;
      shown = false;
      pending = null;
      width = 0;
      patch(body, []);
    },
  };
}
