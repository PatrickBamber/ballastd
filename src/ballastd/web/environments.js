import { ring } from "./charts.js";
import { duration, gib, gibAvailable, h, patch } from "./dom.js";

export function label(environments, id) {
  const entry = environments.find((item) => item.id === id);
  if (!entry) return id;
  const duplicate = environments.some((item) => item.id !== id && item.name === entry.name);
  return duplicate ? `${entry.name} · ${id.slice(0, 8)}` : entry.name;
}

function poolRow({ pool, headroom_bytes: free, capacity_bytes: capacity }) {
  const measured = free != null && capacity > 0;
  const share = measured ? free / capacity : null;
  return h(
    "div",
    { class: "fleet-pool", "data-key": pool },
    measured && ring(share, {
      measured,
      title: `${pool} headroom as a share of capacity`,
      text: `${Math.floor(share * 100)}%`,
    }),
    h("div", null,
      h("strong", null, measured ? gibAvailable(free) : "Not measured"),
      h("p", { class: "soft" }, `${pool} · headroom`),
      capacity != null && h("p", { class: "soft" }, `${gib(capacity)} total`),
    ),
  );
}

function list(title, entries) {
  return h("div", { class: "fleet-list" },
    h("h3", null, title, h("span", { class: "pill quiet" }, String(entries.length))),
    entries.length ? h("ul", null, entries) : h("p", { class: "soft" }, "None"),
  );
}

function row({ id, access }, name, snapshot) {
  const { status, failed, receivedAt } = snapshot ?? {};
  const old = failed || status?.sweep_stale || status?.last_sweep_error != null;
  const health = old ? "warning" : status ? "live" : "connecting";
  const age = status ? duration((performance.now() - receivedAt) / 1000) : null;
  return h("article", { class: "fleet-row", "data-key": id, "data-health": health },
    h("header", null,
      h("h2", null, name),
      h("p", { class: "fleet-state" }, failed ? "Offline" : old ? "Stale" : status ? "Online" : "Connecting"),
      h("p", { class: "soft" }, access === "read" ? "Read only" : "Full control"),
      h("p", { class: "soft" }, age ? `Updated ${age} ago` : "No reading yet"),
    ),
    status ? h("div", { class: "fleet-pools" }, status.pools.map(poolRow)) :
      h("p", { class: "soft fleet-wait" }, failed ? "No data available. Check the link on this machine." : "Reading memory and workloads…"),
    status && list("Workloads", status.workloads.map((item) =>
      h("li", { "data-key": item.workload_id, title: item.workload_id },
        h("strong", null, item.spec_name), h("span", { class: "soft" }, item.state)))),
    status && list("Reservations", status.reservations.map((item) =>
      h("li", { "data-key": item.reservation_id },
        h("span", null, item.label || item.owner), h("span", { class: "soft" }, gib(item.bytes))))),
    h("button", { type: "button", "data-environment": id, "aria-label": `Open ${name}` }, "Open →"),
  );
}

export function navigation(tabs, fleet, environments, selected, snapshots) {
  const all = selected === "all";
  tabs.hidden = environments.length < 2;
  fleet.hidden = !all;
  const choices = [{ id: "all", name: "All" }, ...environments];
  patch(tabs, tabs.hidden ? [] : choices.map(({ id, name }) =>
    h("button", {
      type: "button",
      "data-key": id,
      "data-environment": id,
      "aria-pressed": String(id === selected),
    }, id === "all" ? name : label(environments, id))),
  );
  patch(fleet, all ? environments.map((item) =>
    row(item, label(environments, item.id), snapshots.get(item.id))) : []);
}

export function choose(dialog, options, name, environments, candidates) {
  document.getElementById("placement-title").textContent = `Where should ${name} run?`;
  options.replaceChildren(...candidates.map((plan, index) =>
    h("button", { type: "button", "data-choice": String(index) },
      h("strong", null, label(environments, plan.environment)),
      index === 0 && h("span", { class: "pill" }, "Recommended"),
      h("span", null, `${plan.reuse ? "Use running" : "Start"} ${plan.workload}`),
      plan.limiting_pool != null && h("span", { class: "soft" },
        `${plan.limiting_pool} · ${gibAvailable(plan.headroom_bytes)} headroom after launch`),
      h("span", { class: plan.victims.length ? "negative" : "soft" },
        plan.victims.length ? `Stops ${plan.victims.join(", ")}` : "No evictions"),
    )));
  dialog.returnValue = "";
  dialog.showModal();
  return new Promise((resolve) => {
    dialog.addEventListener("close", () => resolve(candidates[dialog.returnValue]), { once: true });
  });
}
