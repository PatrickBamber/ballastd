import { icon } from "./charts.js";
import { glyph, machineKind } from "./environments.js";
import { trouble } from "./machines.js";
import { h, patch } from "./dom.js";

const DISMISSED_KEY = "ballastd.dismissed";
const FRESH_MS = 30000;
const ABSENT_MS = 5 * 60000;
const FOLLOW_MS = 3000;
const FOLLOW_TIMES = 600;
const ENDED = new Set(["failed", "stopped", "evicted"]);
const ICONS = {
  move: "share",
  free_idle: "optimise",
  resize: "cpu",
  repair: "refresh",
  share_back: "renew",
  moved: "tick",
};
const ID = /^[a-z0-9][a-z0-9._:-]*$/i;

const usable = (idea) =>
  idea != null &&
  typeof idea.id === "string" &&
  typeof idea.environment === "string" &&
  typeof idea.environment_name === "string" &&
  ["move", "free_idle", "resize", "repair", "share_back"].includes(idea.kind);

function read() {
  try {
    const found = JSON.parse(sessionStorage.getItem(DISMISSED_KEY) ?? "[]");
    return new Set(Array.isArray(found) ? found : []);
  } catch {
    return new Set();
  }
}

const face = (name) =>
  h("span", { class: "idea-face" }, glyph(machineKind(name)), h("span", null, name));

const picture = (from, to, amount) => {
  const size = amount && h("strong", { class: "idea-amount" }, amount);
  return h(
    "span",
    { class: "idea-picture", "data-key": "picture" },
    face(from),
    to
      ? h(
          "span",
          { class: "idea-way" },
          size,
          h("span", { class: "idea-hop", "aria-label": "to" }, h("i")),
        )
      : size,
    to && face(to),
  );
};

function wording(idea) {
  const where = idea.environment_name;
  const amount = idea.bytes == null ? null : `${Number((idea.bytes / 2 ** 30).toFixed(1))} GiB`;
  const spec = idea.spec_name ?? "this workload";
  switch (idea.kind) {
    case "move":
      return {
        title: "Move work",
        text: `${where} is low on memory. ${idea.target_name} can run ${spec} without stopping anything.`,
        amount,
        action: "Move…",
      };
    case "free_idle":
      return {
        title: "Free memory",
        text: `Idle work on ${where} is holding memory.`,
        amount,
        action: "Review…",
      };
    case "resize":
      return {
        title: "Declared size",
        text: idea.reason ?? `${spec} on ${where} does not use what is declared for it.`,
        amount: null,
        action: "Explain",
      };
    case "repair": {
      const known = trouble(idea.trouble, where);
      return {
        title: "Fix a link",
        text: `${known.title}.`,
        amount: null,
        action: known.pair ? "Pair again" : "Fix…",
      };
    }
    default:
      return {
        title: "One-way link",
        text: idea.reason ?? `${where} cannot see this machine yet.`,
        amount: null,
        action: "Make it two-way",
      };
  }
}

const card = (key, kind, title, amount, body, buttons, dismiss = null) =>
  h(
    "li",
    { class: "idea", "data-key": key, "data-kind": kind },
    h(
      "p",
      { class: "idea-head", "data-key": "head" },
      icon(ICONS[kind]),
      h("span", { class: "idea-title" }, title),
      dismiss,
    ),
    ...body,
    h("div", { class: "idea-actions", "data-key": "actions" }, buttons),
  );

const action = (id, what, text, name, tone = null) =>
  h(
    "button",
    {
      type: "button",
      class: tone,
      "data-key": what,
      "data-idea": id,
      "data-do": what,
      "aria-label": name,
    },
    text,
  );

