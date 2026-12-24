import { icon } from "./charts.js";
import { h, svg } from "./dom.js";

const SEEN_KEY = "ballastd.introduced";
const TOKEN_FILE = "~/.config/ballastd/ballastd.env";

const $ = (id) => document.getElementById(id);

const scene = (name, label, ...children) =>
  svg(
    "svg",
    {
      class: "scene",
      "data-scene": name,
      viewBox: "0 0 360 150",
      role: "img",
      "aria-label": label,
    },
    ...children,
  );

const words = (x, y, text, name = null) => svg("text", { x, y, class: name }, text);

const block = (name, x, y, width, title, note = null) =>
  svg(
    "g",
    { class: `scene-block block-${name}` },
    svg("rect", { x, y, width, height: 44, rx: 6 }),
    words(x + width / 2, y + (note ? 20 : 27), title),
    note && words(x + width / 2, y + 35, note, "scene-note"),
  );

const memory = (y) => [
  svg("rect", { class: "scene-frame", x: 10, y: y - 6, width: 340, height: 56, rx: 9 }),
  svg("path", { class: "scene-limit", d: `M300 ${y - 16}V${y + 60}` }),
];

const budget = () =>
  scene(
    "budget",
    "Chat and speech fit below the limit of the memory. Images would not, so it waits.",
    words(10, 14, "Memory of this computer", "scene-left"),
    words(300, 14, "Limit", "scene-note"),
    ...memory(38),
    block("chat", 16, 38, 130, "Chat", "24 GiB"),
    block("speech", 150, 38, 70, "Speech", "8 GiB"),
    block("images", 120, 102, 130, "Images", "waits, no room"),
  );

const workloads = () =>
  scene(
    "workloads",
    "Speech stops to make room for images. A reservation holds memory for a program of yours.",
    words(10, 14, "You agree first", "scene-left"),
    ...memory(38),
    block("chat", 16, 38, 96, "Chat"),
    block("images", 116, 38, 106, "Images", "starts"),
    block("held", 226, 38, 70, "Reserved", "your render"),
    block("speech", 134, 102, 70, "Speech", "stops"),
  );

const optimise = () =>
  scene(
    "optimise",
    "A model that nobody uses is stopped, and its memory is free again.",
    words(10, 14, "Nobody asked it for 40 minutes", "scene-left"),
    ...memory(38),
    block("chat", 16, 38, 130, "Chat", "in use"),
    svg("rect", { class: "scene-gap", x: 150, y: 38, width: 146, height: 44, rx: 6 }),
    words(223, 65, "20 GiB free again", "scene-good"),
    block("idle", 150, 98, 146, "Writer", "idle"),
  );

const ring = (x, share, name, chosen = false) =>
  svg(
    "g",
    { class: chosen ? "scene-machine chosen" : "scene-machine", transform: `translate(${x} 24)` },
    svg("rect", { width: 104, height: 92, rx: 9 }),
    svg("circle", { class: "scene-track", cx: 52, cy: 36, r: 21, pathLength: 100 }),
    svg("circle", {
      class: "scene-share",
      cx: 52,
      cy: 36,
      r: 21,
      pathLength: 100,
      "stroke-dasharray": `${share} 100`,
      transform: "rotate(-90 52 36)",
    }),
    words(52, 40, `${share}%`),
    words(52, 78, name),
  );

const placement = () =>
  scene(
    "placement",
    "Three linked computers. The one with the most memory left is recommended.",
    ring(10, 22, "Laptop"),
    ring(128, 71, "Desktop", true),
    ring(246, 45, "Studio"),
    words(180, 140, "Recommended: most room left", "scene-good"),
  );

const token = () =>
  scene(
    "token",
    "The tray and the dashboard show the same number. You confirm, and you are signed in.",
    svg("rect", { class: "scene-frame", x: 10, y: 24, width: 130, height: 92, rx: 9 }),
    words(75, 46, "Tray", "scene-note"),
    words(75, 80, "259 763", "scene-number"),
    svg("rect", { class: "scene-frame", x: 220, y: 24, width: 130, height: 92, rx: 9 }),
    words(285, 46, "Dashboard", "scene-note"),
    words(285, 80, "259 763", "scene-number"),
    svg("path", { class: "scene-link", d: "M144 70H216" }),
    svg("path", { class: "scene-tick", d: "M170 70L178 79L192 61" }),
    words(180, 140, "Same number? Then it is you.", "scene-good"),
  );

