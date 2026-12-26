import { h, patch } from "./dom.js";
import { position, valueAt } from "./tuning.js";

const KIB = 1024;
const SIZES = [
  ["TiB", KIB ** 4],
  ["GiB", KIB ** 3],
  ["MiB", KIB ** 2],
  ["KiB", KIB],
];
const GROUPS = [
  ["commit_", "Commit limit (Windows)"],
  ["macos_", "macOS memory"],
  ["psi_", "Memory pressure (Linux)"],
  ["guard_", "Memory guard"],
  ["heavy_", "Heavy programs"],
  ["telemetry_", "Crash log"],
  ["", "Other"],
];
const SOURCES = { saved: "Changed", config: "From ballastd.toml", default: "Default" };
const UNITS = { percent: "%", seconds: "s", count: "" };
const WORDS = { percent: " percent", seconds: " seconds", count: "" };
const UP_FRONT = 6;

const whole = (unit) => unit === "count" || unit === "bytes";
const inBytes = ({ unit }) => unit === "bytes";
const small = (setting) => setting.default > 0 && setting.default < KIB ** 3;
const scale = (setting) => (small(setting) ? ["MiB", KIB ** 2] : ["GiB", KIB ** 3]);
const suffix = (setting) => (inBytes(setting) ? scale(setting)[0] : UNITS[setting.unit]);
const word = (setting) => (inBytes(setting) ? ` ${scale(setting)[0]}` : WORDS[setting.unit]);
const trimmed = (value, digits) => String(Number(value.toFixed(digits)));

export function sizeText(bytes) {
  if (bytes === 0) return "0";
  const [name, size] = SIZES.find(([, each]) => bytes >= each) ?? SIZES.at(-1);
  return `${trimmed(bytes / size, 2)} ${name}`;
}

export const typed = (setting, value) =>
  String(inBytes(setting) ? value / scale(setting)[1] : value);

export function valueOf(setting, text) {
  if (setting.unit === "switch") return text === true;
  const number = String(text).trim() === "" ? Number.NaN : Number(text);
  return inBytes(setting) ? Math.round(number * scale(setting)[1]) : number;
}

export function wrongWith(setting, text) {
  const { unit, minimum, maximum } = setting;
  if (unit === "switch") return typeof text === "boolean" ? null : "Turn it on or off.";
  const value = valueOf(setting, text);
  const fine =
    Number.isFinite(value) &&
    value >= minimum &&
    value <= maximum &&
    (!whole(unit) || Number.isInteger(value));
  if (fine) return null;
  const range = `${typed(setting, minimum)} to ${typed(setting, maximum)}${word(setting)}`;
  return `Use a ${unit === "count" ? "whole number" : "number"} from ${range}.`;
}

export function said(setting, value) {
  const { unit } = setting;
  if (unit === "switch") return value ? "On" : "Off";
  if (unit === "bytes") return sizeText(value);
  if (unit === "percent") return `${value}%`;
  return unit === "seconds" ? `${value} s` : String(value);
}

export function changesOf(settings, draft) {
  const changes = {};
  let wrong = false;
  for (const setting of settings) {
    const text = draft[setting.name];
    if (text === undefined) continue;
    if (wrongWith(setting, text)) wrong = true;
    else if (valueOf(setting, text) !== setting.value) {
      changes[setting.name] = valueOf(setting, text);
    }
  }
  return { changes, wrong };
}

export const draftWithout = (draft, names) =>
  Object.fromEntries(Object.entries(draft).filter(([name]) => !names.includes(name)));

export function grouped(settings) {
  const groups = GROUPS.map(([prefix, title]) => ({ prefix, title, rows: [] }));
  for (const setting of settings) {
    groups.find(({ prefix }) => setting.name.startsWith(prefix)).rows.push(setting);
  }
  return groups.filter(({ rows }) => rows.length);
}

const slides = ({ unit, minimum, maximum }) => unit === "percent" && maximum > minimum;

