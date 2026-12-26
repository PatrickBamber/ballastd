import { replay, sparkline } from "./charts.js";
import { capitalize, duration, gib, h } from "./dom.js";
import { breakdown, hueOf, splitBar } from "./memory.js";
import { chip, holder } from "./owners.js";
import { identityFacts } from "./ownership.js";
import { isStarting, progress, readinessText, startRing, startWords } from "./starting.js";
import { badge, endingText, rate, reasonText, sources, useLine } from "./visual.js";

const EVENTS = {
  reserved: "Memory set aside",
  starting: "Starting",
  ready: "Ready",
  start_failed: "Did not start",
  stopping: "Stopping",
  stopped: "Stopped",
  failed: "Failed",
};

const whole = (value) => Math.round(value).toLocaleString("en");

export function subject({ status }, { name, id }) {
  const active = status.workloads.filter((found) => found.spec_name === name);
  const workload = (id ? active.find((found) => found.workload_id === id) : active[0]) ?? null;
  const last = status.endings.find((found) => found.spec_name === name);
  const ending = !workload && last && (!id || last.workload_id === id) ? last : null;
  const other = id && !workload ? active[0]?.workload_id : null;
  return { workload, ending, other, id: id ?? workload?.workload_id ?? ending?.workload_id };
}

export function recordDetail(found, receivedAt) {
  const at = ({ age_s: age }) => receivedAt - 1000 * age;
  for (const domain of Object.keys(found.workload.charges)) {
    const points = found.memory
      .filter(({ usage }) => usage[domain] != null)
      .map((sample) => ({ at: at(sample), value: sample.usage[domain] }));
    replay(`detail:memory:${domain}`, points, (value) => `${gib(value)} in use`, 30_000);
  }
  const rates = found.rates.map((sample) => ({ at: at(sample), value: sample.tokens_per_s }));
  replay("detail:tokens", rates, (value) => `${rate(value)} tokens/s`, 60_000);
}

const section = (key, title, ...children) =>
  h("section", { class: "detail-part", "data-key": key }, h("h3", null, title), ...children);

const figure = (label, value) =>
  value == null
    ? null
    : h("div", { "data-key": label }, h("dt", null, label), h("dd", null, value));

const facts = (pairs) =>
  h(
    "dl",
    { class: "detail-facts" },
    pairs.map(([label, value]) => figure(label, value)),
  );

function covers(samples) {
  if (samples.length < 2) return "";
  return `The last ${duration(samples[0].age_s - samples.at(-1).age_s)}. `;
}

const UNREAD = "Its history could not be read.";
const KEPT = "Kept in memory only: starts again when ballastd restarts.";

function memoryPart(charges, workload, found, failed, hue) {
  const drawn = Object.keys(charges).filter((domain) =>
    found?.memory.some(({ usage }) => usage[domain] != null),
  );
  const declared = Object.values(charges).reduce((sum, each) => sum + each, 0);
  return section(
    "memory",
    "Memory",
    workload ? splitBar(workload, declared, hue) : null,
    Object.entries(charges).map(([domain, charge]) => {
      const used = workload?.usage[domain];
      const peak = found?.peak[domain];
      return h(
        "div",
        { class: "detail-memory", "data-key": domain },
        Object.keys(charges).length > 1 ? h("h4", null, domain) : null,
        h(
          "dl",
          { class: "figures" },
          figure("Reserved", gib(charge)),
          figure("In use now", used == null ? null : gib(used)),
          figure("Peak", peak == null ? null : gib(peak)),
        ),
        used == null || !charge
          ? null
          : h(
              "div",
              { class: "track", role: "img", "aria-label": `${gib(used)} of ${gib(charge)}` },
              h("div", { class: "fill", "data-fill": Math.min(100, (100 * used) / charge) }),
            ),
        drawn.includes(domain)
          ? sparkline(`detail:memory:${domain}`, { label: `Memory in ${domain}`, limit: charge })
          : null,
      );
    }),
    failed ? h("p", { class: "note", "data-key": "failed" }, UNREAD) : null,
    workload && found && !drawn.length && !Object.keys(workload.usage).length
      ? h("p", { class: "soft", "data-key": "none" }, "Its use of memory is not measured.")
      : null,
    drawn.length ? h("p", { class: "note", "data-key": "note" }, covers(found.memory), KEPT) : null,
  );
}

