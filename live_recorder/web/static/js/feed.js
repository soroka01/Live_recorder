// The side panel's two tabs: the events of the program and its log file.
import { $, h } from "./dom.js";
import { S } from "./store.js";
import { fmtClock } from "./format.js";
import { api } from "./api.js";
import { t } from "./i18n.js";

// The program says what kind an event is (`kind`, the same in every language); the page only chooses the colour.
const EVENT_CLASS = { error: "t-err", recording: "t-rec", sent: "t-ok" };

/** The folder of a Tango room ends with its 22-character id ("Name tango-xZmLXxcEBo3LC9-pMB846Du"): only the beginning of the id is shown
 *  (the whole folder name stays in the tooltip), so that an event line is not broken in the middle of it. */
function shortRoom(room) {
  return String(room).replace(/( tango-[\w-]{4})[\w-]{10,}$/, "$1…");
}

let lastEventsKey = "";
/** The language changed: the events come again in it (their texts are written by the program) and are drawn anew. */
export function resetEvents() { lastEventsKey = ""; }
export function renderEvents() {
  const events = S.state.events.slice(-60).reverse();
  const key = events.length ? `${events[0].ts}|${events.length}` : "";
  if (key === lastEventsKey) return;
  lastEventsKey = key;
  $("events").replaceChildren(...events.map((e) => {
    const cls = EVENT_CLASS[e.kind] || "";
    return h("li", {}, h("time", { text: fmtClock(e.ts) }), h("span", {}, h("span", { class: "who", text: shortRoom(e.room), title: e.room }), " ", h("span", { class: cls, text: e.text })));
  }));
}

// ---- log tab ---------------------------------------------------------------------------------------
let logTimer = 0;
let logSeq = 0;
let logText = null; // what the tab shows now: the same lines are not rebuilt (that would drop a selection the user is copying)
async function refreshLog() {
  if (S.tab !== "log" || document.hidden) return; // (a tab nobody sees asks for nothing; initFeed asks again when it is shown)
  const mine = ++logSeq;
  try {
    const params = new URLSearchParams({ lines: "250", level: $("logLevel").value, q: $("logQ").value.trim() });
    const { lines } = await api(`/api/log?${params}`);
    if (mine !== logSeq) return; // a newer request was started meanwhile
    const text = lines.join("\n");
    if (text !== logText) {
      logText = text;
      const log = $("log");
      const atEnd = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
      log.replaceChildren(...lines.map((line) => {
        const m = /^\S+ \S+ \| (\w+)/.exec(line);
        return h("div", { class: m ? `lv-${m[1].toLowerCase()}` : "", text: line });
      }));
      if (atEnd) log.scrollTop = log.scrollHeight;
    }
  } catch { /* the connection indicator already says so */ }
  if (mine === logSeq) {
    clearTimeout(logTimer);
    logTimer = setTimeout(refreshLog, 3000);
  }
}

const TABS = [["events", "tabEvents"], ["log", "tabLog"]];
function setTab(name) {
  S.tab = name;
  for (const [tabName, id] of TABS) {
    const button = $(id);
    button.classList.toggle("on", name === tabName);
    button.setAttribute("aria-selected", String(name === tabName));
    button.tabIndex = name === tabName ? 0 : -1; // one stop in the tab order; the arrows move between the tabs
  }
  $("evPanel").hidden = name !== "events";
  $("logPanel").hidden = name !== "log";
  $("logTools").hidden = name !== "log";
  if (name === "log") { $("log").textContent = t("Loading…"); logText = null; refreshLog(); }
}

export function initFeed() {
  document.addEventListener("visibilitychange", () => { if (!document.hidden && S.tab === "log") refreshLog(); });
  let logDebounce = 0;
  for (const id of ["logLevel", "logQ"]) {
    $(id).addEventListener("input", () => { clearTimeout(logDebounce); logDebounce = setTimeout(refreshLog, 300); });
  }
  $("tabEvents").addEventListener("click", () => setTab("events"));
  $("tabLog").addEventListener("click", () => setTab("log"));
  $("tabEvents").parentElement.addEventListener("keydown", (event) => { // arrows, Home and End move between the tabs
    const at = TABS.findIndex(([, id]) => id === event.target.id);
    const to = event.key === "ArrowRight" ? at + 1 : event.key === "ArrowLeft" ? at - 1 : event.key === "Home" ? 0 : event.key === "End" ? TABS.length - 1 : -1;
    if (at < 0 || to < 0) return;
    event.preventDefault();
    const [name, id] = TABS[(to + TABS.length) % TABS.length];
    setTab(name);
    $(id).focus();
  });
}
