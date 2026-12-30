// The room tiles: one record per room (the element, its parts and the media bookkeeping), kept in `roomTiles` by room key.
import { $, h, initialOf, setChildren, siteBadge } from "./dom.js";
import { t } from "./i18n.js";
import { S, kindLabel, roomTiles, withRoom, isLive, liveStart, visible, now } from "./store.js";
import { fmtAgo, fmtClock, fmtDateTime, fmtDur, fmtSize, slowPartsText } from "./format.js";
import { checkRoom, openFolder, removeRoom, toggleFavorite, toggleRoom } from "./actions.js";
import { closeDrawer, openDrawer } from "./drawer.js";
import { openPlayer } from "./player.js";
import { dropClip, observeTile, startSlideshow, stopSlideshow, unobserveTile, updateStill } from "./media.js";

function createTile(key) {
  const img = h("img", { class: "still", alt: "", loading: "lazy", decoding: "async" });
  img.addEventListener("error", () => img.classList.add("missing"));
  const badge = h("span", { class: "badge" });
  const timer = h("span", { class: "timer", hidden: true });
  const count = h("span", { class: "counttag", hidden: true });
  const fav = h("button", { class: "fav", type: "button", "aria-pressed": "false", title: t("Add to favorites (F)"), text: "☆" });
  const ph = h("span", { class: "ph", "aria-hidden": "true" });
  const collage = h("div", { class: "collage", hidden: true });
  const gal = h("img", { class: "gal", alt: "", hidden: true });
  const thumb = h("div", { class: "thumb", title: t("Details") }, img, ph, collage, gal, count, fav, badge, timer);
  const link = h("a", { target: "_blank", rel: "noopener noreferrer" });
  const title = h("div", { class: "title" }, link);
  const topic = h("div", { class: "topic" });
  const meta = h("div", { class: "meta" });
  const err = h("div", { class: "err", hidden: true });
  const toggle = h("button", { class: "btn small", type: "button" });
  const check = h("button", { class: "btn small", type: "button", text: t("Check") });
  const watch = h("button", { class: "btn small primary", type: "button", text: t("Watch") });
  const open = h("a", { class: "btn small", target: "_blank", rel: "noopener noreferrer", text: t("Broadcast ↗") });
  const folder = h("button", { class: "btn small", type: "button", text: t("Folder") });
  const remove = h("button", { class: "btn small danger ghost", type: "button", text: t("Remove") });
  const el = h("article", { class: "room", "data-key": key, tabindex: "0" },
    thumb,
    h("div", { class: "info" }, title, topic, meta, err),
    h("div", { class: "actions" }, watch, toggle, check, open, folder, remove));
  const tile = {
    key, el,
    ui: { img, badge, timer, count, fav, ph, collage, gal, thumb, video: null, link, topic, meta, err, toggle, check, open, folder, remove, watch },
    v: {}, // what the media parts show now (the clip's version, the collage, the counter): a part is rebuilt only when it changes
    room: null, // the room as the last state described it
    vis: false, // on the screen (told by the observer)
    pending: null, clipToken: 0, clipRetry: 0, recSeen: 0, slide: 0, // the clip being loaded, the loads started, the time of the next try, the last time it was recorded, the slideshow timer
  };
  observeTile(tile);
  thumb.addEventListener("click", () => openDrawer(key));
  el.addEventListener("keydown", (event) => {
    if (event.target !== el) return;
    if (event.key === "Enter") openDrawer(key);
    else if (event.code === "KeyF" && !event.ctrlKey && !event.metaKey && !event.altKey) withRoom(key, toggleFavorite); // F, in any layout
  });
  fav.addEventListener("click", (event) => { event.stopPropagation(); withRoom(key, (r) => toggleFavorite(r, fav)); });
  el.addEventListener("mouseenter", () => startSlideshow(tile));
  el.addEventListener("mouseleave", () => stopSlideshow(tile));
  el.addEventListener("focusin", () => startSlideshow(tile));
  el.addEventListener("focusout", () => stopSlideshow(tile));
  toggle.addEventListener("click", () => withRoom(key, (r) => toggleRoom(r, toggle)));
  watch.addEventListener("click", () => withRoom(key, openPlayer));
  check.addEventListener("click", () => checkRoom(key, check));
  folder.addEventListener("click", () => openFolder(key, folder));
  remove.addEventListener("click", () => withRoom(key, (r) => removeRoom(r, closeDrawer, remove)));
  return tile;
}

/** Two rows for every tile, so that tiles of one row are as tall as each other: the identity (id, site badge, ⚠) and the times. */
function metaLine(r) {
  const slow = r.slow_parts > 0 ? h("span", { class: "slow-badge", text: `⚠ ${r.slow_parts}`, title: slowPartsText(r.slow_parts) }) : null;
  const id = [h("span", { class: "id", text: r.id, title: r.id }), siteBadge(r), slow].filter(Boolean); // the site badge only for a room of another site, ⚠ only after slow parts
  let times;
  if (isLive(r)) {
    const started = liveStart(r);
    times = [
      h("span", { text: started ? t("since {time}", { time: fmtClock(started) }) : "" }),
      h("span", { text: r.recording && r.recording.part_bytes ? t("part {size}", { size: fmtSize(r.recording.part_bytes) }) : "" }),
    ];
  } else {
    times = [r.last_live
      ? h("span", { text: t("was on air {ago}", { ago: fmtAgo(r.last_live) }), title: t("Last on air: {time}", { time: fmtDateTime(r.last_live) }) })
      : h("span", { text: t("not seen on air") })];
  }
  return [h("div", { class: "meta-row" }, ...id), h("div", { class: "meta-row" }, ...times)];
}