function modelPart(activity, found) {
  if (!activity) return null;
  const number = (value, format) => (value == null ? null : format(value));
  const known = [
    ["Prompt tokens/s", number(activity.prompt_tokens_per_s, rate)],
    ["Requests running", number(activity.requests_running, whole)],
    ["Requests waiting", number(activity.requests_waiting, whole)],
    ["Tokens generated", number(activity.generated_tokens, whole)],
    ["Prompt tokens", number(activity.prompt_tokens, whole)],
    ...(activity.models ?? []).map((model) => [
      model.name,
      model.bytes == null ? "loaded" : gib(model.bytes),
    ]),
  ].filter(([, value]) => value != null);
  const tokens = activity.generated_tokens_per_s;
  const cache = activity.kv_cache_percent;
  if (!known.length && tokens == null && cache == null) return null;
  const counted = activity.generated_tokens != null || activity.prompt_tokens != null;
  return section(
    "model",
    "Model server",
    tokens == null
      ? null
      : h(
          "p",
          { class: "amount", "data-key": "speed" },
          h("strong", null, rate(tokens)),
          h("span", { class: "soft" }, "tokens/s now"),
        ),
    found?.rates.length > 1
      ? sparkline("detail:tokens", { label: "Generated tokens per second" })
      : null,
    facts(known),
    cache == null
      ? null
      : h(
          "div",
          { class: "meter", "data-key": "cache" },
          h("span", { class: "soft" }, "KV cache in use"),
          h("span", { class: "num" }, `${cache.toFixed(1)}%`),
          h("div", { class: "track" }, h("div", { class: "fill", "data-fill": cache })),
        ),
    h(
      "p",
      { class: "note", "data-key": "note" },
      `Reported by its own server (${activity.source === "vllm" ? "vLLM" : "Ollama"}).`,
      counted ? " Totals since it started." : "",
      found?.rates.length > 1 ? " The line shows averages." : "",
    ),
  );
}

function leasePart(leases, expiry, who) {
  return section(
    "leases",
    "Leases",
    leases.length
      ? h(
          "ul",
          { class: "detail-list" },
          leases.map((lease) =>
            h(
              "li",
              { "data-key": lease.lease_id },
              chip(lease.owner, who),
              h("span", { class: "soft" }, lease.lease_id),
              h(
                "span",
                { class: "soft" },
                lease.expires_in_s == null ? "Never expires" : `Expires ${expiry(lease)}`,
              ),
            ),
          ),
        )
      : h("p", { class: "soft" }, "Nobody holds it."),
  );
}

function relationPart(profile, workload) {
  const needs = profile?.depends_on ?? [];
  const users = workload?.dependants ?? [];
  if (!needs.length && !users.length) return null;
  return section(
    "relations",
    "Dependencies",
    facts([
      ["Depends on", needs.length ? needs.join(", ") : null],
      ["Used by", users.length ? users.join(", ") : null],
    ]),
  );
}

function eventPart(found, later, failed) {
  const events = [...(found?.events ?? [])].reverse();
  return section(
    "events",
    "Recent events",
    events.length
      ? h(
          "ol",
          { class: "timeline" },
          events.map(({ event, reason, age_s: age }, index) =>
            h(
              "li",
              { "data-event": event, "data-key": `event:${events.length - index}` },
              h("strong", null, EVENTS[event] ?? capitalize(event.replaceAll("_", " "))),
              h("span", { class: "soft" }, `${duration(age + later)} ago`),
              reason ? h("span", { class: "soft why" }, reasonText(reason)) : null,
            ),
          ),
        )
      : h(
          "p",
          { class: "soft" },
          failed ? UNREAD : found ? "Nothing since ballastd started." : "\u2026",
        ),
  );
}

const pinned = (profile) => profile?.evictable === false || profile?.reclaim_idle === false;

function pinBadge(profile) {
  if (!pinned(profile)) return null;
  const setting = profile.evictable === false ? "evictable" : "reclaim_idle";
  const title = `Optimise never stops it (${setting} = false)`;
  return h(
    "span",
    { class: "state", "data-state": "pinned", "data-key": "pinned", title },
    "Pinned",
  );
}

function profilePart(profile) {
  if (!profile) return null;
  const limits = [
    profile.ttl_s == null ? null : `${duration(profile.ttl_s)} lifetime`,
    profile.idle_ttl_s == null ? null : `${duration(profile.idle_ttl_s)} idle limit`,
  ].filter(Boolean);
  return section(
    "profile",
    "Profile",
    facts([
      ["Name", profile.name],
      ["Runs as", profile.driver === "docker" ? "Container" : "Process"],
      ["Priority", profile.priority == null ? null : String(profile.priority)],
      ["Evictable", profile.evictable ? "Yes" : "No"],
      ["Optimise", pinned(profile) ? "Never stops it" : null],
      ["Lease limits", limits.length ? limits.join(", ") : null],
    ]),
    profile.argv?.length ? h("pre", { "data-key": "command" }, profile.argv.join(" ")) : null,
  );
}

