import { icon } from "./charts.js";
import { gib, h } from "./dom.js";

const CONFIG = "~/.config/ballastd/ballastd.toml";

export const EXAMPLE = `[[workloads]]
name = "my-model"
charges = { host = "8GiB" }
[workloads.launch]
argv = ["/path/to/my-server", "--port", "8080"]
`;

const step = (key, state, picture, title, ...body) =>
  h(
    "li",
    { class: "start-step", "data-key": key, "data-state": state },
    h("span", { class: "start-mark", "aria-hidden": "true" }, icon(state === "done" ? "tick" : picture)),
    h(
      "div",
      { class: "start-text" },
      h("h3", null, title, state === "done" && h("span", { class: "tag" }, "Done")),
      ...body,
    ),
  );

const memoryOf = (pools) => {
  const known = pools.filter((pool) => pool.capacity_bytes);
  if (!known.length) return "Its size is not measured yet.";
  return known.map((pool) => `${pool.pool}: ${gib(pool.capacity_bytes)}`).join(" · ");
};

export const isNew = (status, profiles) =>
  profiles.length === 0 &&
  status.workloads.length === 0 &&
  status.leases.length === 0 &&
  status.reservations.length === 0;

export function startView(status, profiles) {
  if (!isNew(status, profiles)) return [];
  const measured = status.pools.some((pool) => pool.capacity_bytes);
  return [
    h(
      "section",
      { class: "first-run", "data-key": "start", "aria-labelledby": "start-title" },
      h(
        "header",
        { class: "start-head" },
        h("h2", { id: "start-title" }, "Welcome to ballastd"),
        h("p", { class: "soft" }, "It keeps AI models from using up the memory of this computer. Tell it what you run, and it starts only what fits."),
        h("button", { type: "button", "data-start": "tour" }, "What does it do?"),
      ),
      h(
        "ol",
        { class: "start-steps" },
        step("running", "done", "start", "ballastd is running", h("p", null, `Version ${status.version}, on this computer.`)),
        step(
          "memory",
          measured ? "done" : "now",
          "layers",
          measured ? "Your memory was found" : "Looking for your memory",
          h("p", null, memoryOf(status.pools)),
        ),
        step(
          "workload",
          "now",
          "add",
          "Add your first model",
          h("p", null, "Put this at the end of ", h("code", null, CONFIG), ", with your own program and size:"),
          h("pre", { tabindex: "0", "aria-label": "Example of a workload" }, h("code", null, EXAMPLE)),
          h(
            "p",
            null,
            "Then run ",
            h("code", null, "ballast service stop"),
            " and ",
            h("code", null, "ballast service start"),
            ".",
          ),
        ),
        step(
          "agent",
          "now",
          "share",
          "Or connect your agent",
          h("p", null, "Your agent then asks for memory before it starts something big. This prints what to paste:"),
          h("pre", { tabindex: "0", "aria-label": "Command for an agent" }, h("code", null, "ballast mcp config --client claude-code")),
          h("p", { class: "soft" }, "Also for codex, cursor and generic."),
        ),
      ),
    ),
  ];
}