const text = (...children) => h("p", null, ...children);
const strong = (value) => h("strong", null, value);

const choice = (action, title) =>
  h("button", { type: "button", "data-machine": action }, icon(action), h("span", null, title));

function connect({ links, machines }) {
  if (!links?.enabled) {
    return h(
      "p",
      { class: "soft" },
      "You link computers under Settings, Machines. That is not available on this page.",
    );
  }
  return h(
    "div",
    { class: "tour-connect" },
    machines > 1 && h("p", { class: "soft" }, `${machines} computers are linked already.`),
    h(
      "div",
      { class: "tour-choices" },
      choice("add", "Add a machine"),
      choice("share", "Share this machine"),
    ),
    h(
      "p",
      { class: "soft" },
      "Add shows another computer here. Share lets another dashboard show this one. Both are under Settings, Machines.",
    ),
  );
}

const STEPS = [
  {
    title: "A budget for your memory",
    picture: budget,
    body: () => [
      text(
        "AI models are big, and too many at once stop a computer. ballastd knows how much memory there is and ",
        strong("starts something only if it fits"),
        ".",
      ),
    ],
  },
  {
    title: "Workloads and reservations",
    picture: workloads,
    body: () => [
      text(
        "A ",
        strong("workload"),
        " is a model or service that ballastd starts and stops for you. If there is no room, it shows what would have to stop.",
      ),
      text(
        "A ",
        strong("reservation"),
        " keeps memory free for a program that you start yourself.",
      ),
    ],
  },
  {
    title: "Optimise frees what nobody uses",
    picture: optimise,
    body: () => [
      text(
        "Press ",
        strong("Optimise"),
        " to see which models are idle and how much memory they hold. Nothing stops before you agree.",
      ),
    ],
  },
  {
    title: "All your computers, one dashboard",
    picture: placement,
    body: (about) => [
      text(
        "Link your computers, and ballastd ",
        strong("recommends where to start a model"),
        ". You always choose.",
      ),
      connect(about),
    ],
  },
  {
    title: "Your way in",
    picture: token,
    body: ({ open }) => [
      open
        ? text(
            "No token is set: programs on this computer can use ballastd, other computers cannot. ",
            h("code", null, "ballast service install --create-tokens"),
            " makes one, kept in ",
            h("code", null, TOKEN_FILE),
            ".",
          )
        : text(
            "Choose ",
            strong("Open dashboard"),
            " in the tray, and there is no token to copy. Each computer has its own, in ",
            h("code", null, TOKEN_FILE),
            ".",
          ),
      h("p", { class: "soft" }, "You find this introduction again under Settings."),
    ],
  },
];

export function introduction(about) {
  const dialog = $("tour");
  let step = 0;

  function show(next) {
    step = next;
    const { title, picture, body } = STEPS[step];
    const last = step === STEPS.length - 1;
    $("tour-title").textContent = title;
    $("tour-count").textContent = `${step + 1} of ${STEPS.length}`;
    $("tour-steps").replaceChildren(
      ...STEPS.map((_, index) =>
        h("li", { "data-state": index < step ? "done" : index === step ? "now" : "next" }),
      ),
    );
    $("tour-body").replaceChildren(picture(), h("div", { class: "tour-text" }, ...body(about())));
    $("tour-back").hidden = step === 0;
    $("tour-skip").hidden = last;
    $("tour-next").textContent = last ? "Start using ballastd" : "Next";
  }

  function remember() {
    try {
      const seen = localStorage.getItem(SEEN_KEY) != null;
      localStorage.setItem(SEEN_KEY, "1");
      return seen;
    } catch {
      return true;
    }
  }

  function open() {
    remember();
    show(0);
    if (!dialog.open) dialog.showModal();
    $("tour-next").focus();
  }

  function offer() {
    if (!remember()) open();
  }

  const close = () => dialog.open && dialog.close();
  $("tour-next").addEventListener("click", () =>
    step === STEPS.length - 1 ? close() : show(step + 1),
  );
  $("tour-back").addEventListener("click", () => {
    show(step - 1);
    $("tour-next").focus();
  });
  $("tour-skip").addEventListener("click", close);
  dialog.addEventListener("close", () => $("tour-body").replaceChildren());

  return { open, offer, close };
}
