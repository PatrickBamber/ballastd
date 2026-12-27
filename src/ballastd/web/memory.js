import { icon } from "./charts.js";
import { duration, gib, gibAvailable, h } from "./dom.js";
import { holder } from "./owners.js";
import { isStarting, progress, startRing, startText } from "./starting.js";

const MIB = 2 ** 20;
const HUES = 5;

const POOL_KINDS = {
  unified: "Shared by CPU and GPU",
  vram: "GPU memory",
  ram: "System RAM",
};

export const LEVELS = {
  roomy: "Healthy",
  low: "Running low",
  settling: "Loading, settling",
  over: "Overcommitted",
  unknown: "Not measured",
};

const RANK = ["unknown", "roomy", "settling", "low", "over"];

const chargesIn = (pool, charges) => pool.domains.filter((domain) => domain in charges);

const startingIn = (pool, status) =>
  status.workloads.filter(
    (workload) => isStarting(workload.state) && chargesIn(pool, workload.charges).length,
  );

export function levelOf(pool, status) {
  if (pool.level in LEVELS) return pool.level;
  const { headroom_bytes: left, capacity_bytes: size } = pool;
  if (left == null || !size) return "unknown";
  if (left < 0) return startingIn(pool, status).length ? "settling" : "over";
  return left / size < 0.1 ? "low" : "roomy";
}

export const worstLevel = (status) =>
  status.pools
    .map((pool) => levelOf(pool, status))
    .reduce(
      (worst, level) => (RANK.indexOf(level) > RANK.indexOf(worst) ? level : worst),
      "unknown",
    );

export function hueOf(name, profiles) {
  const index = profiles.findIndex((profile) => profile.name === name);
  const fallback = [...name].reduce((sum, letter) => sum + letter.codePointAt(0), 0);
  return 1 + ((index < 0 ? fallback : index) % HUES);
}

const PARTS = {
  gpuAll: ["On the GPU", "What the GPU driver reports for it."],
  host: ["Working memory (host)", "Memory of its processes in system RAM, without file cache."],
};

const kvLabel = "KV cache setting (unmeasured)";
const kvSetting = (workload) =>
  workload && !isStarting(workload.state) ? workload.memory?.kv_cache_bytes : null;

export function memoryParts(workload) {
  const { gpu_bytes: gpu, host_bytes: host } = workload?.memory ?? {};
  if (gpu == null || host == null) return null;
  return [["gpuAll", gpu], ["host", host]]
    .filter(([, bytes]) => bytes > 0)
    .map(([part, bytes]) => ({ part, label: PARTS[part][0], about: PARTS[part][1], bytes }));
}

function workloadSegments(pool, workload) {
  const measured = pool.domains.filter((domain) => workload.usage[domain] != null);
  if (!measured.length) return null;
  const swapped = pool.kind === "vram" ? 0 : (workload.memory?.swapped_bytes ?? 0);
  const whole = measured.reduce((sum, domain) => sum + workload.usage[domain], 0);
  const used = Math.max(0, whole - swapped);
  const gpu = pool.domains.filter((domain) => domain !== "host");
  const everyGpu = Object.keys(workload.charges).filter((domain) => domain !== "host");
  const wholeGpu = everyGpu.every((domain) => gpu.includes(domain));
  let parts = memoryParts(workload);
  if (parts) {
    parts = parts.filter(({ part }) =>
      part === "host" ? pool.domains.includes("host") : gpu.length > 0 && wholeGpu,
    );
    const sum = parts.reduce((total, { bytes }) => total + bytes, 0);
    if (Math.abs(sum - used) > Math.max(64 * MIB, used * 0.02)) parts = null;
  }
  const all = {
    part: "all",
    label: "Measured",
    about: "Measured memory of this workload.",
    bytes: used,
  };
  return { used, segments: parts?.length ? parts : [all] };
}

