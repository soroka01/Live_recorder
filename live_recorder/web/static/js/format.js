// Numbers, sizes, times and plurals as text (in the language of the page at the moment they are made).
import { pad } from "./dom.js";
import { plural, t } from "./i18n.js";
import { now } from "./store.js";

/** A number with `digits` decimals; the decimal separator is the one of the language (t(".") is "," in Russian). */
const fixed = (value, digits) => value.toFixed(digits).replace(".", t("."));

export function fmtSize(bytes) {
  if (!bytes) return t("{n} MB", { n: 0 });
  if (bytes >= 1e9) return t("{n} GB", { n: (bytes / 1e9).toFixed(1) });
  return bytes >= 1e8 ? t("{n} MB", { n: Math.round(bytes / 1e6) }) : t("{n} MB", { n: (bytes / 1e6).toFixed(1) });
}
export function fmtDur(sec) {
  sec = Math.max(0, Math.floor(sec));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
}
export function fmtClock(epoch) {
  if (!epoch) return "—";
  const d = new Date(epoch * 1000);
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}
export function fmtDateTime(epoch) {
  if (!epoch) return "—";
  const d = new Date(epoch * 1000);
  return `${pad(d.getDate())}.${pad(d.getMonth() + 1)} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
export function fmtAgo(epoch) {
  const d = Math.max(0, now() - epoch);
  if (d < 60) return t("just now");
  if (d < 3600) return t("{n} min ago", { n: Math.floor(d / 60) });
  if (d < 86400) return t("{n} h ago", { n: Math.floor(d / 3600) });
  return t("{n} d ago", { n: Math.floor(d / 86400) });
}
export function fmtUptime(sec) {
  sec = Math.max(0, Math.floor(sec));
  const d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60);
  return d ? t("{d} d {h} h", { d, h }) : h ? t("{h} h {m} min", { h, m }) : t("{m} min", { m });
}
export function fmtPct(value) {
  return value == null ? "—" : (value < 10 ? fixed(value, 1) : String(Math.round(value))) + "%";
}
/** The time that is left as a rough figure ("3 min"); "" for what is not a time or is absurdly long (more than two days). */
export function fmtEta(sec) {
  if (!(sec >= 0) || sec > 172800) return "";
  if (sec < 60) return t("{n} s", { n: Math.max(1, Math.round(sec)) });
  const minutes = Math.round(sec / 60);
  return minutes < 60 ? t("{m} min", { m: minutes })
    : minutes % 60 ? t("{h} h {m} min", { h: Math.floor(minutes / 60), m: minutes % 60 }) : t("{h} h", { h: minutes / 60 });
}
/** Milliseconds: one decimal below ten ("2.4 ms"), whole numbers above. */
export const fmtMs = (ms) => t("{n} ms", { n: ms < 10 ? fixed(ms, 1) : Math.round(ms) });
/** What the «⚠ N» of a room means (the parts of the last 24 hours that were filled for longer than they last). */
export const slowPartsText = (n) =>
  t("{n} {parts} in the last 24 hours {verb} filled for longer than normal — gaps are possible", {
    n, parts: plural(n, "part|parts"), verb: plural(n, "was|were"),
  });
export const roomsWord = (n) => `${n} ${plural(n, "room|rooms")}`;
// Russian wants the genitive after the preposition "u" ("u 1 komnaty", "u 4 komnat"): its own forms, so its own key. (English has two
// forms: the key differs from "room|rooms" by the repeated last form, so English says the same words.)
export const roomsOfWord = (n) => `${n} ${plural(n, "room|rooms|rooms")}`;
