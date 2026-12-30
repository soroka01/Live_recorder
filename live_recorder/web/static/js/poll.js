// The heartbeat of the page: asks for the state, renders it, and ticks the clocks once a second.
import { $ } from "./dom.js";
import { S, roomTiles, stateRoom } from "./store.js";
import { api, setRefresh, POLL_TIMEOUT_MS } from "./api.js";
import { renderBanners, renderProcess, renderSummary, renderTitle, resetBanners, tickBar } from "./summary.js";
import { renderChips, renderPause, resetChips } from "./toolbar.js";
import { renderRooms, resetTiles, tickTimer } from "./tiles.js";
import { renderTelegram, resetTelegram } from "./telegram.js";
import { renderEvents, resetEvents } from "./feed.js";
import { onLangChange, t } from "./i18n.js";
import { syncWall, tickWall } from "./wall.js";
import { renderDrawer, resetDrawer } from "./drawer.js";
import { resetFavDialog } from "./favorites.js";
import { syncMedia } from "./media.js";

// The order matters: the rooms before the banners, the media after everything that builds tiles or the panel.
// Each renderer is guarded on its own (see poll): the list is exported so that a test can put a broken one in it.
export const RENDERERS = [renderSummary, renderChips, renderPause, renderRooms, renderBanners, renderProcess, renderTelegram, renderEvents, syncWall,
  function renderOpenDrawer() { if (S.detail) renderDrawer(); }, syncMedia];

let pollTimer = 0;
let polling = false; // one state request at a time
let pollAgain = false; // asked for while one was running: follows at once

export async function poll() {
  if (polling) { pollAgain = true; return; }
  polling = true;
  clearTimeout(pollTimer);
  try {
    let data = null;
    try {
      // a hidden tab says so: clips are not worth making for a page nobody sees
      data = await api(document.hidden ? "/api/state?v=0" : "/api/state", { timeout: POLL_TIMEOUT_MS });
      if (!data || !Array.isArray(data.rooms)) throw new Error("unexpected answer");
    } catch { // only the request decides whether the program is reachable
      data = null;
      S.failures += 1;
      const conn = $("conn");
      conn.textContent = S.failures > 1 ? t("no connection to the program") : t("reconnecting…");
      conn.className = "conn bad";
      renderBanners();
    }
    if (data) {
      S.skew = data.now - Date.now() / 1000;
      S.state = data;
      S.failures = 0;
      const conn = $("conn");
      conn.textContent = data.shutting_down ? t("shutting down…") : t("connected");
      conn.className = data.shutting_down ? "conn bad" : "conn ok";
      for (const render of RENDERERS) { // one broken renderer neither stops the others nor makes the program look unreachable
        try { render(); } catch (error) { console.error("render failed:", render.name, error); }
      }
    }
  } finally { // whatever threw (the banners of a failed request, the lines above): the next poll is scheduled and the next call is not turned away
    polling = false;
    pollTimer = setTimeout(poll, pollAgain ? 0 : document.hidden ? 6000 : S.failures ? 3000 : 1500);
    pollAgain = false;
  }
}

export function initPoll() {
  setRefresh(poll);
  // A new language: what the modules keep drawn is drawn again at once (the texts of the page), then the state is asked for again
  // (the texts of the program: statuses, events, the labels of the settings come in the new language).
  renderTitle();
  onLangChange(() => {
    resetBanners(); resetChips(); resetTiles(); resetEvents(); resetTelegram(); resetDrawer(); resetFavDialog();
    renderTitle();
    if (S.state) {
      for (const render of RENDERERS) {
        try { render(); } catch (error) { console.error("render failed:", render.name, error); }
      }
    }
    poll();
  });
  document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); syncMedia(); });
  setInterval(() => {
    if (!S.state) return;
    tickBar();
    for (const tile of roomTiles.values()) {
      const r = stateRoom(tile.key);
      if (r) tickTimer(tile, r);
    }
    tickWall();
    if (S.detail) renderDrawer();
  }, 1000);
}