function swappedDebt(pool, status, { loading }) {
  if (pool.kind === "vram") return 0;
  return status.workloads
    .filter((each) => loading || !isStarting(each.state))
    .filter((each) => Object.keys(each.charges).every((domain) => pool.domains.includes(domain)))
    .reduce(
      (sum, each) => sum + Math.min(each.outstanding_bytes ?? 0, each.memory?.swapped_bytes ?? 0),
      0,
    );
}

export function breakdown(pool, status, profiles) {
  const { capacity_bytes: size, observed_available_bytes: observed } = pool;
  if (observed == null || size == null || !size) return null;
  const promisedNet = pool.debt_bytes - pool.release_credit_bytes;
  const available = Math.min(size, observed + Math.max(0, -promisedNet));
  const used = size - available;
  const group = (key, kind, name, segments, more = {}) => ({
    key,
    kind,
    name,
    segments,
    bytes: segments.reduce((sum, each) => sum + each.bytes, 0),
    ...more,
  });
  const starting = startingIn(pool, status);
  let detailed = pool.other_used_bytes != null;
  const running = [];
  const loading = [];
  const reserved = [];
  if (detailed) {
    for (const workload of status.workloads) {
      const found = workloadSegments(pool, workload);
      if (!found) continue;
      const list = isStarting(workload.state) ? loading : running;
      list.push(
        group(
          `w:${workload.workload_id}`,
          "workload",
          workload.spec_name,
          found.segments.map((each) => ({ ...each, key: each.part, tone: "w" })),
          { hue: hueOf(workload.spec_name, profiles), workload },
        ),
      );
    }
    for (const found of status.reservations) {
      if (found.pool !== pool.pool || !found.usage_bytes) continue;
      const name = found.label || holder(found.owner).name;
      reserved.push(
        group(
          `r:${found.reservation_id}`,
          "reservation",
          name,
          [
            {
              key: "used",
              tone: "held",
              label: "Reservation in use",
              about: "In use by the program that this reservation is for.",
              bytes: found.usage_bytes,
            },
          ],
          { reservation: found },
        ),
      );
    }
    const known = [...running, ...loading, ...reserved].reduce((sum, each) => sum + each.bytes, 0);
    detailed = known <= used + size * 0.01;
  }
  let left = used;
  const take = (bytes) => {
    const taken = Math.min(left, Math.max(0, bytes));
    left -= taken;
    return taken;
  };
  const clip = (groups) =>
    groups.map((each) => {
      const segments = each.segments.map((part) => ({
        ...part,
        bytes: take(part.bytes),
        full: part.bytes,
      }));
      return group(each.key, each.kind, each.name, segments, {
        hue: each.hue,
        workload: each.workload,
      });
    });
  let taken;
  if (detailed) {
    const first = [...clip(running), ...clip(reserved)];
    const later = clip(loading);
    const other = take(left);
    const system = group("other", "other", "Unattributed", [
      {
        key: "other",
        tone: "other",
        label: "System and unattributed usage",
        about: "Memory in use outside measured workloads and reservations. This can include the OS, other apps and containers outside a launcher’s scope.",
        bytes: other,
      },
    ]);
    taken = [...first, system, ...later];
  } else {
    taken = [
      group("used", "used", "In use", [
        {
          key: "used",
          tone: "used",
          label: "In use",
          about: "Everything that is taken right now.",
          bytes: used,
        },
      ]),
    ];
  }
  let free = available;
  const cut = (key, label, about, bytes) => {
    const full = Math.max(0, bytes);
    const part = Math.min(free, full);
    free -= part;
    return { key, tone: key, label, about, bytes: part, full };
  };
  const names = starting.map((each) => each.spec_name).join(", ") || "A workload";
  const promised = Math.max(0, promisedNet);
  const arriving = Math.min(promised, pool.settling_bytes ?? 0);
  const swapped = Math.min(promised - arriving, swappedDebt(pool, status, { loading: false }));
  const held = pool.reservation_debt_bytes ?? pool.reserved_bytes ?? 0;
  const inside = [
    cut(
      "loading",
      `Still to load: ${names}`,
      `${names} is still loading. This part moves to the left as it arrives.`,
      arriving,
    ),
    cut(
      "promised",
      "Promised to workloads",
      swapped
        ? `Declared by running workloads and not in memory now. It stays theirs: ${gib(swapped)} of it is in swap and comes back as soon as it is used.`
        : "Declared by running workloads and not used yet. It stays theirs.",
      promised - arriving,
    ),
    cut(
      "held",
      "Held by reservations",
      "Reserved bytes still held after subtracting verified usage. Unmeasured reservations count in full.",
      held,
    ),
    cut(
      "floor",
      "Safety floor",
      "Kept empty so that the machine does not run out of memory.",
      pool.floor_bytes,
    ),
    cut(
      "room",
      "Room for new work",
      "A new workload up to this size starts without stopping anything.",
      free,
    ),
  ];
  const freeGroup = group("free", "free", "Free now", inside);
  const short = Math.max(0, -(pool.headroom_bytes ?? 0));
  const calm = levelOf(pool, status) === "settling";
  const still = starting.length
    ? "More than is free while the model loads. The figures settle when it is ready."
    : "The last reading was incomplete. The figures settle with the next one.";
  const groups = [...taken, freeGroup];
  if (short > 0) {
    groups.push(
      group("short", "short", calm ? "Not yet" : "Short", [
        {
          key: "short",
          tone: calm ? "still" : "short",
          label: calm ? "Still needed, not free yet" : "Promised beyond what is free",
          about: calm ? still : "Promised beyond what is free. It is not there.",
          bytes: short,
        },
      ]),
    );
  }
  return {
    size,
    used,
    available,
    observed,
    detailed,
    short,
    calm,
    promised: promised - arriving,
    arriving,
    swapped: Math.min(promised, swappedDebt(pool, status, { loading: true })),
    held,
    floor: pool.floor_bytes,
    room: pool.admissible_bytes,
    cache: pool.cache_bytes == null ? null : Math.min(available, pool.cache_bytes),
    groups: groups.filter((each) => each.segments.some((part) => sizeOf(part) > 0)),
  };
}