function updateTile(tile, r) {
  const { el, ui } = tile;
  tile.room = r;
  el.className = `room k-${r.kind}${isLive(r) ? "" : " stale"}${S.detail === r.key ? " sel" : ""}`;
  ui.badge.textContent = kindLabel(r);
  ui.badge.title = r.kind === "held" ? r.status : ""; // why it is not recorded: "paused: low space, manually"
  ui.fav.classList.toggle("on", !!r.favorite);
  ui.fav.textContent = r.favorite ? "★" : "☆";
  ui.fav.setAttribute("aria-pressed", String(!!r.favorite));
  ui.fav.title = r.favorite ? t("Remove from favorites (F)") : t("Add to favorites (F)");
  ui.link.textContent = r.name;
  ui.link.href = r.url;
  ui.open.href = r.url;
  ui.topic.textContent = r.topic || r.nick || "";
  ui.topic.title = ui.topic.textContent;
  setChildren(ui.meta, metaLine(r)); // (not rebuilt while it reads the same: the tooltip of the id or of a time stays)
  ui.err.hidden = r.kind !== "error";
  ui.err.textContent = r.kind === "error" ? r.status : "";
  ui.err.title = ui.err.textContent;
  ui.ph.textContent = initialOf(r.name || r.id);
  updateStill(tile, r);
  ui.toggle.textContent = r.enabled ? t("Stop") : t("Start");
  ui.toggle.classList.toggle("danger", r.enabled);
  ui.check.disabled = !r.enabled;
  ui.watch.hidden = r.kind !== "recording"; // a live view needs a stream that is on air and recorded now
  el.dataset.kind = r.kind;
  el.setAttribute("aria-label", `${r.name}: ${kindLabel(r)}`);
  tickTimer(tile, r);
}

export function tickTimer(tile, r) {
  const timer = tile.ui.timer;
  const started = isLive(r) ? liveStart(r) : 0;
  timer.hidden = !started;
  timer.textContent = started ? fmtDur(now() - started) : "";
}

/* Puts the tiles in `order` with as few moves as possible: the tiles that already keep their relative order (the longest
   increasing run of their current positions) are not touched, so one room changing its place moves one tile. */
function placeTiles(container, order) {
  const position = new Map();
  let n = 0;
  for (const child of container.children) position.set(child, n++);
  const current = order.map((el) => (position.has(el) ? position.get(el) : -1));
  const tails = [], tailAt = [], before = new Array(current.length).fill(-1);
  for (let k = 0; k < current.length; k++) {
    if (current[k] < 0) continue;
    let lo = 0, hi = tails.length;
    while (lo < hi) { const mid = (lo + hi) >> 1; if (tails[mid] < current[k]) lo = mid + 1; else hi = mid; }
    tails[lo] = current[k];
    tailAt[lo] = k;
    before[k] = lo ? tailAt[lo - 1] : -1;
  }
  const stay = new Set();
  for (let k = tails.length ? tailAt[tails.length - 1] : -1; k >= 0; k = before[k]) stay.add(k);
  let next = null;
  for (let k = order.length - 1; k >= 0; k--) {
    if (!stay.has(k)) container.insertBefore(order[k], next);
    next = order[k];
  }
}

function removeTile(key, tile) {
  dropClip(tile); stopSlideshow(tile); unobserveTile(tile); tile.el.remove(); roomTiles.delete(key);
}

/** The language changed: the tiles are made again (the fixed texts of a tile are written when it is made). */
export function resetTiles() {
  for (const [key, tile] of [...roomTiles]) removeTile(key, tile);
}

export function renderRooms() {
  const container = $("rooms");
  container.classList.toggle("list", S.view === "list");
  const rooms = S.state.rooms; // in the order the program gives: the longest broadcast first
  const keys = new Set(rooms.map((r) => r.key));
  for (const [key, tile] of roomTiles) {
    if (!keys.has(key)) removeTile(key, tile);
  }
  let shown = 0;
  const order = [];
  for (const r of rooms) {
    let tile = roomTiles.get(r.key);
    if (!tile) { tile = createTile(r.key); roomTiles.set(r.key, tile); }
    updateTile(tile, r);
    const show = visible(r);
    tile.el.hidden = !show;
    if (show) shown += 1;
    order.push(tile.el);
  }
  placeTiles(container, order);
  $("empty").hidden = shown > 0;
  $("empty").textContent = rooms.length ? t("Nothing matches this filter.") : t("Nothing here yet. Add a room or import the recordings folders.");
}
