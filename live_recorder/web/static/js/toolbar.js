// The header buttons and the bar above the tiles: filter chips, star filter, search, tiles/list, clips, add/import/start/stop.
import { $, h } from "./dom.js";
import { S, FILTERS, SITE_ALL, save, siteName, siteOf } from "./store.js";
import { act } from "./api.js";
import { restartProgram } from "./actions.js";
import { askConfirm, openAdd } from "./dialogs.js";
import { renderFavDialog } from "./favorites.js";
import { renderRooms } from "./tiles.js";
import { syncMedia } from "./media.js";
import { t } from "./i18n.js";

/** The chips "All sites / Bigo / Tango": shown only when the list has rooms of two sites or more. A chosen site that has no room
 *  left (or the only site there is) goes back to "All sites", or nothing would be shown and no chip would say why. */
function renderSiteChips() {
  const counts = new Map(); // site -> how many rooms (of ALL the rooms: the other filters do not change it)
  for (const r of S.state.rooms) counts.set(siteOf(r), (counts.get(siteOf(r)) || 0) + 1);
  const sites = [...counts.keys()].sort((a, b) => (a === "bigo" ? -1 : b === "bigo" ? 1 : a.localeCompare(b)));
  const holder = $("siteChips");
  const shown = sites.length >= 2;
  if (S.site !== SITE_ALL && (!shown || !counts.has(S.site))) { S.site = SITE_ALL; save("site", SITE_ALL); }
  holder.hidden = !shown;
  if (!shown) return;
  const ids = [SITE_ALL, ...sites];
  const sig = sites.map((id) => `${id}:${siteName(id)}`).join("|");
  if (holder.dataset.sig !== sig) { // rebuilt only when the sites change: a focused chip survives the polls
    holder.dataset.sig = sig;
    holder.replaceChildren(...ids.map((id) => h("button", {
      class: "chip", type: "button", "data-s": id,
      onclick: () => { S.site = id; save("site", id); redraw(true); },
    }, id === SITE_ALL ? t("All sites") : siteName(id), h("b", { text: "0" }))));
  }
  for (const chip of holder.children) {
    const id = chip.dataset.s;
    chip.classList.toggle("on", id === S.site);
    chip.setAttribute("aria-pressed", id === S.site ? "true" : "false");
    chip.querySelector("b").textContent = String(id === SITE_ALL ? S.state.rooms.length : counts.get(id));
  }
}

/** The language changed: the chips are made again with their new words (the next render fills them). */
export function resetChips() {
  $("chips").replaceChildren();
  $("siteChips").dataset.sig = "";
}

export function renderChips() {
  renderSiteChips(); // first: it may reset the site, which the counters and the dialog below take into account
  const holder = $("chips");
  if (!holder.children.length) {
    for (const [id, label] of FILTERS) {
      holder.append(h("button", {
        class: "chip", type: "button", "data-f": id,
        onclick: () => { S.filter = id; save("filter", id); redraw(true); },
      }, label(), h("b", { text: "0" })));
    }
  }
  for (const chip of holder.children) {
    const rule = FILTERS.find((f) => f[0] === chip.dataset.f);
    chip.classList.toggle("on", chip.dataset.f === S.filter);
    chip.setAttribute("aria-pressed", chip.dataset.f === S.filter ? "true" : "false");
    chip.querySelector("b").textContent = String(S.state.rooms.filter(rule[2]).length);
  }
  $("favFilter").querySelector("b").textContent = String(S.state.rooms.filter((r) => r.favorite).length);
  $("favFilter").classList.toggle("on", S.favOnly);
  $("favFilter").setAttribute("aria-pressed", String(S.favOnly));
  if ($("dlgFav").open) renderFavDialog();
}

/** The pause button says what a press does: "Pause recording" when recording goes on, "Resume recording" during a pause. */
export function renderPause() {
  const paused = !!(S.state && S.state.hold && S.state.hold.paused);
  const button = $("btnPause");
  button.textContent = paused ? t("▶ Resume recording") : t("⏸ Pause recording");
  button.classList.toggle("on", paused);
  button.setAttribute("aria-pressed", String(paused));
}

/** What a change of the filter, the search or the view needs: the tiles in their new order, then their media (and the chips). */
export function redraw(withChips = false) {
  if (!S.state) return;
  if (withChips) renderChips();
  renderRooms();
  syncMedia();
}

export function setView(name) {
  S.view = name;
  save("view", name);
  $("viewCards").classList.toggle("on", name === "cards");
  $("viewList").classList.toggle("on", name === "list");
  $("viewCards").setAttribute("aria-pressed", String(name === "cards"));
  $("viewList").setAttribute("aria-pressed", String(name === "list"));
  redraw();
}

export function initToolbar() {
  $("favFilter").addEventListener("click", () => { S.favOnly = !S.favOnly; save("fav", S.favOnly ? "1" : "0"); redraw(true); });
  $("search").addEventListener("input", (event) => { S.query = event.target.value.trim().toLowerCase(); redraw(); });
  $("viewCards").addEventListener("click", () => setView("cards"));
  $("viewList").addEventListener("click", () => setView("list"));
  $("btnVideo").addEventListener("click", () => {
    S.video = !S.video;
    save("video", S.video ? "1" : "0");
    syncMedia();
  });
  $("btnAdd").addEventListener("click", openAdd);
  $("btnImport").addEventListener("click", (event) => act("/api/rooms/import", undefined, { button: event.currentTarget }));
  $("btnStartAll").addEventListener("click", (event) => act("/api/rooms/bulk", { action: "start" }, { button: event.currentTarget }));
  $("btnStopAll").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    const recording = S.state ? S.state.summary.recording : 0;
    if (await askConfirm({
      title: t("Turn off monitoring for all rooms?"),
      text: recording ? t("Recording in progress: {count}. The parts will be closed properly and uploaded to Telegram.", { count: recording }) : t("No room will be checked until you turn monitoring on again."),
      ok: t("Turn off"), danger: true,
    })) act("/api/rooms/bulk", { action: "stop" }, { button });
  });
  $("btnPause").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    const paused = !!(S.state && S.state.hold && S.state.hold.paused);
    const recording = S.state ? S.state.summary.recording : 0;
    if (!paused && recording && !(await askConfirm({
      title: t("Pause recording?"),
      text: `${t("Recording in progress: {count}. The parts will be closed properly and uploaded to Telegram.", { count: recording })} ${t("New recordings will not start until you resume recording; uploading to Telegram continues.")}`,
      ok: t("Pause"),
    }))) return;
    act("/api/recording/pause", { paused: !paused }, { button });
  });
  $("btnRestart").addEventListener("click", (event) => restartProgram(event.currentTarget));
  $("btnQuit").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    if (await askConfirm({
      title: t("Quit the program?"),
      text: t("Recordings will be closed properly and the program will exit. This page will stop working until you run start.bat."),
      ok: t("Quit now"), danger: true,
    })) {
      act("/api/app/stop", undefined, { button });
    }
  });
}
