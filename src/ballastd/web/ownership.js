import { h, patch } from "./dom.js";

const FIELDS = [
  {
    name: "detect",
    label: "Look for the owner in the environment",
    help: "Programs that reserve memory read the variables below to say which agent they work for.",
  },
  {
    name: "record_command",
    label: "Record the name of the program",
    help: "Only its name, never its path or arguments.",
  },
  {
    name: "required",
    label: "Refuse a reservation without an owner",
    help: "It then has to name a thread, a run or a job. Older clients cannot, and are refused.",
  },
  {
    name: "thread_env",
    label: "Variables with the thread",
    help: "Names with commas between them. The first one that is set counts.",
  },
  { name: "run_env", label: "Variables with the run", help: "The same for a run or a turn." },
  { name: "job_env", label: "Variables with the job", help: "The same for a job, as of bcoord." },
];
const SOURCES = { default: "Default", config: "From the file", saved: "Changed" };
const NAME = /^[A-Za-z_][A-Za-z0-9_]{0,127}$/;
const SECRET =
  /TOKEN|SECRET|PASSW|CREDENTIAL|AUTHORIZ|COOKIE|API_?KEY|(?:^|_)(?:KEY|PASS|AUTH|PAT)(?:_|$)/i;

const isList = (value) => Array.isArray(value);
const names = (text) =>
  text
    .split(",")
    .map((each) => each.trim())
    .filter(Boolean);
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const short = (id) => (id.length > 28 ? `${id.slice(0, 13)}\u2026${id.slice(-12)}` : id);

const PARTS = [
  ["thread_id", "Thread"],
  ["run_id", "Run"],
  ["job_id", "Job"],
  ["command", "Program"],
];

export function identityLines(identity) {
  const said = PARTS.filter(([name]) => identity?.[name]);
  if (!said.length) return [h("div", { class: "soft" }, "Did not say which agent it is for")];
  return said.map(([name, label]) =>
    h("div", { class: "soft", title: `${label}: ${identity[name]}` }, `${label} ${short(identity[name])}`),
  );
}

export const identityFacts = (identity) =>
  PARTS.map(([name, label]) => [label, identity?.[name] ?? null]);

export function coverageText(coverage) {
  if (!coverage?.active) return "";
  const { active, identified, measured } = coverage;
  return `${identified} of ${active} say who they are for. The use of ${measured} is measured, the others are held in full.`;
}

export function problemOf(value) {
  if (!isList(value)) return null;
  if (value.length > 16) return "At most 16 names.";
  const wrong = value.find((each) => !NAME.test(each));
  if (wrong !== undefined) return `${wrong} cannot be the name of a variable.`;
  const secret = value.find((each) => SECRET.test(each));
  return secret === undefined ? null : `${secret} can hold a secret, so it is not allowed.`;
}

function field({ name, label, help }, { settings, sources }, draft, locked) {
  const value = draft[name] ?? settings[name];
  const problem = problemOf(value);
  const described = `own-${name}-help`;
  const common = { id: `own-${name}`, "data-own": name, "aria-describedby": described, disabled: locked };
  const input = isList(settings[name])
    ? h("input", {
        type: "text",
        maxlength: 2100,
        spellcheck: "false",
        value: value.join(", "),
        "aria-invalid": String(problem != null),
        ...common,
      })
    : h("input", { type: "checkbox", checked: value, ...common });
  const changed = name in draft;
  return h(
    "div",
    { class: "tune", "data-key": name, "data-wrong": String(problem != null) },
    h(
      "div",
      { class: "tune-head" },
      h("label", { for: `own-${name}` }, label),
      h(
        "span",
        { class: "tag", "data-source": changed ? "draft" : sources[name] },
        changed ? "Not saved" : SOURCES[sources[name]],
      ),
    ),
    input,
    h("p", { id: described, class: problem ? "tune-problem" : "soft" }, problem ?? help),
  );
}

export function ownershipPanel({ details, form, load, save }) {
  let found = null;
  let draft = {};
  let view = { locked: true, lockedText: "" };

  const draw = () => {
    if (!found) {
      patch(form, [h("p", { class: "soft", "data-key": "loading" }, "Loading\u2026")]);
      return;
    }
    const { locked, lockedText } = view;
    const count = Object.keys(draft).length;
    const wrong = Object.values(draft).some((value) => problemOf(value));
    const changed = Object.values(found.sources).includes("saved");
    patch(
      form,
      [
        found.problem
          ? h("p", { class: "tune-problem", "data-key": "problem", role: "status" }, `At the start, ${found.problem}. Saving replaces them.`)
          : null,
        h(
          "div",
          { class: "tune-groups", "data-key": "groups" },
          FIELDS.map((each) => field(each, found, draft, locked)),
        ),
        h(
          "div",
          { class: "tune-actions", "data-key": "actions" },
          h(
            "button",
            { type: "submit", class: "primary", "data-key": "save", disabled: locked || wrong || !count },
            count ? `Save ${count} change${count === 1 ? "" : "s"}` : "Save",
          ),
          h("button", { type: "button", "data-key": "undo", "data-undo": "", disabled: locked || !count }, "Undo"),
          h(
            "button",
            { type: "button", "data-key": "all", "data-reset": "", disabled: locked || !changed },
            "Reset all",
          ),
          h(
            "p",
            { class: "soft", "data-key": "note" },
            locked ? lockedText : "The same settings: ballast ownership, [ownership] in ballastd.toml, or MCP.",
          ),
        ),
      ].filter(Boolean),
    );
  };

  const take = (next) => {
    found = next;
    draft = {};
    draw();
    for (const input of form.querySelectorAll("[data-own]")) {
      const value = found.settings[input.dataset.own];
      if (isList(value)) input.value = value.join(", ");
      else input.checked = value;
    }
  };

  details.addEventListener("toggle", async () => {
    if (!details.open || Object.keys(draft).length) return;
    const next = await load();
    if (next && !Object.keys(draft).length) take(next);
  });

  form.addEventListener("input", ({ target }) => {
    const name = target.dataset.own;
    if (!found || !name) return;
    const value = isList(found.settings[name]) ? names(target.value) : target.checked;
    if (same(value, found.settings[name])) delete draft[name];
    else draft[name] = value;
    draw();
  });

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const wrong = Object.values(draft).some((value) => problemOf(value));
    if (!view.locked && !wrong && Object.keys(draft).length) save({ ...draft }, take);
  });

  form.addEventListener("click", ({ target }) => {
    const button = target.closest("button");
    if (!found || !button || button.disabled) return;
    if (button.dataset.undo != null) take(found);
    else if (button.dataset.reset != null) {
      save(Object.fromEntries(FIELDS.map(({ name }) => [name, null])), take);
    }
  });

  return {
    render(offered, next) {
      details.hidden = !offered;
      view = next;
      if (offered && details.open) draw();
    },
    forget() {
      found = null;
      draft = {};
      details.open = false;
      patch(form, []);
    },
  };
}
