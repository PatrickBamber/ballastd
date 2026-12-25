import { icon } from "./charts.js";
import { duration, gib, gibAvailable, h } from "./dom.js";
import { miniPool, worstLevel } from "./memory.js";
import { holderText } from "./owners.js";
import { startingSoon } from "./starting.js";
import { calm } from "./visual.js";

const GIB = 2 ** 30;
const MIB = 2 ** 20;

const TITLES = {
  roomy: "Your memory is healthy",
  low: "Memory is running low",
  settling: "A model is still loading",
  over: "Memory is overcommitted",
  unknown: "Memory is not measured",
};

const KINDS = {
  oversized: ["shrink", (name) => `${name} declares more than it uses`],
  undersized: ["grow", (name) => `${name} uses more than it declares`],
  settling: ["clock", () => "A start is in progress"],
  cache: ["layers", () => "File cache counts as free"],
  floor: ["floor", () => "The safety floor"],
  over: ["warn", () => "Why memory is short"],
  kv_cache: ["shrink", (name) => `The KV cache of ${name} is bigger than it needs`],
};

const WHY = {
  in_use: (name) => `${name} is in use right now.`,
  unknown: (name) => `Nothing says whether ${name} is in use, so it is left alone.`,
  pinned: (name) => `${name} is pinned: the configuration says never to stop it here.`,
  recently_used: (name) => `${name} was used a short while ago.`,
};

const amounts = (frees) =>
  Object.entries(frees)
    .map(([pool, bytes]) => `${gib(bytes)} of ${pool}`)
    .join(" and ");

const size = (bytes) => (bytes % GIB === 0 ? `${bytes / GIB}GiB` : `${Math.ceil(bytes / MIB)}MiB`);

const PLAIN = /^[A-Za-z0-9][A-Za-z0-9._:-]*$/;

const key = (name) => (/^[A-Za-z0-9_-]+$/.test(name) ? name : `"${name}"`);

export function configLine(charges, domains, suggested) {
  const mine = domains.filter((domain) => charges[domain] != null);
  if (!mine.length || suggested == null) return null;
  if (!Object.keys(charges).every((domain) => PLAIN.test(domain))) return null;
  const largest = mine.reduce((a, b) => (charges[b] > charges[a] ? b : a));
  const total = mine.reduce((sum, domain) => sum + charges[domain], 0);
  const rest = total - charges[largest];
  const next = { ...charges };
  if (suggested > rest) next[largest] = suggested - rest;
  else for (const domain of mine) next[domain] = Math.ceil((charges[domain] * suggested) / total);
  const entries = Object.entries(next).map(
    ([domain, bytes]) => `${key(domain)} = "${size(bytes)}"`,
  );
  return `charges = { ${entries.join(", ")} }`;
}

function compare(rows) {
  const most = Math.max(...rows.map(([, bytes]) => bytes), 1);
  return h(
    "div",
    { class: "compare", "data-key": "compare" },
    rows.map(([label, bytes, tone]) =>
      h(
        "div",
        { "data-key": label },
        h("span", { class: "soft" }, label),
        h(
          "span",
          { class: "compare-track", "aria-hidden": "true" },
          h("i", { "data-tone": tone, "data-fill": (100 * bytes) / most }),
        ),
        h("span", { class: "num" }, gib(bytes)),
      ),
    ),
  );
}

function sizes(advice, status, profiles) {
  const workload = status.workloads.find((each) => each.workload_id === advice.workload_id);
  const profile = profiles.find((each) => each.name === advice.spec_name);
  const charges = profile?.charges ?? workload?.charges;
  const pool = status.pools.find((each) => each.pool === advice.pool);
  if (!charges || !pool || advice.suggested_bytes == null) return null;
  const current =
    advice.bytes ?? pool.domains.reduce((sum, domain) => sum + (charges[domain] ?? 0), 0);
  if (!current) return null;
  return { current, line: configLine(charges, pool.domains, advice.suggested_bytes) };
}