export function suggestions({ call, confirm, notify, context, run }) {
  let ideas = [];
  let fetched = -Infinity;
  let absent = -Infinity;
  let asking = false;
  const dismissed = read();
  const moved = new Map();
  const heard = new WeakSet();
  const $ = (id) => document.getElementById(id);

  function ideaCard(idea, canControl) {
    const { title, text, amount, action: verb } = wording(idea);
    const name = `${title}: ${text}`;
    return card(
      idea.id,
      idea.kind,
      title,
      amount,
      [
        picture(idea.environment_name, idea.kind === "move" ? idea.target_name : null, amount),
        h("p", { class: "idea-text", "data-key": "text" }, text),
      ],
      canControl && action(idea.id, "act", verb, name, "primary"),
      canControl && action(idea.id, "dismiss", "×", `Dismiss: ${name}`, "idea-dismiss"),
    );
  }

  function movedCard(move, canControl) {
    const { spec, sourceName, targetName, state } = move;
    const text = {
      starting: `${spec} is starting on ${targetName}. Once it runs, you can stop the old copy.`,
      running: `${spec} now runs on ${targetName}. The old copy on ${sourceName} still runs too.`,
      failed: `${spec} does not run on ${targetName}. The copy on ${sourceName} was left as it was.`,
      unknown: `${targetName} did not say whether ${spec} runs. The copy on ${sourceName} was left as it was.`,
    }[state];
    return card(
      `moved:${move.id}`,
      "moved",
      { starting: "Starting", running: "Moved", failed: "Not running", unknown: "Not known" }[state],
      null,
      [
        picture(sourceName, targetName),
        h("p", { class: "idea-text", "data-key": "text", role: "status" }, text),
      ],
      canControl &&
        state !== "starting" && [
          state === "running" &&
            action(move.id, "stop-old", "Stop old copy…", `Stop ${spec} on ${sourceName}`, "primary"),
          action(move.id, "keep", state === "running" ? "Keep both" : "Close", text),
        ],
    );
  }

  const shown = (idea) => !dismissed.has(idea.id);

  function listen(area) {
    if (heard.has(area)) return;
    heard.add(area);
    area.addEventListener("click", clicked);
  }

  function fill(area, moves, list, canControl) {
    listen(area);
    const found = [
      ...moves.map((move) => movedCard(move, canControl)),
      ...list.map((idea) => ideaCard(idea, canControl)),
    ];
    area.hidden = found.length === 0;
    patch(area, found.length ? [h("ul", { class: "ideas", "data-key": "ideas" }, found)] : []);
  }

  function draw() {
    const { visible, open, canControl } = context();
    const inside = $("fleet-suggestions");
    const dialog = inside?.closest("dialog");
    const advising = dialog?.dataset.size === "wide";
    if (visible || (advising && dialog.open)) load();
    const row = $("suggestions");
    fill(
      row,
      visible ? [...moved.values()] : [],
      visible ? ideas.filter(shown) : [],
      canControl,
    );
    if (!inside) return;
    const moves = (idea) => shown(idea) && idea.kind === "move" && idea.environment === open;
    fill(
      inside,
      [],
      advising ? ideas.filter(moves) : [],
      canControl,
    );
  }

  async function load(force = false) {
    const now = performance.now();
    if (asking || now < absent || (!force && now - fetched < FRESH_MS)) return;
    asking = true;
    try {
      const found = await call("local", "GET", "fleet/suggestions");
      ideas = (Array.isArray(found?.suggestions) ? found.suggestions : []).filter(usable);
    } catch (error) {
      if (error.status === 404) {
        ideas = [];
        absent = performance.now() + ABSENT_MS;
      }
    }
    fetched = performance.now();
    asking = false;
    draw();
  }

  async function follow(move, times = 0) {
    if (moved.get(move.id) !== move) return;
    const found = await call(
      move.target,
      "GET",
      `workloads/${encodeURIComponent(move.started)}`,
    ).then(
      (reply) => reply?.workload?.state,
      (error) => (error.status === 404 ? "failed" : null),
    );
    if (found === "running") move.state = "running";
    else if (ENDED.has(found)) move.state = "failed";
    else if (times >= FOLLOW_TIMES) move.state = "unknown";
    draw();
    if (move.state === "starting") setTimeout(() => follow(move, times + 1), FOLLOW_MS);
  }

  async function stopOld(move) {
    const { spec, source, sourceName, targetName, old } = move;
    const path = `workloads/${encodeURIComponent(old)}`;
    const gone = () => moved.get(move.id) !== move;
    const look = (place, id) =>
      call(place, "GET", `workloads/${encodeURIComponent(id)}`).then(
        (reply) => ({ workload: reply?.workload, state: reply?.workload?.state ?? "unknown" }),
        (error) => ({ state: error.status === 404 ? "stopped" : "unknown" }),
      );
    const [{ workload, state }, fresh] = await Promise.all([
      look(source, old),
      look(move.target, move.started),
    ]);
    if (gone()) return;
    if (ENDED.has(state)) {
      moved.delete(move.id);
      notify("ok", `The old copy on ${sourceName} is not running any more.`);
      return draw();
    }
    if (state === "unknown") {
      return notify("error", `${sourceName} did not say whether ${old} still runs. Try again.`);
    }
    if (fresh.state !== "running") {
      if (ENDED.has(fresh.state)) move.state = "failed";
      notify(
        "error",
        ENDED.has(fresh.state)
          ? `The new copy on ${targetName} is not running any more, so the old one was kept.`
          : `${targetName} did not say that the new copy runs, so the old one was kept.`,
      );
      return draw();
    }
    const agreed = await confirm({
      environment: source,
      title: `Stop the old ${spec}?`,
      text: `This stops ${old} on ${sourceName}. ${workload.owner} loses its lease. The new copy on ${targetName} keeps running.`,
      groups: [
        {
          tone: "keep",
          heading: "Keeps running, but may stop working",
          items: (workload.dependants ?? []).map((name) => ({ name })),
        },
      ],
      action: "Stop old copy",
    });
    if (!agreed || gone()) return;
    try {
      await call(source, "POST", `${path}/stop`, { wait: true });
      moved.delete(move.id);
      notify("ok", `Stopped the old copy on ${sourceName}.`);
    } catch (error) {
      if (gone()) return;
      notify("error", error.message);
    }
    draw();
    load(true);
  }

  async function explain(idea) {
    await confirm({
      environment: idea.environment,
      title: `Declared size of ${idea.spec_name ?? "this workload"}`,
      text: `${idea.reason ?? ""} Change the size under [workloads] in ballastd.toml on ${idea.environment_name}, then restart ballastd there. Nothing changes by itself.`,
    });
  }

  async function repair(idea) {
    const known = trouble(idea.trouble, idea.environment_name);
    if (known.pair) return run.pairAgain(idea.environment, idea.environment_name);
    const retry = await confirm({
      environment: "local",
      title: known.title,
      text: known.todo,
      action: "Try again",
      look: "primary",
    });
    if (!retry) return;
    await run.retry();
    await load(true);
  }

  const act = {
    move: (idea) => run.move(idea),
    free_idle: (idea) => run.optimise(idea.environment),
    share_back: (idea) => run.twoWay(idea.environment),
    resize: explain,
    repair,
  };

  function clicked(event) {
    const button = event.target.closest("[data-idea]");
    if (!button) return;
    const { idea: id, do: what } = button.dataset;
    if (what === "keep") {
      moved.delete(id);
      return draw();
    }
    if (what === "stop-old") return stopOld(moved.get(id));
    const idea = ideas.find((found) => found.id === id);
    if (!idea) return;
    if (what === "dismiss") {
      dismissed.add(id);
      sessionStorage.setItem(DISMISSED_KEY, JSON.stringify([...dismissed]));
      return draw();
    }
    event.target.closest("dialog")?.close();
    act[idea.kind](idea);
  }

  return {
    draw,
    started(idea, target, started) {
      if (!ID.test(started) || !idea.workload_id) return;
      const move = {
        id: idea.id,
        spec: idea.spec_name,
        source: idea.environment,
        sourceName: idea.environment_name,
        target,
        targetName: idea.target_name,
        old: idea.workload_id,
        started,
        state: "starting",
      };
      moved.set(idea.id, move);
      dismissed.add(idea.id);
      follow(move);
    },
    reset() {
      ideas = [];
      moved.clear();
      fetched = -Infinity;
      absent = -Infinity;
    },
  };
}
