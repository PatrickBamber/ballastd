import { icon, ring } from "./charts.js";
import { act, linkPicture, trouble } from "./machines.js";
import { duration, gib, gibAvailable, h, patch } from "./dom.js";

export function label(environments, id) {
  const entry = environments.find((item) => item.id === id);
  if (!entry) return id;
  const duplicate = environments.some((item) => item.id !== id && item.name === entry.name);
  return duplicate ? `${entry.name} · ${id.slice(0, 8)}` : entry.name;
}

const LOW = 0.1;

function poolRow({ pool, headroom_bytes: left, admissible_bytes: free, capacity_bytes: capacity }) {
  const measured = free != null && capacity > 0;
  const share = measured ? Math.max(0, free / capacity) : null;
  return h(
    "div",
    {
      class: "fleet-pool",
      "data-key": pool,
      "data-low": measured && left / capacity < LOW ? "" : null,
    },
    measured &&
      ring(share, {
        measured,
        title: `Free to admit, as a share of ${pool}`,
        text: `${Math.floor(share * 100)}%`,
      }),
    h(
      "div",
      null,
      h("strong", null, measured ? gibAvailable(free) : "Not measured"),
      measured && h("p", { class: "soft" }, "free to admit"),
      h("p", { class: "soft" }, capacity != null ? `of ${gib(capacity)} ${pool}` : pool),
    ),
  );
}

function list(title, entries) {
  return h(
    "div",
    { class: "fleet-list" },
    h("h3", null, title, h("span", { class: "pill quiet" }, String(entries.length))),
    entries.length ? h("ul", null, entries) : h("p", { class: "soft" }, "None"),
  );
}

const outdated = ({ status, failed } = {}) =>
  Boolean(failed || status?.sweep_stale || status?.last_sweep_error != null);

const signal = (snapshot) =>
  outdated(snapshot) ? "warning" : snapshot?.status ? "live" : "connecting";

const failure = (id, name, reason) => {
  const { title, todo, pair } = trouble(reason, name);
  return h(
    "div",
    { class: "fleet-trouble", "data-key": "trouble" },
    linkPicture("broken"),
    h("p", { class: "todo" }, h("strong", null, title), h("span", null, todo)),
    id !== "local" && pair && act("pair-again", id, "Pair again", { tone: "primary", name }),
    id !== "local" && act("machines", id, "Machine settings", { name }),
  );
};

function row({ id, access }, name, snapshot) {
  const { status, failed, reason, receivedAt } = snapshot ?? {};
  const old = outdated(snapshot);
  const health = signal(snapshot);
  const age = status ? duration((performance.now() - receivedAt) / 1000) : null;
  return h(
    "article",
    { class: "fleet-row", "data-key": id, "data-health": health },
    h(
      "header",
      null,
      h("h2", null, name),
      h(
        "p",
        { class: "fleet-state" },
        failed ? trouble(reason, name).state : old ? "Stale" : status ? "Online" : "Connecting",
      ),
      !old && h("p", { class: "soft" }, access === "read" ? "Read only" : "Full control"),
      h(
        "p",
        { class: "soft" },
        age ? `${old ? "Last seen" : "Updated"} ${age} ago` : "No reading yet",
      ),
    ),
    status
      ? h("div", { class: "fleet-pools" }, status.pools.map(poolRow))
      : failed
        ? failure(id, name, reason)
        : h("p", { class: "soft fleet-wait" }, "Reading memory and workloads…"),
    status &&
      list(
        "Workloads",
        status.workloads.map((item) =>
          h(
            "li",
            { "data-key": item.workload_id, "data-state": item.state, title: item.workload_id },
            h("strong", null, item.spec_name),
            h("span", { class: "soft" }, item.state),
          ),
        ),
      ),
    status &&
      list(
        "Reservations",
        status.reservations.map((item) =>
          h(
            "li",
            { "data-key": item.reservation_id },
            h("span", null, item.label || item.owner),
            h("span", { class: "soft" }, gib(item.bytes)),
          ),
        ),
      ),
    h("button", { type: "button", "data-environment": id, "aria-label": `Open ${name}` }, "Open →"),
    failed && status && failure(id, name, reason),
  );
}

