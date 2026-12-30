// What every module shares: the page state in ONE object (an imported `let` cannot be assigned by its importers), the room
// tiles, the constants of the page and the few pure helpers that read the state.
import { t } from "./i18n.js";

export const TOKEN = document.querySelector('meta[name="token"]').content;

export function load(key, fallback) {
  try { return localStorage.getItem("live." + key) || fallback; } catch { return fallback; }
}
export function save(key, value) {
  try { localStorage.setItem("live." + key, value); } catch { /* private mode: the choice is just not remembered */ }
}

// The label of each kind of a room, written when it is asked for (in the language of the page at that moment).
export const KIND_LABEL = {
  recording: () => t("RECORDING"), closing: () => t("CLOSING"), nostream: () => t("ONLINE · NO HLS"), checking: () => t("CHECKING"),
  offline: () => t("OFFLINE"), finished: () => t("BROADCAST ENDED"), error: () => t("ERROR"), stopped: () => t("STOPPED"),
  off: () => t("SWITCHED OFF"), held: () => t("PAUSED"),
};
export const PRIVATE_LABEL = "PRIVATE"; // a paid Tango show (row.private): on air, not recorded; the label instead of "ONLINE · NO HLS" (the same word in every language)
/** The badge text of a room: its kind's label, or PRIVATE for a paid show. */
export function kindLabel(r) {
  if (r.private) return PRIVATE_LABEL;
  const label = KIND_LABEL[r.kind];
  return (label ? label() : "") || r.status;
}
export const LIVE_KINDS = ["recording", "closing", "nostream"];
export const FILTERS = [ // [id, the label (written when asked for), the rule]
  ["all", () => t("All"), () => true],
  ["recording", () => t("Recording"), (r) => r.kind === "recording" || r.kind === "closing"],
  ["online", () => t("Online"), (r) => LIVE_KINDS.includes(r.kind)],
  ["offline", () => t("Offline"), (r) => ["offline", "finished", "stopped", "checking"].includes(r.kind)],
  ["off", () => t("Switched off"), (r) => r.kind === "off"],
  ["error", () => t("Errors"), (r) => r.kind === "error"],
];
export const MAX_CLIPS = 40; // a safety net: only the tiles on the screen play, which on any normal window is far fewer
export const SITE_ALL = "all"; // the site chip that shows the rooms of every site
const SITE_NAMES = { bigo: "Bigo", tango: "Tango" }; // how the page calls a site before any room of it has told its own label
// The state of a file of the room's folder: [its label (written when it is asked for), the colour class].
export const FILE_STATE = {
  backlog: [() => t("backlog, waiting for your command"), ""], pending: [() => t("waiting to upload"), "warn"], uploading: [() => t("uploading"), "info"],
  uploaded: [() => t("uploaded"), "ok"], uncertain: [() => t("unconfirmed: Telegram may have accepted it"), "warn"],
  failed: [() => t("upload failed"), "bad"],
  skipped_small: [() => t("too small, not uploaded"), ""], skipped_short: [() => t("too short, not uploaded"), ""],
  skipped_large: [() => t("too large for Telegram"), "warn"], skipped_invalid: [() => t("cut off, not uploaded"), ""],
  missing: [() => t("the file disappeared before it was uploaded"), "bad"],
};

export const S = {
  state: null, // the last answer of /api/state
  skew: 0, // server clock minus browser clock, seconds
  filter: load("filter", "all"),
  site: load("site", SITE_ALL), // the site chip: SITE_ALL or the site of the rooms that are shown
  view: load("view", "cards"),
  video: load("video", "1") === "1", // short clips in the tiles of the rooms that are recorded
  favOnly: load("fav", "0") === "1", // only the rooms with a star
  tab: "events",
  query: "",
  failures: 0, // state requests in a row that failed
  detail: null, // key of the room whose panel is open
  playing: null, // { key, name, mode } of the live view that is open
};
export const roomTiles = new Map(); // room key -> the tile record made by tiles.js

export const now = () => Date.now() / 1000 + S.skew;
export const stateRoom = (key) => (S.state ? S.state.rooms.find((r) => r.key === key) : null);
/** Calls fn(room) when the room is still in the state (a click may come after the room is gone). */
export function withRoom(key, fn) {
  const room = stateRoom(key);
  if (room) fn(room);
}
/** The site of a room ("bigo" for a room whose row has none: the answer of an older program). */
export const siteOf = (r) => r.site || "bigo";
/** The name of a site for the user: the label its rooms carry (`site_label`), else the known name, else the key made a word. */
export function siteName(site) {
  const room = S.state && S.state.rooms.find((r) => siteOf(r) === site && r.site_label);
  return room ? room.site_label : SITE_NAMES[site] || site.charAt(0).toUpperCase() + site.slice(1);
}
/** Is the room of the site that the site chips show now? Every room passes when no site is chosen. */
export const siteMatches = (r) => S.site === SITE_ALL || siteOf(r) === S.site;
export const isLive = (r) => LIVE_KINDS.includes(r.kind);
export const isRecorded = (r) => r.kind === "recording" || r.kind === "closing";
export const liveStart = (r) => r.live_since || (r.recording && r.recording.started) || r.since || 0;

/** Does the room pass the filter chip, the site chip, the star filter and the search box? */
export function visible(r) {
  const rule = FILTERS.find((f) => f[0] === S.filter) || FILTERS[0];
  if (!rule[2](r) || !siteMatches(r)) return false;
  if (S.favOnly && !r.favorite) return false;
  return !S.query || `${r.name} ${r.id} ${r.topic} ${r.nick}`.toLowerCase().includes(S.query);
}