let picked = null;

export function pick(event) {
  if (event.type === "pointerleave" && event.pointerType === "touch") return false;
  const over = event.type === "focusout" ? event.relatedTarget : event.target;
  const next =
    event.type === "pointerleave" ? null : (over?.closest("[data-seg]")?.dataset.seg ?? null);
  if (next === picked) return false;
  picked = next;
  return true;
}

export const unpick = () => {
  picked = null;
};

const flex = (bytes) => bytes / MIB;

const sizeOf = (segment) => segment.full ?? segment.bytes;

const DOWN = new Set(["room", "free", "freenow"]);
const amount = (tone, bytes) => (DOWN.has(tone) ? gibAvailable : gib)(bytes);

const matches = (id) => picked != null && (id === picked || id.startsWith(`${picked}/`));

function segmentName(group, segment) {
  return group.kind === "workload" || group.kind === "reservation"
    ? `${group.name}: ${segment.label}`
    : segment.label;
}

function segmentButton(pool, group, segment) {
  const id = `${pool}/${group.key}/${segment.key}`;
  const name = segmentName(group, segment);
  return h(
    "button",
    {
      type: "button",
      class: "mem-seg",
      "data-key": segment.key,
      "data-seg": id,
      "data-tone": segment.tone,
      "data-hue": group.hue ?? null,
      "data-part": segment.part ?? null,
      "data-share": flex(segment.bytes),
      "data-lit": matches(id) ? "true" : null,
      "aria-label": `${name}, ${amount(segment.tone, sizeOf(segment))}. ${segment.about}`,
    },
    h(
      "span",
      { class: "mem-in", "aria-hidden": "true" },
      amount(segment.tone, sizeOf(segment)).split(" ")[0],
    ),
  );
}