function inputs(setting, text, wrong, locked) {
  const { name, unit, minimum, maximum } = setting;
  const common = {
    id: `advanced-${name}`,
    "data-advanced": name,
    "aria-describedby": `advanced-${name}-help`,
    disabled: locked,
  };
  if (unit === "switch") return h("input", { type: "checkbox", checked: text === true, ...common });
  const number = h(
    "span",
    { class: "tune-number" },
    h("input", {
      type: "number",
      inputmode: unit === "count" ? "numeric" : "decimal",
      min: typed(setting, minimum),
      max: typed(setting, maximum),
      step: unit === "count" ? 1 : "any",
      value: text,
      "aria-invalid": String(wrong != null),
      ...common,
    }),
    h("span", { class: "soft", "aria-hidden": "true" }, suffix(setting)),
  );
  if (!slides(setting)) return number;
  return h(
    "div",
    { class: "tune-inputs" },
    h("input", {
      type: "range",
      min: 0,
      max: 200,
      value: position(setting, wrong ? setting.value : Number(text)),
      "data-slide": name,
      "aria-label": `${setting.label}, slider`,
      "aria-valuetext": wrong ? null : said(setting, Number(text)),
      disabled: locked,
    }),
    number,
  );
}

function row(setting, draft, locked) {
  const { name, label, help, unit, minimum, maximum, source, fallback } = setting;
  const text = draft ?? (unit === "switch" ? setting.value : typed(setting, setting.value));
  const wrong = wrongWith(setting, text);
  const dirty = draft !== undefined;
  const range =
    unit === "switch" ? "" : ` ${said(setting, minimum)} to ${said(setting, maximum)}.`;
  return h(
    "div",
    { class: "tune", "data-key": name, "data-wrong": String(wrong != null) },
    h(
      "div",
      { class: "tune-head" },
      h("label", { for: `advanced-${name}` }, label),
      h(
        "span",
        { class: "tag", "data-source": dirty ? "draft" : source },
        dirty ? "Not saved" : SOURCES[source],
      ),
    ),
    inputs(setting, text, wrong, locked),
    h(
      "p",
      {
        id: `advanced-${name}-help`,
        class: wrong ? "tune-problem" : "soft",
        role: wrong ? "alert" : null,
      },
      wrong ?? `${help}${range}`,
    ),
    source === "saved"
      ? h(
          "button",
          {
            type: "button",
            class: "quiet",
            "data-key": "reset",
            "data-reset": name,
            disabled: locked,
          },
          `Back to ${said(setting, fallback)}`,
        )
      : null,
  );
}

const plural = (count) => `${count} change${count === 1 ? "" : "s"}`;

export function advancedFacts(settings) {
  return settings.slice(0, UP_FRONT).map((setting) =>
    h(
      "div",
      { class: "advanced-fact", "data-key": setting.name, "data-source": setting.source },
      h("dt", null, setting.label),
      h("dd", null, said(setting, setting.value), h("small", null, SOURCES[setting.source])),
    ),
  );
}

export function advancedView(found, draft, { locked, lockedText }) {
  if (!found) return [h("p", { class: "soft", "data-key": "loading" }, "Loading\u2026")];
  const { settings, problem } = found;
  const { changes, wrong } = changesOf(settings, draft);
  const count = Object.keys(changes).length;
  return [
    problem
      ? h(
          "p",
          { class: "tune-problem", "data-key": "problem", role: "status" },
          `At the start, ${problem}. Saving replaces them.`,
        )
      : null,
    h(
      "div",
      { class: "tune-groups", "data-key": "groups" },
      grouped(settings).map(({ title, rows }) =>
        h(
          "fieldset",
          { "data-key": title },
          h("legend", null, title),
          rows.map((setting) => row(setting, draft[setting.name], locked)),
        ),
      ),
    ),
    h(
      "div",
      { class: "tune-actions", "data-key": "actions" },
      h(
        "button",
        {
          type: "submit",
          class: "primary",
          "data-key": "save",
          disabled: locked || wrong || !count,
        },
        count ? `Save ${plural(count)}` : "Save",
      ),
      h(
        "button",
        {
          type: "button",
          "data-key": "undo",
          "data-undo": "",
          disabled: locked || !Object.keys(draft).length,
        },
        "Undo",
      ),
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
        locked
          ? lockedText
          : "Changes apply at once and stay after a restart. The same settings: ballast advanced, [advanced] in ballastd.toml, or MCP.",
      ),
    ),
  ].filter(Boolean);
}

