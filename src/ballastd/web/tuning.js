import { h } from "./dom.js";

const UNITS = { percent: "%", seconds: "s", count: "" };
const STEPS = 200;

const GROUPS = [
  { key: "balanced", title: "Balanced", names: ["balanced_room_percent", "balanced_pressure_s"] },
  {
    key: "aggressive",
    title: "Aggressive",
    names: ["aggressive_room_percent", "aggressive_pressure_s"],
  },
  { key: "pace", title: "Pace", names: ["cooldown_s", "stops_per_pass", "protect_recent_s"] },
  { key: "checks", title: "Plans and checks", names: ["plan_lifetime_s", "answer_timeout_s"] },
  {
    key: "idle",
    title: "What counts as idle",
    names: ["idle_after_s", "recent_uses", "recent_within_s", "read_every_s"],
  },
  {
    key: "shadow",
    title: "Try without stopping",
    names: [
      "shadow",
      "shadow_room_percent",
      "shadow_pressure_s",
      "shadow_cooldown_s",
      "shadow_protect_recent_s",
    ],
  },
];

function grouped(settings) {
  const named = new Set(GROUPS.flatMap(({ names }) => names));
  const rest = settings.map(({ name }) => name).filter((name) => !named.has(name));
  return [...GROUPS, { key: "more", title: "More", names: rest }].filter(({ names }) =>
    settings.some(({ name }) => names.includes(name)),
  );
}

const SOURCES = { saved: "Changed", config: "From ballastd.toml", default: "Default" };

const spread = ({ unit, minimum, maximum }) => unit === "seconds" && maximum > 20 * minimum;
const bend = ({ minimum }) => (minimum > 0 ? 0 : 60);

export function position(setting, value) {
  const { minimum, maximum } = setting;
  const inside = Math.min(maximum, Math.max(minimum, value));
  const share = spread(setting)
    ? Math.log((inside + bend(setting)) / (minimum + bend(setting))) /
      Math.log((maximum + bend(setting)) / (minimum + bend(setting)))
    : (inside - minimum) / (maximum - minimum);
  return Math.round(share * STEPS);
}

export function valueAt(setting, place) {
  const { minimum, maximum, unit } = setting;
  const share = Number(place) / STEPS;
  if (share <= 0) return minimum;
  if (share >= 1) return maximum;
  if (unit === "count") return Math.round(minimum + share * (maximum - minimum));
  if (!spread(setting)) return Number((minimum + share * (maximum - minimum)).toFixed(1));
  const by = bend(setting);
  return Number(((minimum + by) * ((maximum + by) / (minimum + by)) ** share - by).toPrecision(2));
}

const parsed = ({ unit }, text) => (unit === "switch" ? text === "true" : Number(text));

export const same = (setting, text) =>
  String(text).trim() !== "" && parsed(setting, text) === setting.value;

export function problemOf(setting, text) {
  if (setting.unit === "switch") return null;
  const { minimum, maximum, unit } = setting;
  const value = Number(text);
  const whole = unit === "count";
  const right =
    String(text).trim() !== "" &&
    Number.isFinite(value) &&
    value >= minimum &&
    value <= maximum &&
    (!whole || Number.isInteger(value));
  const words = { percent: " percent", seconds: " seconds", count: "" }[unit];
  return right
    ? null
    : `Use a ${whole ? "whole number" : "number"} from ${minimum} to ${maximum}${words}.`;
}

export function pending(settings, draft) {
  const changes = {};
  let wrong = false;
  for (const setting of settings) {
    const text = draft[setting.name];
    if (text === undefined) continue;
    if (problemOf(setting, text)) wrong = true;
    else if (!same(setting, text)) changes[setting.name] = parsed(setting, text);
  }
  return { changes, wrong, any: wrong || Object.keys(changes).length > 0 };
}

const readable = (seconds) =>
  seconds < 120
    ? null
    : seconds < 7200
      ? `${Number((seconds / 60).toFixed(1))} min`
      : `${Number((seconds / 3600).toFixed(1))} h`;

const shown = (setting, value) => `${value}${setting.unit === "percent" ? "%" : UNITS[setting.unit] && ` ${UNITS[setting.unit]}`}`;