function bar(pool, found) {
  const picking =
    (found.cache && matches(`${pool}/cache`)) ||
    found.groups.some((group) =>
      group.segments.some((part) => part.bytes > 0 && matches(`${pool}/${group.key}/${part.key}`)),
    );
  return h(
    "div",
    { class: "mem-plot", "data-key": "plot" },
    h(
      "div",
      {
        class: "mem-bar",
        "data-key": "bar",
        role: "group",
        "aria-label": `Memory of ${pool}, ${gib(found.size)} in all`,
        "data-picking": picking ? "true" : null,
      },
      found.groups
        .filter((group) => group.bytes > 0)
        .map((group) =>
          h(
            "div",
            {
              class: "mem-group",
              "data-key": group.key,
              "data-kind": group.kind,
              "data-hue": group.hue ?? null,
              "data-starting": group.workload && isStarting(group.workload.state) ? "true" : null,
              "data-share": flex(group.bytes),
            },
            h("span", { class: "mem-name", "data-key": "name", "aria-hidden": "true" }, group.name),
            h(
              "div",
              { class: "mem-segs", "data-key": "segs" },
              group.segments
                .filter(({ bytes }) => bytes > 0)
                .map((segment) => segmentButton(pool, group, segment)),
              group.kind === "free" && found.cache
                ? h("button", {
                    type: "button",
                    class: "mem-cache",
                    "data-key": "cache",
                    "data-seg": `${pool}/cache`,
                    "data-wide": Math.min(100, (100 * found.cache) / group.bytes),
                    "data-lit": matches(`${pool}/cache`) ? "true" : null,
                    "aria-label": `File cache, ${gib(found.cache)} of the free memory. ${CACHE}`,
                  })
                : null,
            ),
          ),
        ),
    ),
    h(
      "div",
      { class: "mem-spans", "data-key": "spans", "aria-hidden": "true" },
      [
        ["used", "In use", found.used],
        ["free", "Free", found.available],
        ["short", found.calm ? "Not yet" : "Short", found.short],
      ]
        .filter(([, , bytes]) => bytes > 0)
        .map(([key, label, bytes]) =>
          h(
            "div",
            {
              "data-key": key,
              "data-span": key === "short" && found.calm ? "still" : key,
              "data-share": flex(bytes),
            },
            h("span", null, `${label} ${amount(key, bytes)}`),
          ),
        ),
    ),
  );
}

const CACHE =
  "Files kept in memory to read them faster. The system gives this back when needed, so it already counts as free.";

const term = (tone, label, bytes, sign = null) => [
  sign ? h("span", { class: "sign", "data-key": `sign:${tone}` }, sign) : null,
  h(
    "span",
    { class: "term", "data-key": `term:${tone}`, "data-tone": tone },
    h("strong", null, amount(tone, bytes)),
    h("span", null, label),
  ),
];

function equation(found) {
  return h(
    "div",
    { class: "mem-sum", "data-key": "sum" },
    term("freenow", "free", found.available),
    found.arriving > 0 ? term("loading", "still to load", found.arriving, "−") : null,
    found.promised > 0 ? term("promised", "promised", found.promised, "−") : null,
    found.held > 0 ? term("held", "outstanding", found.held, "−") : null,
    term("floor", "safety floor", found.floor, "−"),
    found.room == null
      ? null
      : found.room < 0
        ? term(found.calm ? "still" : "short", "too little", -found.room, "=")
        : term("room", "for new work", found.room, "="),
  );
}

