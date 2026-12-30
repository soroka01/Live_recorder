// The panel of one room (opens on the right). Its parts are updated every poll, but only what changed is rebuilt, so a click is
// never lost to a refresh and the picture does not reload.
import { $, h, setChildren, siteBadge } from "./dom.js";
import { t } from "./i18n.js";
import { S, kindLabel, roomTiles, stateRoom, withRoom, isLive, isRecorded, liveStart, now } from "./store.js";
import { fmtAgo, fmtClock, fmtDateTime, fmtDur, fmtSize, slowPartsText } from "./format.js";
import { frameUrl, clipUrl, stillOrCoverUrl } from "./media-urls.js";
import { clipsOn, clipRetryTime, clipVideo, disposeVideo, onMediaSynced } from "./media.js";
import { checkRoom, openFolder, removeRoom, toggleFavorite, toggleRoom } from "./actions.js";
import { openPlayer } from "./player.js";
import { initFiles, resetFiles, unwatchFiles, watchFiles } from "./drawer-files.js";

let drawerOpener = null;
let actionsSig = "";
let gallerySig = "";
let drawerClip = null; // { el, version, key } of the clip that plays in the panel
let drawerClipRetry = 0;

// The page behind the panel is inert while it is open (Tab and clicks stay in the panel).
function setBehindInert(on) {
  for (const el of document.querySelectorAll("header.bar, main.layout")) el.inert = on;
}

export function openDrawer(key) {
  if (!S.detail) drawerOpener = document.activeElement;
  const newRoom = S.detail !== key;
  S.detail = key;
  watchFiles(newRoom);
  setBehindInert(true);
  $("drawer").inert = false;
  $("drawer").classList.add("on");
  $("scrim").classList.add("on");
  $("drawer").setAttribute("aria-hidden", "false");
  $("drClose").focus({ preventScroll: true });
  renderDrawer();
  for (const [k, tile] of roomTiles) tile.el.classList.toggle("sel", k === key);
}

export function closeDrawer() {
  S.detail = null;
  unwatchFiles();
  dropDrawerClip();
  $("drawer").classList.remove("on");
  $("scrim").classList.remove("on");
  $("drawer").setAttribute("aria-hidden", "true");
  $("drawer").inert = true;
  setBehindInert(false);
  for (const tile of roomTiles.values()) tile.el.classList.remove("sel");
  if (drawerOpener && document.contains(drawerOpener)) drawerOpener.focus({ preventScroll: true });
  drawerOpener = null;
}

// ---- the picture or the clip --------------------------------------------------------------------
function dropDrawerClip() {
  if (drawerClip) { disposeVideo(drawerClip.el); drawerClip = null; }
}
function startDrawerClip(r) {
  const el = clipVideo({ class: "dr-clip" });
  el.autoplay = true;
  el.addEventListener("error", () => {
    if (!drawerClip || drawerClip.el !== el) return;
    dropDrawerClip();
    drawerClipRetry = clipRetryTime();
    const picture = $("drMedia").querySelector("img.dr-still");
    if (picture) picture.hidden = false;
  }, { once: true });
  el.src = clipUrl(r);
  $("drMedia").prepend(el);
  drawerClip = { el, version: r.snap.clip, key: r.key };
  el.play().catch(() => { /* ignore */ });
}
function syncDrawerMedia() {
  if (!S.detail) return;
  const r = stateRoom(S.detail);
  if (!r) return;
  const wantClip = isRecorded(r) && r.snap.clip && clipsOn() && !document.hidden && performance.now() >= drawerClipRetry;
  if (wantClip) {
    if (!drawerClip || drawerClip.version !== r.snap.clip || drawerClip.key !== r.key) {
      dropDrawerClip();
      startDrawerClip(r);
    }
  } else {
    dropDrawerClip();
  }
  const still = $("drMedia").querySelector("img.dr-still");
  if (still) still.hidden = !!drawerClip;
}

// The picture has its own container: the rest is rebuilt on every poll, the picture must not reload with it.
function renderDrawerPicture(r) {
  const media = $("drMedia");
  let still = media.querySelector("img.dr-still");
  if (!still) { still = h("img", { class: "dr-still", alt: "" }); media.append(still); }
  const src = stillOrCoverUrl(r, 60);
  if (still.dataset.src !== src) { still.dataset.src = src; if (src) still.src = src; else still.removeAttribute("src"); }
  still.classList.toggle("missing", !src);
}

