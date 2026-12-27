import { gib, h, patch } from "./dom.js";

const MIB = 2 ** 20;
const GIB = 2 ** 30;
const SOURCES = { saved: "Changed", config: "From ballastd.toml", default: "Default" };
const UNITS = { percent: "%", seconds: "s", count: "" };

const GROUPS = [
  ["headroom_", "Room for more workers (ballast headroom)"],
  ["macos_", "Memory guard (macOS)"],
  ["heavy_", "Other programs (macOS)"],
  ["telemetry_", "Crash log"],
  ["bench_", "Benchmark (ballast bench)"],
  ["tune_", "Tuning (ballast tune)"],
];
const FOLDER = /^(~[\\/]|[A-Za-z]:[\\/]|\/(?!\/))/;

const isText = (unit) => unit === "choice" || unit === "folder";
const isFolder = (text) =>
  text === "" || ([...text].length <= 1024 && FOLDER.test(text) && !/(?! )[\p{C}\p{Z}]/u.test(text));

const scaleOf = ({ default: usual }) => (usual > 0 && usual < GIB ? MIB : GIB);
const unitOf = (setting) =>
  setting.unit === "bytes" ? (scaleOf(setting) === MIB ? "MiB" : "GiB") : UNITS[setting.unit];
const textOf = (setting, value) => String(setting.unit === "bytes" ? value / scaleOf(setting) : value);

const said = (setting, value) => {
  const { unit } = setting;
  if (unit === "switch") return value ? "on" : "off";
  if (unit === "choice") return value;
  if (unit === "folder") return value || "the default folder";
  const shown = unit === "bytes" ? Number((value / scaleOf(setting)).toFixed(3)) : value;
  return `${shown} ${unitOf(setting)}`.trim();
};

export function valueOf(setting, text) {
  if (setting.unit === "switch" || isText(setting.unit)) return text;
  if (String(text).trim() === "") return NaN;
  return setting.unit === "bytes" ? Math.round(Number(text) * scaleOf(setting)) : Number(text);
}

export function problemOf(setting, text) {
  const { unit, minimum, maximum, choices } = setting;
  if (unit === "switch") return null;
  if (unit === "choice") return choices.includes(text) ? null : `Use one of ${choices.join(", ")}.`;
  if (unit === "folder") {
    return isFolder(text) ? null : "Use the full path of a folder on this machine, or nothing for the default.";
  }
  const value = valueOf(setting, text);
  const whole = unit === "count";
  const right = value >= minimum && value <= maximum && (!whole || Number.isInteger(value));
  if (right) return null;
  const kind = whole ? "whole number" : "number";
  return `Use a ${kind} from ${textOf(setting, minimum)} to ${said(setting, maximum)}.`;
}

export function pending(settings, draft) {
  const changes = {};
  let wrong = false;
  for (const setting of settings) {
    const text = draft[setting.name];
    if (text === undefined) continue;
    if (problemOf(setting, text)) wrong = true;
    else if (valueOf(setting, text) !== setting.value) changes[setting.name] = valueOf(setting, text);
  }
  return { changes, wrong, any: wrong || Object.keys(changes).length > 0 };
}

function gauge(commit, known) {
  if (!commit && !known) return null;
  if (!commit) {
    return h(
      "p",
      { class: "adv-note", "data-key": "gauge" },
      "Only Windows has a commit limit. On this computer the two settings for it change nothing.",
    );
  }
  const { limit_bytes: limit, available_bytes: free, floor_bytes: floor, enforced } = commit;
  const share = (bytes) => (limit ? Math.min(100, Math.max(0, (100 * bytes) / limit)) : 0);
  const used = Math.max(0, limit - free);
  return h(
    "figure",
    { class: "adv-gauge", "data-key": "gauge", "data-enforced": String(enforced) },
    h(
      "div",
      { class: "adv-track", "aria-hidden": "true" },
      h("i", { class: "adv-used", "data-fill": share(used) }),
      h("i", { class: "adv-floor", "data-fill": enforced ? share(floor) : 0 }),
    ),
    h(
      "figcaption",
      null,
      h("span", { class: "adv-key adv-key-used" }, `In use ${gib(used)}`),
      h("span", { class: "adv-key" }, `Free ${gib(free)}`),
      h("span", { class: "adv-key adv-key-floor" }, enforced ? `Kept free ${gib(floor)}` : "Limit not respected"),
      h("span", { class: "soft" }, `Limit ${gib(limit)}`),
    ),
  );
}