function explanation(pool, found) {
  let body = null;
  if (picked === `${pool}/cache` && found.cache) {
    body = ["File cache (inside free)", found.cache, CACHE, "cache", null];
  } else if (picked) {
    for (const group of found.groups) {
      const prefix = `${pool}/${group.key}`;
      const segment = group.segments.find((each) => picked === `${prefix}/${each.key}`);
      if (segment) {
        const full = sizeOf(segment);
        body = [segmentName(group, segment), full, segment.about, segment.tone, group.hue];
      } else if (picked === prefix) {
        const about = group.segments.map((each) => `${each.label} ${gib(each.bytes)}`).join(" · ");
        body = [group.name, group.bytes, about, group.segments[0].tone, group.hue];
      }
    }
  }
  return h(
    "div",
    { class: "mem-explain", "data-key": "explain" },
    body
      ? h(
          "p",
          { "data-key": "picked", class: "mem-picked" },
          h("span", { class: "swatch", "data-tone": body[3], "data-hue": body[4] ?? null }),
          h("strong", null, body[0]),
          h("span", { class: "num" }, amount(body[3], body[1])),
          h("span", { class: "soft" }, body[2]),
        )
      : equation(found),
  );
}

function legend(pool, found, reservations) {
  const row = (id, tone, hue, name, bytes, parts = null, notes = []) =>
    h(
      "tr",
      {
        "data-key": id,
        "data-seg": `${pool}/${id}`,
        "data-lit": matches(`${pool}/${id}`) ? "true" : null,
        role: "row",
      },
      h(
        "th",
        { scope: "row", role: "rowheader" },
        h("span", { class: "swatch", "data-tone": tone, "data-hue": hue ?? null }),
        h("button", { type: "button", class: "mem-open", title: "Show details" }, name),
      ),
      h("td", { class: "num", role: "cell" }, bytes == null ? "Unknown" : amount(tone, bytes)),
      h(
        "td",
        { role: "cell", class: "mem-parts" },
        parts?.map((each) =>
          h(
            "span",
            { "data-key": each.key },
            h("i", { "data-hue": hue, "data-part": each.part }),
            `${each.label} ${gib(sizeOf(each))}`,
          ),
        ),
        notes.map((note) => h("span", null, note)),
      ),
    );
  const rows = found.groups.flatMap((group) => {
    if (group.kind === "free") {
      return group.segments
        .filter((each) => sizeOf(each) > 0)
        .map((each) => row(`free/${each.key}`, each.tone, null, each.label, sizeOf(each)));
    }
    const [first] = group.segments;
    if (group.kind === "reservation") return [];
    const named = group.kind === "workload";
    const name = named ? group.name : first.label;
    const bytes = group.segments.reduce((sum, each) => sum + sizeOf(each), 0);
    const parts =
      group.kind === "workload" && first.part !== "all"
        ? group.segments.filter(({ bytes }) => bytes > 0)
        : null;
    const kv = parts?.some((part) => part.part === "gpuAll") ? kvSetting(group.workload) : null;
    const swapped = group.workload?.memory?.swapped_bytes;
    const notes = [
      kv == null ? null : `${kvLabel} ${gib(kv)}`,
      swapped ? `In swap ${gib(swapped)}` : null,
    ].filter(Boolean);
    return [row(group.key, first.tone, group.hue, name, bytes, parts, notes)];
  });
  for (const entry of reservations) {
    if (entry.pool !== pool) continue;
    const measured = entry.usage_bytes == null ? "unknown" : gib(entry.usage_bytes);
    const debt = entry.debt_bytes == null ? "unknown" : gib(entry.debt_bytes);
    rows.push(
      row(
        `r:${entry.reservation_id}`,
        "held",
        null,
        entry.label || holder(entry.owner).name,
        entry.usage_bytes,
        null,
        [`Reserved ${gib(entry.bytes)}`, `Measured ${measured}`, `Outstanding ${debt}`],
      ),
    );
  }
  if (found.cache) {
    rows.push(row("cache", "cache", null, "File cache, part of free", found.cache));
  }
  return h(
    "table",
    { class: "mem-legend", "data-key": "legend", role: "table" },
    h("caption", { class: "sr" }, `What takes the memory of ${pool}`),
    h(
      "thead",
      { class: "sr" },
      h(
        "tr",
        { role: "row" },
        ["Part", "Size", "Made of"].map((name) =>
          h("th", { scope: "col", role: "columnheader" }, name),
        ),
      ),
    ),
    h("tbody", { "data-key": "rows" }, rows),
  );
}

