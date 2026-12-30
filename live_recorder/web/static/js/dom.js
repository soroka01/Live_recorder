// Small DOM helpers: no page state in here.
import { t } from "./i18n.js";

export const $ = (id) => document.getElementById(id);
export const enc = encodeURIComponent;
export const pad = (n) => String(n).padStart(2, "0");

export function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === "class") el.className = v;
    else if (k === "text") el.textContent = v;
    else if (k === "style") Object.assign(el.style, v); // property by property: a style attribute would be blocked by the page policy
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (v !== false && v != null) el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children) if (c != null) el.append(c);
  return el;
}

/** The small label of the site of a room ("Bigo", "Tango"), next to its id, coloured by site (`site-<key>`); null for a state without
 *  the field (a page that is older than the program is reloaded by itself). */
export function siteBadge(r) {
  if (!r.site) return null;
  const name = r.site_label || r.site;
  return h("span", { class: `site-badge site-${r.site.replace(/[^a-z0-9_-]/gi, "")}`, text: name, title: t("Site: {name}", { name }) });
}

/** The first character of a name, upper case, for the picture-less tile ("" for an empty name). A whole character: the first UTF-16
 *  unit of an emoji or of a rare letter is half of a pair and would be drawn as a broken symbol. */
export function initialOf(text) {
  const first = [...String(text).trim()][0];
  return first ? first.toUpperCase() : "";
}

const drawn = new WeakMap(); // parent -> how its children read when setChildren last wrote them

/** `replaceChildren`, but only when the new children read differently from the ones written last time: a poll that finds nothing
 *  new leaves the node alone (a tooltip that is showing, a selection the user is making and a focus survive). */
export function setChildren(parent, nodes) {
  const sig = nodes.map((node) => (node.nodeType === 1 ? node.outerHTML : String(node.textContent))).join("");
  if (drawn.get(parent) === sig) return;
  drawn.set(parent, sig);
  parent.replaceChildren(...nodes);
}

/** Writes the text only when it changed: the node is left alone otherwise (a selection or a pressed button survives). */
export function setText(el, text) {
  if (el.textContent !== text) el.textContent = text;
}
