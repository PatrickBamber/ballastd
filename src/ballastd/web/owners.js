import { capitalize, h } from "./dom.js";

const DASHBOARD = "web-ui";

const TOOLS = [
  ["nocaline", "Nocaline", "App"],
  ["claude-code", "Claude Code", "Agent"],
  ["claude", "Claude", "Agent"],
  ["codex", "Codex", "Agent"],
  ["cursor", "Cursor", "Agent"],
  ["chatgpt", "ChatGPT", "Agent"],
  ["mcp", "MCP client", "Agent"],
  ["agent", "Agent", "Agent"],
];

const words = (id) => id.replace(/[-_.:]+/g, " ").trim();
const tidy = (id) => capitalize(words(id));

export const slug = (name) =>
  String(name ?? "")
    .toLowerCase()
    .normalize("NFKD")
    .replace(/\p{M}/gu, "")
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+/, "")
    .slice(0, 56)
    .replace(/-+$/, "");

export function ownerFor(environment, here) {
  const from = environment === "local" ? "" : slug(here);
  return from ? `${DASHBOARD}.${from}` : DASHBOARD;
}

export function holder(owner, { machine = null, known = [] } = {}) {
  const found = (name, where, kind) => ({ id: owner, name, where, kind });
  const on = (name) => (name ? `on ${name}` : null);
  if (owner === DASHBOARD) return found("ballastd dashboard", on(machine), "dashboard");
  if (owner.startsWith(`${DASHBOARD}.`)) {
    const from = owner.slice(DASHBOARD.length + 1);
    const name = known.find((each) => slug(each) === from) ?? tidy(from);
    return found("ballastd dashboard", on(name), "dashboard");
  }
  if (owner === "cli" || owner.startsWith("cli-")) {
    return found("Command line", owner.slice(4) || null, "cli");
  }
  const tool = TOOLS.find(
    ([prefix]) => owner === prefix || [...".-_:"].some((sep) => owner.startsWith(prefix + sep)),
  );
  if (tool) {
    const [prefix, name, kind] = tool;
    return found(name, words(owner.slice(prefix.length)) || null, kind.toLowerCase());
  }
  return found(tidy(owner) || owner, null, "other");
}

export function holderText(owner, context) {
  const { name, where, kind } = holder(owner, context);
  if (!where) return name;
  return kind === "dashboard" ? `${name} ${where}` : `${name} (${where})`;
}

const AVATARS = {
  dashboard: "◫",
  cli: "›_",
  agent: "✳",
  app: "◆",
  other: "●",
};

export const avatar = (kind) =>
  h("span", { class: "avatar", "data-kind": kind, "aria-hidden": "true" }, AVATARS[kind]);

export function chip(owner, context) {
  const who = holder(owner, context);
  return h(
    "span",
    { class: "who", "data-key": `who:${owner}`, title: `Owner id: ${owner}` },
    avatar(who.kind),
    h("strong", null, who.name),
    who.where ? h("span", { class: "soft" }, who.where) : null,
  );
}