function big(key, label, bytes, note) {
  const [value, unit] = (bytes == null ? "unknown" : gibAvailable(bytes)).split(" ");
  return h(
    "div",
    { class: "mem-head", "data-key": key },
    h("dt", null, label),
    h("dd", null, h("strong", null, value), unit ? h("span", { class: "unit" }, unit) : null),
    note ? h("dd", { class: "mem-note" }, note) : null,
  );
}

const MOVING = 0.1 * MIB;

const movement = ({ in_bytes_per_s: back, out_bytes_per_s: out }) => {
  if (back == null || out == null) return "speed not measured yet";
  if (Math.max(back, out) < MOVING) return "not moving";
  return `${(out / MIB).toFixed(1)} MiB/s out, ${(back / MIB).toFixed(1)} back`;
};

function tightest(psi) {
  return [
    { value: psi?.some_avg10, limit: psi?.some_limit, who: "waiting" },
    { value: psi?.full_avg10, limit: psi?.full_limit, who: "with everything waiting" },
  ]
    .filter(({ value, limit }) => value != null && limit)
    .map((part) => ({ ...part, share: part.value / part.limit }))
    .reduce((most, part) => (most && most.share >= part.share ? most : part), null);
}

export const strain = (psi) => tightest(psi)?.share ?? null;

export const STRAINED = 0.2;

function gauge(key, label, value, share, tone, note) {
  return h(
    "div",
    { class: "mem-head aside mem-strain", "data-key": key, "data-tone": tone },
    h("dt", null, label),
    h("dd", null, value),
    share == null
      ? null
      : h(
          "dd",
          { class: "mem-gauge", "aria-hidden": "true" },
          h("span", { "data-key": "fill", "data-wide": Math.min(100, 100 * share) }),
        ),
    h("dd", { class: "mem-note" }, note),
  );
}

function strains(pool, { psi }) {
  if (pool.kind === "vram") return [];
  const { swap } = pool;
  const found = [];
  if (swap) {
    const moving = Math.max(swap.in_bytes_per_s ?? 0, swap.out_bytes_per_s ?? 0) >= MOVING;
    const share = swap.total_bytes ? swap.used_bytes / swap.total_bytes : 0;
    const tone = moving ? "warning" : "calm";
    found.push(gauge("swap", "Swap in use", gib(swap.used_bytes), share, tone, movement(swap)));
  }
  const most = tightest(psi);
  if (most) {
    const { share, limit, who } = most;
    const tone = share >= 1 ? "critical" : share >= STRAINED ? "warning" : "calm";
    const value = `${most.value.toFixed(1)}%`;
    const note = `of the time ${who}. Starts stop at ${limit}%`;
    found.push(gauge("pressure", "Memory pressure", value, share, tone, note));
  }
  if (psi?.level) {
    const tone = { normal: "calm", warning: "warning" }[psi.level] ?? "critical";
    const free = psi.available_percent;
    const known = free != null;
    const note = known ? `the system counts ${free}% as available` : "as the system reports it";
    const share = known ? 1 - free / 100 : null;
    found.push(gauge("pressure", "Memory pressure", psi.level, share, tone, note));
  }
  return found;
}