export function readable(status) {
  try {
    row({ id: "" }, "", { status, receivedAt: 0 });
    return Boolean(status);
  } catch {
    return false;
  }
}

export function navigation(tabs, fleet, environments, selected, snapshots, add) {
  const all = selected === "all";
  const linked = environments.length > 1;
  tabs.hidden = !linked && !add;
  fleet.hidden = !all;
  const choices = linked ? [{ id: "all", name: "All" }, ...environments] : environments;
  patch(
    tabs,
    tabs.hidden
      ? []
      : [
          ...choices.map(({ id, name }) =>
            h(
              "button",
              {
                type: "button",
                "data-key": id,
                "data-environment": id,
                "aria-pressed": String(id === selected),
                "data-health": id === "all" ? null : signal(snapshots.get(id)),
                title:
                  id !== "all" && outdated(snapshots.get(id))
                    ? "Does not answer, or its figures are old"
                    : null,
              },
              h("span", null, id === "all" ? name : label(environments, id)),
            ),
          ),
          add &&
            h(
              "button",
              { type: "button", class: "add", "data-key": "add", "data-machine": "add" },
              icon("add"),
              h("span", null, "Add a machine"),
            ),
        ].filter(Boolean),
  );
  patch(
    fleet,
    all
      ? environments.map((item) => row(item, label(environments, item.id), snapshots.get(item.id)))
      : [],
  );
}

function advantage([first, second]) {
  if (!second) return null;
  if (first.reuse !== second.reuse) return "Already running";
  if (first.victims.length < second.victims.length) return "Stops less";
  return first.headroom_bytes > second.headroom_bytes ? "Most room left" : null;
}

function shareLeft(plan, status) {
  const pool = status?.pools.find((found) => found.pool === plan.limiting_pool);
  if (!pool?.capacity_bytes) return null;
  return Math.max(0, Math.min(1, plan.headroom_bytes / pool.capacity_bytes));
}

function tight(plan, status) {
  const share = shareLeft(plan, status);
  return share != null && share < LOW;
}

function room(plan, status) {
  const share = shareLeft(plan, status);
  if (share == null) return null;
  return ring(share, {
    measured: true,
    title: `${plan.limiting_pool} left on this machine`,
    text: `${Math.floor(share * 100)}%`,
  });
}

export function choose(dialog, options, name, environments, candidates, snapshots) {
  const reason = advantage(candidates);
  document.getElementById("placement-title").textContent = `Where should ${name} run?`;
  options.replaceChildren(
    ...candidates.map((plan, index) =>
      h(
        "button",
        {
          type: "button",
          "data-choice": String(index),
          "data-low": tight(plan, snapshots.get(plan.environment)?.status) ? "" : null,
        },
        room(plan, snapshots.get(plan.environment)?.status),
        h("strong", null, label(environments, plan.environment)),
        index === 0 &&
          h("span", { class: "pill" }, reason ? `Recommended · ${reason}` : "Recommended"),
        h("span", null, `${plan.reuse ? "Use running" : "Start"} ${plan.workload}`),
        plan.limiting_pool != null &&
          h(
            "span",
            { class: "soft" },
            `${gibAvailable(plan.headroom_bytes)} of ${plan.limiting_pool} left`,
          ),
        h(
          "span",
          { class: plan.victims.length ? "negative" : "soft" },
          plan.victims.length
            ? `Stops ${plan.victims.join(", ")}`
            : plan.reuse
              ? "Already running, nothing to load"
              : "Nothing has to stop",
        ),
      ),
    ),
  );
  dialog.returnValue = "";
  dialog.showModal();
  return new Promise((resolve) => {
    dialog.addEventListener("close", () => resolve(candidates[dialog.returnValue]), { once: true });
  });
}
