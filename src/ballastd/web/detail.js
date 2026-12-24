import { replay, sparkline } from "./charts.js";
import { capitalize, duration, gib, h } from "./dom.js";
import { hueOf, splitBar } from "./memory.js";
import { chip } from "./owners.js";
import { progress, startRing, startWords } from "./starting.js";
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
        workload?.readiness,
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