function heads(pool, status, found, level) {
  const room = pool.admissible_bytes;
  const short = room != null && room < 0;
  const waiting = startingIn(pool, status).length
    ? "until the start is done"
    : "until the next full reading";
  const missing = level === "settling" ? waiting : `${gib(-room)} short of the safety floor`;
  return h(
    "dl",
    { class: "mem-heads", "data-key": "heads" },
    big(
      "free",
      "Free now",
      pool.observed_available_bytes,
      pool.capacity_bytes == null ? null : `of ${gib(pool.capacity_bytes)}`,
    ),
    big(
      "room",
      "Room for new work",
      room == null ? null : Math.max(0, room),
      short ? missing : "without stopping anything",
    ),
    found?.cache
      ? h(
          "div",
          { class: "mem-head aside", "data-key": "cache" },
          h("dt", null, "File cache"),
          h("dd", null, gib(found.cache)),
          h("dd", { class: "mem-note" }, "given back when needed"),
        )
      : null,
    strains(pool, status),
  );
}

function why(pool, status, level, found) {
  if (level === "over" && found?.short) {
    const promised = found.promised + found.arriving;
    const facts = [
      promised
        ? `${gib(promised)} is promised to workloads${found.swapped ? ` (${gib(found.swapped)} of it is in swap)` : ""}`
        : null,
      found.held ? `${gib(found.held)} is held by reservations` : null,
    ]
      .filter(Boolean)
      .join(" and ");
    const other = pool.other_used_bytes;
    return `${facts || "More is promised than is free"}, but only ${gibAvailable(found.available)} is free.${
      other ? ` ${gib(other)} is unattributed.` : ""
    }`;
  }
  if (level === "over") return "More memory is promised than there is free.";
  if (level === "low") return "Little room is left. A large start would stop something first.";
  if (level === "settling" && !startingIn(pool, status).length) {
    return "The last reading was incomplete. The figures settle with the next one.";
  }
  return null;
}

function banner(pool, status, level, found, later) {
  const starting = startingIn(pool, status);
  const tight = ["low", "over", "settling"].includes(level);
  if (!tight && !starting.length) return null;
  const text = why(pool, status, level, found);
  return h(
    "div",
    { class: "mem-banner", "data-key": "banner", "data-level": level },
    starting.map((workload) => {
      const info = progress(workload, later);
      return h(
        "div",
        { class: "mem-loading", "data-key": workload.workload_id },
        startRing(info, workload.spec_name),
        h(
          "p",
          null,
          h("strong", null, `${workload.spec_name} is loading`),
          h("span", { class: "soft" }, startText(info)),
        ),
      );
    }),
    text ? h("p", { "data-key": "why" }, text) : null,
    tight
      ? h(
          "button",
          {
            type: "button",
            class: level === "settling" ? "" : "primary",
            "data-key": "advise",
            "data-advise": pool.pool,
          },
          icon("optimise"),
          h("span", null, level === "settling" ? "What can I do?" : "Optimise"),
        )
      : null,
  );
}

const figure = (label, bytes, hint, format = gib) =>
  h(
    "div",
    { "data-key": label, title: hint },
    h("dt", null, label),
    h("dd", { class: bytes < 0 ? "negative" : null }, format(bytes)),
  );

function technical(pool) {
  return h(
    "details",
    { class: "mem-tech", "data-key": "tech" },
    h("summary", null, "Technical figures"),
    h(
      "dl",
      { class: "figures" },
      figure("Total", pool.capacity_bytes, "Physical size"),
      figure(
        "Observed headroom",
        pool.observed_headroom_bytes,
        "Before reservations",
        gibAvailable,
      ),
      figure(
        "Reservation debt",
        pool.reservation_debt_bytes,
        "Amount still held after deducting verified usage",
      ),
      figure("Admission bound", pool.admissible_bytes, "Largest start that fits now", gibAvailable),
      figure("Safety floor", pool.floor_bytes, "Never given to a workload"),
    ),
  );
}