function gauge(group, settings, draft, rooms) {
  const setting = settings.find(({ name }) => name === group.names[0]);
  if (setting?.unit !== "percent") return null;
  const text = draft[setting.name];
  const limit = text === undefined || problemOf(setting, text) ? setting.value : Number(text);
  const room = rooms.length ? Math.min(...rooms) : null;
  const words = room == null ? "Room now is not measured" : `Room now: ${Math.floor(room)}%`;
  return h(
    "div",
    { class: "tune-gauge", "data-key": "gauge", "data-low": String(room != null && room < limit) },
    h(
      "div",
      { class: "tune-track", "aria-hidden": "true" },
      h("i", { class: "tune-zone", "data-fill": limit }),
      room == null ? null : h("i", { class: "tune-room", "data-at": Math.min(100, Math.max(0, room)) }),
    ),
    h("p", { class: "soft" }, `${words}. Acts below ${limit}%.`),
  );
}

const shortLabel = (label) => {
  const words = label.slice(label.indexOf(": ") + 1).trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
};

function toggle(setting, text, locked) {
  const { name, label, help, source } = setting;
  const on = text === undefined ? setting.value : text === "true";
  const dirty = on !== setting.value;
  return h(
    "div",
    { class: "tune", "data-key": name },
    h(
      "div",
      { class: "tune-head" },
      h(
        "label",
        { class: "tune-switch" },
        h("input", {
          type: "checkbox",
          role: "switch",
          checked: on,
          "data-tune": name,
          "aria-describedby": `tune-${name}-help`,
          disabled: locked,
        }),
        label,
      ),
      h(
        "span",
        { class: "tag", "data-source": dirty ? "draft" : source },
        dirty ? "Not saved" : SOURCES[source],
      ),
    ),
    h("p", { id: `tune-${name}-help`, class: "soft" }, help),
  );
}

const ARMS = {
  balanced: "Balanced, as set",
  aggressive: "Aggressive, as set",
  careful: "Careful",
  default: "Balanced, defaults",
  real: "Really stopped",
};

function armView(arm) {
  const missed = `Needed again within an hour: ${arm.missed_60_min}`;
  const sooner = `(5 min: ${arm.missed_5_min}, 15 min: ${arm.missed_15_min})`;
  return h(
    "li",
    { "data-key": arm.name, "data-missed": String(arm.missed_60_min > 0) },
    h("strong", null, ARMS[arm.name] ?? arm.name),
    h("span", { class: "soft" }, `Below ${Number(arm.room_percent.toFixed(1))}% for ${arm.pressure_s} s`),
    h("span", { class: "shadow-count" }, `${arm.name === "real" ? "Stopped" : "Would have stopped"}: ${arm.stops}`),
    h("span", { class: "shadow-missed" }, arm.stops ? `${missed} ${sooner}` : "Nothing to miss"),
  );
}

function stopView(stop) {
  const after = stop.needed_after_s;
  const time = after == null ? null : (readable(after) ?? `${Math.round(after)} s`);
  return h(
    "li",
    null,
    h("strong", null, stop.spec_name),
    ` ${ARMS[stop.arm] ?? stop.arm}. ${stop.reason}. `,
    time ? `Used again after ${time}.` : "Not used since.",
  );
}

export function shadowView(shadow) {
  if (!shadow?.on) return null;
  const minutes = Math.floor(shadow.watched_s / 60);
  const time = minutes < 60 ? `${minutes} min` : `${(minutes / 60).toFixed(1)} h`;
  return h(
    "div",
    { class: "shadow", "data-key": "shadow-report" },
    h("p", { class: "soft" }, `Watched for ${time}. Nothing was stopped for this.`),
    h("ul", { class: "shadow-arms" }, [shadow.real?.stops ? shadow.real : null, ...shadow.arms].filter(Boolean).map(armView)),
    shadow.recent.length
      ? h(
          "details",
          { class: "shadow-stops", "data-key": "shadow-stops" },
          h("summary", null, "Each stop"),
          h("ol", null, shadow.recent.slice(0, 10).map(stopView)),
        )
      : null,
  );
}

