// Tile media: a looping clip for a room that is recorded, pictures for the others.
// A moved element leaves the page and a <video> inside it stops, so the tiles are put in order with as few moves as
// possible (tiles.js), and the observer says which of them are on the screen: only those play.
import { $, h } from "./dom.js";
import { S, MAX_CLIPS, roomTiles, isLive, isRecorded } from "./store.js";
import { clipUrl, frameUrl, stillOrCoverUrl } from "./media-urls.js";

const CLIP_RETRY_MS = 30000; // after a clip that did not play, the picture stays for a while

let visObserver = null;
function observer() {
  visObserver ??= new IntersectionObserver((entries) => {
    for (const entry of entries) {
      const tile = roomTiles.get(entry.target.dataset.key);
      if (tile) tile.vis = entry.isIntersecting;
    }
    syncMediaSoon();
  }, { rootMargin: "200px" });
  return visObserver;
}
export const observeTile = (tile) => observer().observe(tile.el);
export const unobserveTile = (tile) => observer().unobserve(tile.el);

export const clipsOn = () => !!(S.video && S.state && S.state.previews && S.state.previews.clips);

/** A muted looping <video> for a clip (the tile's and the panel's are made the same way). */
export function clipVideo(props) {
  const el = h("video", props);
  el.muted = true; el.loop = true; el.playsInline = true;
  return el;
}
export const clipRetryTime = () => performance.now() + CLIP_RETRY_MS;
export function disposeVideo(el) { el.pause(); el.removeAttribute("src"); el.load(); el.remove(); } // frees the decoder at once

export function dropClip(tile) {
  tile.clipToken += 1;
  tile.v.clip = null;
  if (tile.pending) { disposeVideo(tile.pending); tile.pending = null; } // a clip that is still loading goes too
  if (tile.ui.video) { disposeVideo(tile.ui.video); tile.ui.video = null; }
}
function loadClip(tile, url) {
  const token = tile.clipToken += 1;
  const next = clipVideo({ class: "clip", hidden: true });
  next.preload = "auto";
  if (tile.pending) disposeVideo(tile.pending);
  tile.pending = next;
  next.addEventListener("canplay", () => { // a new clip takes over only when it can play: the tile is never blank in between
    if (tile.pending === next) tile.pending = null;
    if (tile.clipToken !== token) { disposeVideo(next); return; }
    const old = tile.ui.video;
    tile.ui.video = next;
    next.hidden = false;
    next.play().catch(() => { /* muted autoplay is allowed; otherwise the picture stays */ });
    if (old) disposeVideo(old);
    syncMediaSoon();
  }, { once: true });
  next.addEventListener("error", () => { // the picture stays as it is; another try after a pause
    if (tile.pending === next) tile.pending = null;
    if (tile.clipToken === token) { tile.v.clip = null; tile.clipRetry = clipRetryTime(); }
    if (tile.ui.video === next) tile.ui.video = null;
    disposeVideo(next);
  }, { once: true });
  tile.ui.thumb.append(next);
  next.src = url;
}

export function stopSlideshow(tile) {
  if (tile.slide) { clearInterval(tile.slide); tile.slide = 0; }
  if (!tile.ui.gal.hidden) { tile.ui.gal.hidden = true; tile.ui.gal.removeAttribute("src"); }
}
export function startSlideshow(tile) { // the moments of the room's broadcasts one after another while the pointer is on the tile
  const r = tile.room;
  if (!r || isRecorded(r) || !(r.snap.frames >= 2) || tile.slide) return;
  let i = 0;
  const step = () => {
    const cur = tile.room;
    if (!cur || isRecorded(cur) || !(cur.snap.frames >= 2)) { stopSlideshow(tile); return; }
    tile.ui.gal.src = frameUrl(cur, i++ % cur.snap.frames);
    tile.ui.gal.hidden = false;
  };
  step();
  tile.slide = setInterval(step, 900);
}

export function updateStill(tile, r) {
  const img = tile.ui.img;
  const src = stillOrCoverUrl(r, isLive(r) ? 60 : 600);
  if (!src) {
    img.classList.add("missing");
    delete img.dataset.src;
  } else if (img.dataset.src !== src) {
    img.dataset.src = src;
    img.classList.remove("missing");
    img.src = src;
  }
}

function updateMedia(tile, r, allowClip) {
  const ui = tile.ui, v = tile.v;
  if (isRecorded(r)) tile.recSeen = performance.now();
  // a few seconds without a recording (the stream dropped and is being picked up again) do not take the clip away
  const recording = isRecorded(r) || (!!tile.recSeen && performance.now() - tile.recSeen < 20000);
  const wantClip = allowClip && recording && !!r.snap.clip && tile.vis && !document.hidden && clipsOn();
  if (wantClip) {
    if (v.clip !== r.snap.clip && performance.now() >= tile.clipRetry) { v.clip = r.snap.clip; loadClip(tile, clipUrl(r)); }
  } else if (v.clip != null || ui.video) {
    dropClip(tile);
  }
  const collage = !recording && r.snap.frames >= 4 && tile.vis; // four moments in one tile
  const sig = collage ? String(r.snap.frames_ts) : "";
  if (v.collage !== sig) {
    v.collage = sig;
    ui.collage.replaceChildren(...(collage ? [0, 1, 2, 3].map((i) => h("img", { alt: "", decoding: "async", src: frameUrl(r, i) })) : []));
    ui.collage.hidden = !collage;
  }
  const count = !recording && r.snap.frames >= 2 ? `▦ ${r.snap.frames}` : "";
  if (v.count !== count) { v.count = count; ui.count.textContent = count; ui.count.hidden = !count; }
  if (recording) stopSlideshow(tile);
}

// Others (the panel's clip) follow every sync of the tiles' media: they say so here, this module cannot import them.
const afterSync = [];
export function onMediaSynced(fn) { afterSync.push(fn); }

let mediaSoon = 0;
function syncMediaSoon() { clearTimeout(mediaSoon); mediaSoon = setTimeout(syncMedia, 250); }
export function syncMedia() {
  if (!S.state) return;
  let clipsPlaying = 0;
  for (const el of $("rooms").children) { // in the order of the screen: the first MAX_CLIPS clips play
    const tile = roomTiles.get(el.dataset.key);
    if (!tile || !tile.room) continue;
    updateMedia(tile, tile.room, clipsPlaying < MAX_CLIPS);
    const video = tile.ui.video;
    if (video) {
      clipsPlaying += 1;
      if (video.paused && !video.hidden && !document.hidden) video.play().catch(() => { /* ignore */ }); // moving a tile pauses its video
    }
  }
  const button = $("btnVideo");
  button.hidden = !(S.state.previews && S.state.previews.clips);
  button.setAttribute("aria-pressed", String(S.video));
  $("videoCount").textContent = clipsPlaying ? String(clipsPlaying) : "";
  for (const fn of afterSync) fn();
}