export function detailView(
  data,
  shown,
  { found, failed, lost, activity, later, expiry, buttons, hint, who, since },
) {
  const { status, profiles } = data;
  const { workload, ending, other, id } = subject(data, shown);
  const profile = profiles.find((each) => each.name === shown.name) ?? null;
  const charges = workload?.charges ?? profile?.charges ?? {};
  const seen = found?.workload.workload_id === id ? found : null;
  const running = workload && seen?.running_for_s;
  const live = workload && activity?.workloads.find((each) => each.workload_id === id);
  const leases = status.leases.filter((lease) => workload && lease.workload_id === id);
  const starting = progress(workload, since);
  return [
    profile?.description
      ? h("p", { class: "what", "data-key": "what" }, profile.description)
      : null,
    lost ? h("p", { class: "alert", "data-level": "warning", "data-key": "lost" }, lost) : null,
    h(
      "div",
      { class: "detail-state", "data-key": "state" },
      badge(workload, ending, since),
      pinBadge(profile),
      useLine(workload?.use),
    ),
    starting
      ? h(
          "div",
          { class: "detail-start", "data-key": "starting" },
          startRing(starting, shown.name),
          startWords(starting),
        )
      : null,
    h(
      "p",
      { class: "soft", "data-key": "about" },
      [
        workload ? id : null,
        running == null ? null : `running for ${duration(running + later)}`,
        ending ? `ended ${endingText(ending)}` : null,
        Object.keys(charges).length ? `in ${sources(charges, status.pools)}` : null,
        readinessText(workload),
      ]
        .filter(Boolean)
        .join(", "),
    ),
    other
      ? h(
          "p",
          { "data-key": "other" },
          "This one has ended. ",
          h(
            "button",
            {
              type: "button",
              "data-key": "other-open",
              "data-open": shown.name,
              "data-workload": other,
            },
            `Show ${other}`,
          ),
        )
      : h("div", { class: "actions", "data-key": "actions" }, buttons(workload, profile)),
    hint ? h("p", { class: "note", "data-key": "hint" }, hint) : null,
    h(
      "div",
      { class: "detail-parts", "data-key": "parts" },
      memoryPart(charges, workload, seen, failed, hueOf(shown.name, profiles)),
      modelPart(live, seen),
      workload ? leasePart(leases, expiry, who) : null,
      relationPart(profile, workload),
      eventPart(seen, later, failed),
      profilePart(profile),
    ),
  ].filter(Boolean);
}

export function partOf({ status }, segment) {
  const pool = status.pools.find((each) => segment.startsWith(`${each.pool}/`));
  if (!pool) return null;
  const [first, second] = segment.slice(pool.pool.length + 1).split("/");
  const id = first.slice(2);
  if (first.startsWith("w:")) return { pool: pool.pool, kind: "workload", id };
  if (first.startsWith("r:")) return { pool: pool.pool, kind: "reservation", id };
  return { pool: pool.pool, kind: first === "free" ? second : first };
}

const track = (bytes, whole, label) =>
  bytes == null || !whole
    ? null
    : h(
        "div",
        { class: "track", role: "img", "aria-label": label },
        h("div", { class: "fill", "data-fill": Math.min(100, (100 * bytes) / whole) }),
      );

function reservationPart(entry, { later, who, release }) {
  const left = entry.expires_in_s == null ? null : Math.max(0, entry.expires_in_s - later);
  const over = entry.usage_bytes == null ? 0 : entry.usage_bytes - entry.bytes;
  const measured = {
    cgroup: /docker|libpod/.test(entry.cgroup ?? "") ? "Its container" : "Its group of processes",
    pid: `Process ${entry.pid}`,
  };
  return [
    h(
      "p",
      { class: "what", "data-key": "what" },
      "A program outside ballastd asked for this memory to be kept for it. " +
        "ballastd counts it, but did not start the program and cannot stop it.",
    ),
    section(
      "memory",
      "Memory",
      h(
        "dl",
        { class: "figures" },
        figure("Reserved", gib(entry.bytes)),
        figure("In use now", entry.usage_bytes == null ? "Not measured" : gib(entry.usage_bytes)),
        figure("Still held", entry.debt_bytes == null ? null : gib(entry.debt_bytes)),
      ),
      track(entry.usage_bytes, entry.bytes, `${gib(entry.usage_bytes ?? 0)} of ${gib(entry.bytes)}`),
      over > 0
        ? h("p", { class: "note", "data-key": "over" }, `It uses ${gib(over)} more than it reserved.`)
        : null,
    ),
    section(
      "about",
      "About",
      facts([
        ["Held by", chip(entry.owner, who)],
        ...identityFacts(entry.identity),
        ["Measured from", measured[entry.attribution] ?? "Nothing, so it is held in full"],
        ["Why held in full", entry.attribution_problem ?? null],
        ["Ends", left == null ? "When released" : `in ${duration(left)}, unless renewed`],
        ["Reservation", entry.reservation_id],
      ]),
    ),
    h("div", { class: "actions", "data-key": "actions" }, release(entry)),
  ];
}

