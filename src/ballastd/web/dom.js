const GIB = 2 ** 30;

const SVG = "http://www.w3.org/2000/svg";

function build(element, props, children) {
  for (const [name, value] of Object.entries(props ?? {})) {
    if (value === true) element.setAttribute(name, "");
    else if (value !== false && value != null) element.setAttribute(name, value);
  }
  element.append(...children.flat().filter((child) => child != null && child !== false));
  return element;
}

export const h = (tag, props, ...children) => build(document.createElement(tag), props, children);

export const svg = (tag, props, ...children) =>
  build(document.createElementNS(SVG, tag), props, children);

function sync(current, next) {
  if (current.nodeType === Node.TEXT_NODE) {
    if (current.nodeValue !== next.nodeValue) current.nodeValue = next.nodeValue;
    return;
  }
  for (const { name } of [...current.attributes]) {
    const kept = name === "style" || (name === "open" && current.nodeName === "DETAILS");
    if (!kept && !next.hasAttribute(name)) current.removeAttribute(name);
  }
  for (const { name, value } of next.attributes) {
    if (current.getAttribute(name) !== value) current.setAttribute(name, value);
  }
  patch(current, [...next.childNodes]);
}

export function patch(parent, children) {
  const keyed = new Map();
  for (const child of parent.children) {
    if (child.dataset.key) keyed.set(child.dataset.key, child);
  }
  const wanted = new Set(children.map((child) => child.dataset?.key));
  for (const [key, child] of keyed) {
    if (!wanted.has(key)) child.remove();
  }
  let cursor = parent.firstChild;
  for (const next of children) {
    const key = next.dataset?.key;
    const match = key ? keyed.get(key) : cursor?.dataset?.key ? null : cursor;
    if (match?.nodeName !== next.nodeName) {
      parent.insertBefore(next, cursor);
      continue;
    }
    if (match === cursor) cursor = cursor.nextSibling;
    else parent.insertBefore(match, cursor);
    sync(match, next);
  }
  while (cursor) {
    const after = cursor.nextSibling;
    cursor.remove();
    cursor = after;
  }
}

export function gib(bytes, round = Math.round) {
  if (bytes == null) return "unknown";
  const hundredths = round((bytes * 100) / GIB);
  const text = `${(Math.abs(hundredths) / 100).toFixed(2)} GiB`;
  return hundredths < 0 ? `\u2212${text}` : text;
}

export const gibAvailable = (bytes) => gib(bytes, Math.floor);

export function duration(seconds) {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min ${s % 60} s`;
  return `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min`;
}

export const capitalize = (text) => text.charAt(0).toUpperCase() + text.slice(1);