// ---- actions: rebuilt only when what they say changes ---------------------------------------------
function renderDrawerActions(r) {
  const sig = `${r.key}|${r.enabled}|${r.kind === "recording"}|${!!r.favorite}`;
  if (actionsSig === sig) return;
  actionsSig = sig;
  const onRoom = (fn) => (event) => { const button = event.currentTarget; withRoom(S.detail, (x) => fn(x, button)); }; // (the button says aria-busy while its action runs)
  $("drActions").replaceChildren(
    ...(r.kind === "recording" ? [h("button", { class: "btn primary", type: "button", text: t("Watch live"), onclick: onRoom((x) => openPlayer(x)) })] : []),
    h("button", { class: `btn${r.enabled ? " danger" : ""}`, type: "button", text: r.enabled ? t("Stop") : t("Start"), onclick: onRoom(toggleRoom) }),
    h("button", { class: "btn", type: "button", text: r.favorite ? t("★ In favorites") : t("☆ Add to favorites"), onclick: onRoom(toggleFavorite) }),
    h("button", { class: "btn", type: "button", text: t("Check"), disabled: !r.enabled, onclick: (event) => checkRoom(S.detail, event.currentTarget) }),
    h("a", { class: "btn", href: r.url, target: "_blank", rel: "noopener noreferrer", text: t("Page ↗") }),
    h("button", { class: "btn", type: "button", text: t("Folder"), onclick: (event) => openFolder(S.detail, event.currentTarget) }),
    h("button", { class: "btn danger ghost", type: "button", text: t("Remove"), onclick: onRoom((x, button) => removeRoom(x, closeDrawer, button)) }),
  );
}

function drawerInfoRows(r) {
  return [
    [t("Status"), kindLabel(r)],
    [t("Monitoring"), r.enabled ? t("enabled") : t("disabled")],
    isLive(r) ? [t("On air"), t("{duration} (since {time})", { duration: fmtDur(now() - liveStart(r)), time: fmtClock(liveStart(r)) })]
      : [t("Last on air"), r.last_live ? `${fmtAgo(r.last_live)} (${fmtDateTime(r.last_live)})` : t("not seen")],
    r.recording && r.recording.part_bytes ? [t("Current part"), t("{size} · parts: {count}", { size: fmtSize(r.recording.part_bytes), count: r.recording.parts })] : null,
    r.topic ? [t("Broadcast title"), r.topic] : null,
    r.nick ? [t("Nickname"), r.nick] : null,
    r.kind === "error" ? [t("Error"), r.status] : null,
    r.slow_parts > 0 ? [t("⚠ Slow parts"), slowPartsText(r.slow_parts)] : null,
    [t("Folder"), r.folder],
  ].filter(Boolean);
}

// The gallery has its own container too, rebuilt only when the pictures change.
function renderDrawerGallery(r) {
  const sig = `${r.key}|${r.snap.frames}|${r.snap.frames_ts}`;
  if (gallerySig === sig) return;
  gallerySig = sig;
  const gallery = $("drGallery");
  gallery.hidden = !r.snap.frames;
  gallery.replaceChildren(...(r.snap.frames ? [
    h("h3", { text: t("Frames from the stream · {count}", { count: r.snap.frames }) }),
    h("div", { class: "gallery" }, ...Array.from({ length: r.snap.frames }, (_, i) =>
      h("a", { href: frameUrl(r, i), target: "_blank", rel: "noopener" }, h("img", { src: frameUrl(r, i), alt: "", loading: "lazy" })))),
  ] : []));
}

/** The language changed: the parts that are rebuilt only when what they show changes are written again (the next render does it). */
export function resetDrawer() {
  actionsSig = "";
  gallerySig = "";
  resetFiles();
}

export function renderDrawer() {
  const r = stateRoom(S.detail);
  if (!r) { if (S.detail && S.state) closeDrawer(); return; }
  const title = $("drTitle");
  const titleSig = `${r.name} · ${r.id}|${r.site}`;
  if (title.dataset.sig !== titleSig) { // rebuilt only when it changed (the badge is an element)
    title.dataset.sig = titleSig;
    title.replaceChildren(`${r.name} · ${r.id}`, ...[siteBadge(r)].filter(Boolean));
  }
  renderDrawerPicture(r);
  renderDrawerActions(r);
  setChildren($("drInfo"), drawerInfoRows(r).flatMap(([k, v]) => [h("dt", { text: k }), h("dd", { text: v })])); // (only when a line changed: a selection in it survives the poll)
  renderDrawerGallery(r);
  syncDrawerMedia();
}

export function initDrawer() {
  onMediaSynced(syncDrawerMedia);
  initFiles();
  $("drClose").addEventListener("click", closeDrawer);
  $("scrim").addEventListener("click", closeDrawer);
}
