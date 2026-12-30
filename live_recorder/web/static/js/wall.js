// The wall of all broadcasts. Every live tile holds one HTTP connection and a browser allows six per address, so the tiles are
// taken alternately from 127.0.0.1 and localhost (two separate pools) and the page's own requests keep a free slot.
import { $, h } from "./dom.js";
import { S, SITE_ALL, stateRoom, liveStart, now, siteMatches, siteName } from "./store.js";
import { fmtDur } from "./format.js";
import { previewError } from "./api.js";
import { previewUrl } from "./media-urls.js";
import { openPlayer } from "./player.js";
import { t } from "./i18n.js";

const wall = { open: false, tiles: new Map(), queue: [], pump: 0 };
const LOCAL_HOSTS = ["127.0.0.1", "localhost"];

function tileOrigin(index) {
  const here = location.hostname === "localhost" ? 1 : 0;
  return `${location.protocol}//${LOCAL_HOSTS[(here + index) % 2]}:${location.port}`;
}
function setTileState(tile, text) {
  tile.status.textContent = text;
  tile.status.hidden = !text;
}
function startTile(tile) {
  if (!tile.alive) return;
  setTileState(tile, t("connecting…"));
  tile.video.src = previewUrl(tile.key, "copy", tileOrigin(tile.index));
  tile.video.play().catch(() => { /* muted autoplay is allowed; otherwise the browser shows its own control */ });
}
function retryTile(tile, delay) {
  clearTimeout(tile.retryTimer);
  tile.retryTimer = setTimeout(() => startTile(tile), delay);
}
function stopTile(tile) {
  tile.alive = false;
  clearTimeout(tile.retryTimer);
  tile.video.pause();
  tile.video.removeAttribute("src");
  tile.video.load(); // drops the connection: the program stops reading that stream
  tile.el.remove();
}
function soundOn(key) {
  for (const [k, tile] of wall.tiles) {
    const on = k === key && tile.video.muted;
    tile.video.muted = !on;
    tile.el.classList.toggle("sound", on);
    tile.sound.textContent = on ? t("Sound: on") : t("Sound");
  }
}

function createWallTile(room, index) {
  const video = h("video", { autoplay: true, playsinline: true });
  video.muted = true;
  const status = h("div", { class: "state" });
  const time = h("span", { class: "time" });
  const sound = h("button", { class: "btn small", type: "button", text: t("Sound") });
  const expand = h("button", { class: "btn small", type: "button", text: t("Expand") });
  const el = h("figure", { class: "wtile" },
    video, status,
    h("div", { class: "cap" }, h("b", { text: room.name }), time),
    h("div", { class: "tools" }, sound, expand));
  const tile = { key: room.key, index, el, video, status, time, sound, alive: true, retryTimer: 0, failures: 0 };
  sound.addEventListener("click", () => soundOn(room.key));
  expand.addEventListener("click", () => { const r = stateRoom(room.key); closeWall(); if (r) openPlayer(r); });
  video.addEventListener("playing", () => { tile.failures = 0; setTileState(tile, ""); });
  video.addEventListener("waiting", () => setTileState(tile, t("buffering…")));
  const lost = async () => {
    if (!tile.alive) return;
    tile.failures += 1;
    const reason = await previewError(tile.key);
    setTileState(tile, reason || t("no signal, trying again…"));
    retryTile(tile, Math.min(20000, 3000 * tile.failures));
  };
  video.addEventListener("error", lost);
  video.addEventListener("ended", lost);
  return tile;
}

export function syncWall() {
  if (!wall.open || !S.state) return;
  const rooms = S.state.rooms.filter((r) => r.kind === "recording" && siteMatches(r)); // the longest broadcast first, like the list; only the site that the chips show
  const limit = (S.state.previews && S.state.previews.limit) || 8;
  const wanted = rooms.slice(0, limit);
  const keys = new Set(wanted.map((r) => r.key));
  for (const [key, tile] of wall.tiles) {
    if (!keys.has(key)) { stopTile(tile); wall.tiles.delete(key); }
  }
  const grid = $("wallGrid");
  let nextIndex = 0;
  wanted.forEach((room) => {
    let tile = wall.tiles.get(room.key);
    if (!tile) {
      tile = createWallTile(room, nextIndex);
      wall.tiles.set(room.key, tile);
      grid.append(tile.el);
      wall.queue.push(tile); // started one after another, not all in the same instant
      pumpQueue();
    }
    nextIndex += 1;
    const started = liveStart(room);
    tile.time.textContent = started ? fmtDur(now() - started) : "";
  });
  $("wallEmpty").hidden = wanted.length > 0;
  $("wallEmpty").textContent = S.site === SITE_ALL ? t("No rooms are being recorded right now.") : t("No {site} rooms are being recorded right now.", { site: siteName(S.site) });
  $("wallCount").textContent = (S.site === SITE_ALL ? "" : `${siteName(S.site)}: `) + (rooms.length > limit ? t("{shown} of {total}", { shown: wanted.length, total: rooms.length }) : String(wanted.length));
  const note = $("wallNote");
  note.hidden = rooms.length <= limit;
  note.textContent = t("Showing {limit} of {total}: more simultaneous live views are not allowed (web.max_previews in config.json, at most 10).", { limit, total: rooms.length });
}

/** The clocks of the tiles, once a second. */
export function tickWall() {
  if (!wall.open) return;
  for (const [key, tile] of wall.tiles) {
    const r = stateRoom(key);
    const started = r ? liveStart(r) : 0;
    if (started) tile.time.textContent = fmtDur(now() - started);
  }
}

function pumpQueue() {
  if (wall.pump || !wall.queue.length) return;
  wall.pump = setTimeout(() => {
    wall.pump = 0;
    const tile = wall.queue.shift();
    if (tile && tile.alive) startTile(tile);
    pumpQueue();
  }, 350);
}
function openWall() {
  if (wall.open) return;
  wall.open = true;
  $("dlgWall").showModal();
  syncWall();
}
function closeWall() {
  wall.open = false;
  clearTimeout(wall.pump);
  wall.pump = 0;
  wall.queue = [];
  for (const tile of wall.tiles.values()) stopTile(tile);
  wall.tiles.clear();
  if ($("dlgWall").open) $("dlgWall").close();
}

export function initWall() {
  $("btnWall").addEventListener("click", openWall);
  $("wallClose").addEventListener("click", closeWall);
  $("dlgWall").addEventListener("cancel", (event) => { event.preventDefault(); closeWall(); });
}