export function advancedPanel({ section, facts, details, changed, form, load, save }) {
  let found = null;
  let draft = {};
  let asked = false;
  let view = { locked: true, lockedText: "" };

  const settingOf = (name) => found?.settings.find((each) => each.name === name);

  const draw = () => {
    patch(facts, found ? advancedFacts(found.settings) : []);
    const saved = found?.settings.filter(({ source }) => source === "saved").length ?? 0;
    changed.hidden = !saved;
    changed.textContent = `${saved} changed`;
    patch(form, advancedView(found, draft, view));
  };

  const fill = () => {
    for (const input of form.querySelectorAll("[data-advanced]")) {
      const setting = settingOf(input.dataset.advanced);
      const kept = draft[setting.name];
      if (setting.unit === "switch") input.checked = kept ?? setting.value;
      else input.value = kept ?? typed(setting, setting.value);
    }
    for (const input of form.querySelectorAll("[data-slide]")) {
      const setting = settingOf(input.dataset.slide);
      const kept = draft[setting.name];
      const fine = kept !== undefined && !wrongWith(setting, kept);
      input.value = String(position(setting, fine ? Number(kept) : setting.value));
    }
  };

  const take = (next, kept = {}) => {
    found = next;
    draft = kept;
    draw();
    fill();
  };

  const refresh = async () => {
    asked = true;
    const next = await load();
    if (!next) asked = false;
    else if (!Object.keys(draft).length) take(next);
  };

  details.addEventListener("toggle", () => {
    if (details.open && !Object.keys(draft).length) refresh();
  });

  form.addEventListener("input", ({ target }) => {
    const slid = target.dataset.slide;
    const name = slid ?? target.dataset.advanced;
    const setting = settingOf(name);
    if (!setting) return;
    const next =
      setting.unit === "switch"
        ? target.checked
        : slid
          ? String(valueAt(setting, target.value))
          : target.value;
    if (!wrongWith(setting, next) && valueOf(setting, next) === setting.value) delete draft[name];
    else draft[name] = next;
    draw();
    const twin = form.querySelector(`[${slid ? "data-advanced" : "data-slide"}="${name}"]`);
    if (slid) twin.value = next;
    else if (twin && !wrongWith(setting, next)) {
      twin.value = String(position(setting, Number(next)));
    }
  });

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!found || view.locked) return;
    const { changes, wrong } = changesOf(found.settings, draft);
    if (!wrong && Object.keys(changes).length) save(changes, take);
  });

  form.addEventListener("click", ({ target }) => {
    const button = target.closest("button");
    if (!found || !button || button.disabled) return;
    if (button.dataset.undo != null) take(found);
    else if (button.dataset.reset != null) {
      const names = button.dataset.reset
        ? [button.dataset.reset]
        : found.settings.map(({ name }) => name);
      save(Object.fromEntries(names.map((name) => [name, null])), (next) =>
        take(next, draftWithout(draft, names)),
      );
    }
  });

  return {
    render(offered, next) {
      section.hidden = !offered;
      view = next;
      if (!offered) return;
      if (!asked) refresh();
      draw();
    },
    forget() {
      found = null;
      draft = {};
      asked = false;
      details.open = false;
      patch(form, []);
      patch(facts, []);
    },
  };
}