function card(advice, index, status, profiles) {
  const [picture, title] = KINDS[advice.kind] ?? ["optimise", () => "Suggestion"];
  const name = advice.spec_name ?? advice.workload_id;
  const found = ["oversized", "undersized"].includes(advice.kind)
    ? sizes(advice, status, profiles)
    : null;
  const pool = status.pools.find((each) => each.pool === advice.pool) ?? status.pools[0];
  const cache = advice.kind === "kv_cache" && advice.suggested_bytes != null;
  const change = cache ? advice.suggested_bytes - advice.bytes : found ? advice.suggested_bytes - found.current : null;
  const amount =
    change != null
      ? `${change < 0 ? "−" : "+"}${gib(Math.abs(change))}`
      : !advice.bytes
        ? null
        : gib(advice.bytes);
  return h(
    "li",
    { class: "advice", "data-key": `${advice.kind}:${index}`, "data-kind": advice.kind },
    h("span", { class: "advice-icon", "aria-hidden": "true" }, icon(picture)),
    h(
      "div",
      { class: "advice-head" },
      h("h4", null, title(name ?? "A workload")),
      amount ? h("strong", { class: "advice-amount" }, amount) : null,
    ),
    cache
      ? compare([
          ["Set aside", advice.bytes, "now"],
          ["Suggested", advice.suggested_bytes, "then"],
        ])
      : found
      ? compare([
          ["Declared", found.current, "now"],
          ["Suggested", advice.suggested_bytes, "then"],
        ])
      : advice.bytes && pool?.capacity_bytes
        ? h(
            "span",
            { class: "compare-track share", "aria-hidden": "true" },
            h("i", { "data-fill": Math.min(100, (100 * advice.bytes) / pool.capacity_bytes) }),
          )
        : null,
    h("p", { class: "advice-why" }, advice.reason),
    found?.line
      ? h(
          "div",
          { class: "config" },
          h("span", { class: "soft" }, `For ${name} in ballastd.toml:`),
          h("code", null, found.line),
          h("button", { type: "button", "data-copy": found.line }, "Copy"),
        )
      : null,
  );
}

function kept(entries, status) {
  if (!entries.length) return null;
  const nameOf = (id) => {
    const workload = status.workloads.find((each) => each.workload_id === id);
    if (!workload) return id;
    const copies = status.workloads.filter((each) => each.spec_name === workload.spec_name);
    return copies.length > 1 ? id : workload.spec_name;
  };
  return h(
    "details",
    { class: "kept", "data-key": "kept" },
    h("summary", null, `Why the rest stays (${entries.length})`),
    h(
      "ul",
      null,
      entries.map((entry) => {
        const name = nameOf(entry.workload_id);
        const sentence = WHY[entry.code]?.(name) ?? `${name}: ${entry.reason}`;
        return h(
          "li",
          {
            "data-key": entry.workload_id,
            "data-code": entry.code ?? null,
            title: `${entry.workload_id}: ${entry.reason}`,
          },
          h("span", { class: "kept-dot", "aria-hidden": "true" }),
          h("span", null, sentence),
        );
      }),
    ),
  );
}

const unproven = (entry) =>
  entry.code ? entry.code === "unknown" : entry.reason.startsWith("not known to be idle");

export function optimiseView(plan, status, profiles, { who, readOnly, readOnlyText }) {
  const level = plan.level in TITLES ? plan.level : worstLevel(status);
  const advice = plan.advice ?? [];
  const evicted = plan.reclaim.map((found) => found.workload_id);
  const affected = new Set(plan.reclaim.flatMap((found) => found.dependants));
  for (const id of evicted) affected.delete(id);
  const unknown = plan.kept.filter(unproven).length;
  const total = amounts(plan.frees);
  let text = "";
  if (evicted.length) {
    text = readOnly
      ? `Nothing stops. ${readOnlyText}`
      : "Each workload is checked again first. One that was used in the meantime is not touched.";
  } else if (unknown) {
    text = `Use not known for ${unknown}. Add or check [workloads.metrics] to let Optimise see it.`;
  }
  const helps = advice.some(({ kind }) => ["oversized", "undersized", "over", "kv_cache"].includes(kind));
  const rooms = status.pools
    .filter(({ admissible_bytes: room }) => room != null)
    .map((pool) => `${gibAvailable(Math.max(0, pool.admissible_bytes))} of ${pool.pool}`);
  const nothing =
    !evicted.length && !helps
      ? level === "roomy"
        ? calm(
            "Nothing to do",
            rooms.length
              ? `${rooms.join(" and ")} is open for new work, and nothing known to be idle is holding memory.`
              : "Nothing known to be idle is holding memory.",
          )
        : h("p", { class: "nothing", "data-key": "none" }, "Nothing idle can be freed right now.")
      : null;
  return {
    title:
      level === "settling" && !startingSoon(status) ? "Waiting for a full reading" : TITLES[level],
    text,
    metricsHelp: unknown > 0,
    action: evicted.length && !readOnly ? "Evict idle workloads" : null,
    groups: [
      {
        tone: "stop",
        heading: `Can be freed now: ${total}`,
        items: plan.reclaim.map((found) => ({
          name: found.workload_id,
          detail: `idle for ${duration(found.idle_s)}, held by ${holderText(found.owner, who)}`,
          gain: `frees ${amounts(found.frees)}`,
        })),
      },
      {
        tone: "keep",
        heading: "Keeps running, but may stop working",
        items: [...affected].map((id) => {
          const workload = status.workloads.find((each) => each.workload_id === id);
          return {
            name: id,
            detail: workload ? `held by ${holderText(workload.owner, who)}` : null,
          };
        }),
      },
    ],
    lead: [
      h(
        "div",
        { class: "advise-state", "data-key": "state", "data-level": level },
        status.pools.map((pool) => miniPool(pool, status, profiles)),
      ),
    ],
    more: [
      nothing,
      advice.length
        ? h(
            "ul",
            { class: "advice-list", "data-key": "advice", "aria-label": "Suggestions" },
            advice.map((each, index) => card(each, index, status, profiles)),
          )
        : null,
      kept(plan.kept, status),
    ].filter(Boolean),
  };
}