const MEANING = {
  other:
    "What is left after everything ballastd can measure: the operating system, the desktop, other programs, and containers " +
    "that nobody told ballastd about. To name a program here, start it with ballast reserve.",
  used: "This daemon does not report which programs use it.",
  floor: "No workload or reservation gets this memory. It is the floor_bytes setting of the pool.",
  cache: "It is not lost: programs get it as soon as they need it. A model loads faster from it.",
  promised:
    "Each of these may still grow to the size it declared. If one stays far below that for long, " +
    "a smaller declared size gives the difference back.",
  held: "Each of these set memory aside and does not use all of it yet, or cannot be measured.",
  room: "A bigger workload can still start if idle ones may be stopped to make space for it.",
  short: "New work has to wait, or something has to stop, until this is gone.",
  loading: "It counts as taken from the start, so that nothing else takes it meanwhile.",
};

const plain = (rows) =>
  rows.map(([key, name, bytes, open]) =>
    h(
      "li",
      { "data-key": key },
      open
        ? h("button", { type: "button", "data-open": name, "data-workload": open }, name)
        : h("span", null, name),
      bytes == null ? null : h("span", { class: "num" }, gib(bytes)),
    ),
  );

function contributors(kind, pool, status) {
  const inside = ({ charges }) => Object.keys(charges).some((each) => pool.domains.includes(each));
  const whole = ({ charges }) => Object.keys(charges).every((each) => pool.domains.includes(each));
  const workloads = (wanted) =>
    status.workloads
      .filter((each) => inside(each) && wanted(each) && each.outstanding_bytes !== 0)
      .map((each) => [
        `w:${each.workload_id}`,
        each.spec_name,
        whole(each) ? each.outstanding_bytes : null,
        each.workload_id,
      ]);
  if (kind === "loading") return workloads((each) => isStarting(each.state));
  if (kind === "promised") return workloads((each) => !isStarting(each.state));
  if (kind !== "held") return [];
  return status.reservations
    .filter((each) => each.pool === pool.pool && each.debt_bytes !== 0)
    .map((each) => [
      `r:${each.reservation_id}`,
      each.label || holder(each.owner).name,
      each.debt_bytes,
    ]);
}

export function partView({ status, profiles }, part, context) {
  const gone = (title) => ({
    title,
    body: [h("p", { class: "soft", "data-key": "gone" }, "Nothing here any more.")],
  });
  if (part.kind === "reservation") {
    const entry = status.reservations.find((each) => each.reservation_id === part.id);
    if (!entry) return gone("Reservation");
    return {
      title: entry.label || holder(entry.owner).name,
      body: reservationPart(entry, context),
    };
  }
  const pool = status.pools.find((each) => each.pool === part.pool);
  const found = pool && breakdown(pool, status, profiles);
  if (!found) return gone("Memory");
  const segment =
    part.kind === "cache"
      ? found.cache && {
          label: "File cache",
          about: "Files kept in memory to read them faster. It already counts as free.",
          bytes: found.cache,
        }
      : found.groups
          .filter(({ kind }) => kind !== "workload" && kind !== "reservation")
          .flatMap(({ segments }) => segments)
          .find(({ key }) => key === part.kind);
  if (!segment) return gone("Memory");
  const bytes = segment.full ?? segment.bytes;
  const rows = contributors(part.kind, pool, status);
  return {
    title: segment.label,
    body: [
      h("p", { class: "what", "data-key": "what" }, segment.about),
      section(
        "memory",
        "Memory",
        h(
          "dl",
          { class: "figures" },
          figure("Size", gib(bytes)),
          figure("Share of the pool", `${Math.round((100 * bytes) / found.size)}%`),
          figure("Pool", `${pool.pool}, ${gib(found.size)}`),
        ),
        track(bytes, found.size, `${gib(bytes)} of ${gib(found.size)}`),
      ),
      rows.length
        ? section("who", "Made of", h("ul", { class: "part-list" }, plain(rows)))
        : null,
      h("p", { class: "note", "data-key": "meaning" }, MEANING[part.kind]),
    ].filter(Boolean),
  };
}