export function poolCard(pool, status, profiles, { title, age, old, later, chart }) {
  const level = levelOf(pool, status);
  const found = breakdown(pool, status, profiles);
  return h(
    "article",
    { class: "pool", "data-key": pool.pool, "data-level": level },
    h(
      "div",
      { class: "pool-head", "data-key": "head" },
      h("h3", null, title),
      h("span", { class: "soft" }, POOL_KINDS[pool.kind] ?? pool.kind),
      h("span", { class: "state", "data-state": level }, LEVELS[level]),
      h(
        "span",
        { class: old ? "age old" : "age soft" },
        age == null ? "Not measured yet" : `Measured ${duration(age)} ago`,
        old && age != null ? " (out of date)" : "",
      ),
    ),
    heads(pool, status, found, level),
    banner(pool, status, level, found, later),
    found && bar(pool.pool, found),
    found && explanation(pool.pool, found),
    found && legend(pool.pool, found, status.reservations),
    chart,
    technical(pool),
  );
}

export function miniPool(pool, status, profiles) {
  const level = levelOf(pool, status);
  const found = breakdown(pool, status, profiles);
  const room = pool.admissible_bytes;
  return h(
    "div",
    { class: "mini", "data-key": pool.pool, "data-level": level },
    h(
      "p",
      null,
      h("strong", null, pool.pool),
      h(
        "span",
        { class: "num" },
        room == null ? "Room not measured" : `${gibAvailable(Math.max(0, room))} for new work`,
      ),
      h("span", { class: "state", "data-state": level }, LEVELS[level]),
    ),
    found &&
      h(
        "div",
        {
          class: "mini-bar",
          role: "img",
          "aria-label": `${pool.pool}: ${gib(found.used)} in use, ${gib(found.available)} free`,
        },
        found.groups.flatMap((group) =>
          group.segments
            .filter(({ bytes }) => bytes > 0)
            .map((segment) =>
              h("i", {
                "data-key": `${group.key}/${segment.key}`,
                "data-tone": segment.tone,
                "data-hue": group.hue ?? null,
                "data-part": segment.part ?? null,
                "data-share": flex(segment.bytes),
              }),
            ),
        ),
      ),
  );
}

export function splitBar(workload, charge, hue) {
  const parts = memoryParts(workload);
  if (!parts) return null;
  const used = parts.reduce((sum, each) => sum + each.bytes, 0);
  const spare = Math.max(0, charge - used);
  const kv = kvSetting(workload);
  return h(
    "div",
    { class: "split", "data-key": "split" },
    h(
      "div",
      {
        class: "split-bar",
        role: "img",
        "aria-label": [
          ...parts.map((each) => `${each.label} ${gib(each.bytes)}`),
          `declared ${gib(charge)}`,
        ].join(", "),
      },
      parts.map((each) =>
        h("i", {
          "data-key": each.part,
          "data-tone": "w",
          "data-hue": hue,
          "data-part": each.part,
          "data-share": flex(each.bytes),
          title: `${each.label}: ${gib(each.bytes)}`,
        }),
      ),
      spare
        ? h("i", { "data-key": "spare", "data-tone": "spare", "data-share": flex(spare) })
        : null,
    ),
    h(
      "ul",
      { class: "split-key" },
      parts.map((each) =>
        h(
          "li",
          { "data-key": each.part, title: each.about },
          h("i", { "data-tone": "w", "data-hue": hue, "data-part": each.part }),
          h("span", { class: "soft" }, SHORT[each.part]),
          h("span", { class: "num" }, gib(each.bytes)),
        ),
      ),
      kv == null
        ? null
        : h(
            "li",
            { "data-key": "kv-setting" },
            h("span", { class: "soft" }, kvLabel),
            h("span", { class: "num" }, gib(kv)),
          ),
      h(
        "li",
        { class: "declared", "data-key": "declared" },
        h("i", { "data-tone": "spare" }),
        h("span", { class: "soft" }, "Declared"),
        h("span", { class: "num" }, gib(charge)),
      ),
    ),
  );
}

const SHORT = {
  gpuAll: "GPU",
  host: "Host",
};