const AUTO = { off: "Off", balanced: "Balanced", aggressive: "Aggressive" };

const BEFORE_SETTINGS = {
  balanced_room_percent: 10,
  balanced_pressure_s: 45,
  aggressive_room_percent: 20,
  aggressive_pressure_s: 15,
  cooldown_s: 120,
  stops_per_pass: 1,
};

function limits(status, mode) {
  const found = status.auto_settings ?? BEFORE_SETTINGS;
  return {
    percent: found[`${mode}_room_percent`],
    wait: found[`${mode}_pressure_s`],
    pause: found.cooldown_s,
    stops: found.stops_per_pass,
  };
}

function autoOutlook(status, mode) {
  const share = limits(status, mode).percent / 100;
  const measured = status.pools.filter((pool) => pool.admissible_bytes != null);
  const low = measured.filter((pool) => pool.admissible_bytes < share * pool.capacity_bytes);
  const helps = ({ charges }) =>
    low.some((pool) => pool.domains.some((domain) => charges[domain] > 0));
  const idle = status.workloads.filter((each) => each.use?.reclaimable && helps(each));
  return { measured, low, idle: idle.map((each) => each.spec_name) };
}

function autoWords(status, mode) {
  if (mode === "off") return "Idle workloads stop only when you ask, or when new work needs room.";
  const { measured, low, idle } = autoOutlook(status, mode);
  if (!measured.length) return "Waiting for a memory reading.";
  const { percent } = limits(status, mode);
  if (!low.length) return `Watching. Room for new work is above ${percent}%.`;
  const short = `Room for new work is below ${percent}%.`;
  return idle.length
    ? `${short} Can stop: ${idle.join(", ")}.`
    : `${short} Nothing idle can be stopped.`;
}

export function autoWarning(status, mode) {
  const { percent, wait, pause, stops } = limits(status, mode);
  const many = stops > 1 ? `up to ${stops} idle workloads, one after the other` : "one idle workload";
  const { low, idle } = autoOutlook(status, mode);
  const now =
    low.length && idle.length
      ? `Room is below that now, so one of these can stop soon: ${idle.join(", ")}. `
      : "";
  return (
    `${now}When room for new work stays below ${percent}% for ${duration(wait)}, ballastd stops ` +
    `${many}, even with a lease. It checks for activity right before, and then waits ` +
    `at least ${duration(pause)}. ` +
    "It does not start a stopped workload again. Pinned " +
    "workloads stay. This setting is off again after a restart of the daemon."
  );
}

export function autoBar(status, locked) {
  const current = status.auto_optimise;
  return [
    h("span", { class: "auto-dot", "data-key": "dot", "aria-hidden": "true" }),
    h("strong", { "data-key": "name" }, "Auto Optimise"),
    h(
      "div",
      { class: "segmented", "data-key": "modes", role: "group", "aria-label": "Auto Optimise" },
      Object.entries(AUTO).map(([mode, label]) =>
        h(
          "button",
          {
            type: "button",
            "data-key": `auto-${mode}`,
            "data-auto": mode,
            "aria-pressed": String(mode === current),
            disabled: locked,
          },
          mode === "off" ? label : `${label} ${limits(status, mode).percent}%`,
        ),
      ),
    ),
    h("p", { class: "soft", "data-key": "words", role: "status" }, autoWords(status, current)),
  ];
}