function row(setting, text, locked) {
  if (setting.unit === "switch") return toggle(setting, text, locked);
  const { name, label, help, unit, minimum, maximum, source, fallback } = setting;
  const value = text ?? String(setting.value);
  const problem = text === undefined ? null : problemOf(setting, text);
  const dirty = !problem && Number(value) !== setting.value;
  const long = problem || unit !== "seconds" ? null : readable(Number(value));
  return h(
    "div",
    { class: "tune", "data-key": name, "data-wrong": String(problem != null) },
    h(
      "div",
      { class: "tune-head" },
      h("label", { for: `tune-${name}` }, shortLabel(label)),
      h(
        "span",
        { class: "tag", "data-source": dirty || problem ? "draft" : source },
        dirty || problem ? "Not saved" : SOURCES[source],
      ),
    ),
    h(
      "div",
      { class: "tune-inputs" },
      h("input", {
        type: "range",
        min: 0,
        max: STEPS,
        value: position(setting, problem ? setting.value : Number(value)),
        "data-slide": name,
        "aria-label": `${label}, slider`,
        "aria-valuetext": problem ? null : shown(setting, value),
        disabled: locked,
      }),
      h(
        "span",
        { class: "tune-number" },
        h("input", {
          id: `tune-${name}`,
          type: "number",
          inputmode: unit === "count" ? "numeric" : "decimal",
          min: minimum,
          max: maximum,
          step: unit === "count" ? 1 : "any",
          value,
          "data-tune": name,
          "aria-invalid": String(problem != null),
          "aria-describedby": `tune-${name}-help`,
          disabled: locked,
        }),
        h("span", { class: "soft", "aria-hidden": "true" }, UNITS[unit]),
      ),
    ),
    h(
      "p",
      { id: `tune-${name}-help`, class: problem ? "tune-problem" : "soft" },
      problem ?? `${long ? `${long}. ` : ""}${help}`,
    ),
    source === "saved"
      ? h(
          "button",
          { type: "button", class: "quiet", "data-key": "reset", "data-reset": name, disabled: locked },
          `Back to ${shown(setting, fallback)}`,
        )
      : null,
  );
}

export function tuningView(found, draft, { locked, lockedText, rooms, shadow }) {
  if (!found) return [h("p", { class: "soft", "data-key": "loading" }, "Loading…")];
  const { settings, problem } = found;
  const { any, wrong, changes } = pending(settings, draft);
  const count = Object.keys(changes).length;
  return [
    h(
      "p",
      { class: "soft", "data-key": "intro" },
      "When Auto Optimise acts, and how fast. Changes apply at once and stay after a restart. " +
        "The defaults suit most computers.",
    ),
    problem
      ? h("p", { class: "tune-problem", "data-key": "problem", role: "status" }, `At the start, ${problem}. Saving replaces them.`)
      : null,
    h(
      "div",
      { class: "tune-groups", "data-key": "groups" },
      grouped(settings).map((group) =>
        h(
          "fieldset",
          { "data-key": group.key, "data-group": group.key },
          h("legend", null, group.title),
          group.key === "more" ? null : gauge(group, settings, draft, rooms),
          group.names.map((name) => {
            const setting = settings.find((each) => each.name === name);
            return setting ? row(setting, draft[name], locked) : null;
          }),
          group.key === "shadow" ? shadowView(shadow) : null,
        ),
      ),
    ),
    h(
      "div",
      { class: "tune-actions", "data-key": "actions" },
      h(
        "button",
        { type: "submit", class: "primary", "data-key": "save", disabled: locked || wrong || !count },
        count ? `Save ${count} change${count === 1 ? "" : "s"}` : "Save",
      ),
      h("button", { type: "button", "data-key": "undo", "data-undo": "", disabled: locked || !any }, "Undo"),
      h(
        "button",
        {
          type: "button",
          "data-key": "all",
          "data-reset": "",
          disabled: locked || !settings.some(({ source }) => source === "saved"),
        },
        "Reset all",
      ),
      h(
        "p",
        { class: "soft", "data-key": "note" },
        locked ? lockedText : "The same settings: ballast auto, [auto_optimise] in ballastd.toml, or MCP.",
      ),
    ),
  ].filter(Boolean);
}