function field(setting, shown, wrong, common) {
  const { unit, minimum, maximum, choices } = setting;
  if (unit === "switch") {
    return h("input", { type: "checkbox", role: "switch", class: "adv-switch", checked: shown, ...common });
  }
  if (unit === "choice") {
    const options = choices.map((each) =>
      h("option", { value: each, "data-key": each, selected: each === shown }, each),
    );
    return h("select", common, options);
  }
  if (unit === "folder") {
    return h("input", {
      type: "text",
      class: "adv-folder",
      autocomplete: "off",
      spellcheck: "false",
      placeholder: "Default folder",
      value: shown,
      "aria-invalid": String(wrong),
      ...common,
    });
  }
  return h(
    "span",
    { class: "tune-number" },
    h("input", {
      type: "number",
      inputmode: "decimal",
      min: textOf(setting, minimum),
      max: textOf(setting, maximum),
      step: unit === "count" ? 1 : "any",
      value: shown,
      "aria-invalid": String(wrong),
      ...common,
    }),
    h("span", { class: "soft" }, unitOf(setting)),
  );
}

function row(setting, text, locked) {
  const { name, label, help, unit, source, value, fallback } = setting;
  const shown = text ?? (unit === "switch" ? value : textOf(setting, value));
  const problem = problemOf(setting, shown);
  const dirty = problem != null || valueOf(setting, shown) !== value;
  const id = `adv-${name}`;
  const common = { id, "data-adv": name, "aria-describedby": `${id}-help`, disabled: locked };
  return h(
    "div",
    { class: "tune adv-row", "data-key": name, "data-wrong": String(problem != null) },
    h(
      "div",
      { class: "tune-head" },
      h("label", { for: id }, label),
      h("span", { class: "tag", "data-source": dirty ? "draft" : source }, dirty ? "Not saved" : SOURCES[source]),
    ),
    field(setting, shown, problem != null, common),
    h("p", { id: `${id}-help`, class: problem ? "tune-problem" : "soft" }, problem ?? help),
    source === "saved"
      ? h(
          "button",
          { type: "button", class: "quiet", "data-key": "reset", "data-reset": name, disabled: locked },
          `Back to ${said(setting, fallback)}`,
        )
      : null,
  );
}

export function advancedPanel({ form, load, save }) {
  let found = null;
  let draft = {};
  let view = { locked: true, lockedText: "", commit: null, known: false };

  const rows = (settings, key, locked) =>
    h(
      "div",
      { class: "tune-groups", "data-key": key },
      settings.map((each) => row(each, draft[each.name], locked)),
    );

  const groups = (settings, locked) => {
    const rest = settings.filter(({ name }) => !GROUPS.some(([start]) => name.startsWith(start)));
    const named = GROUPS.flatMap(([start, title]) => {
      const own = settings.filter(({ name }) => name.startsWith(start));
      if (!own.length) return [];
      return [h("h4", { class: "adv-title", "data-key": `${start}title` }, title), rows(own, `${start}rows`, locked)];
    });
    return [rows(rest, "groups", locked), ...named];
  };

  const draw = () => {
    if (!found) {
      patch(form, [h("p", { class: "soft", "data-key": "loading" }, "Loading\u2026")]);
      return;
    }
    const { settings, problem } = found;
    const { locked, lockedText, commit, known } = view;
    const { any, wrong, changes } = pending(settings, draft);
    const count = Object.keys(changes).length;
    patch(
      form,
      [
        problem
          ? h("p", { class: "tune-problem", "data-key": "problem", role: "status" }, `At the start, ${problem}. Saving replaces them.`)
          : null,
        gauge(commit, known),
        ...groups(settings, locked),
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
            locked ? lockedText : "The same settings: ballast advanced, [advanced] in ballastd.toml, or MCP.",
          ),
        ),
      ].filter(Boolean),
    );
    for (const fill of form.querySelectorAll("[data-fill]")) fill.style.width = `${fill.dataset.fill}%`;
  };

  const take = (next) => {
    found = next;
    draft = {};
    draw();
    for (const input of form.querySelectorAll("[data-adv]")) {
      const setting = found.settings.find(({ name }) => name === input.dataset.adv);
      if (setting.unit === "switch") input.checked = setting.value;
      else input.value = textOf(setting, setting.value);
    }
  };

  form.addEventListener("input", ({ target }) => {
    const setting = found?.settings.find(({ name }) => name === target.dataset.adv);
    if (!setting) return;
    const text = setting.unit === "switch" ? target.checked : target.value;
    if (!problemOf(setting, text) && valueOf(setting, text) === setting.value) delete draft[setting.name];
    else draft[setting.name] = text;
    draw();
  });

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!found || view.locked) return;
    const { changes, wrong } = pending(found.settings, draft);
    if (!wrong && Object.keys(changes).length) save(changes, take);
  });

  form.addEventListener("click", ({ target }) => {
    const button = target.closest("button");
    if (!found || !button || button.disabled) return;
    if (button.dataset.undo != null) take(found);
    else if (button.dataset.reset != null) {
      const names = button.dataset.reset ? [button.dataset.reset] : found.settings.map(({ name }) => name);
      save(Object.fromEntries(names.map((name) => [name, null])), take);
    }
  });

  return {
    async open() {
      draw();
      if (Object.keys(draft).length) return;
      const next = await load();
      if (next && !Object.keys(draft).length) take(next);
    },
    render(next) {
      view = next;
      draw();
    },
    forget() {
      found = null;
      draft = {};
      patch(form, []);
    },
  };
}
