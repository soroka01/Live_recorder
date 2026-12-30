// The numbers at the top, the banners and the process panel.
import { $, h } from "./dom.js";
import { S, now, siteName } from "./store.js";
import { fmtMs, fmtPct, fmtSize, fmtUptime, slowPartsText } from "./format.js";
import { plural, t } from "./i18n.js";

// The delay of the program's threads (the 95th percentile of the last minute): how much later than due they wake up.
const LAG_WARN_MS = 50; // from here the machine is busy
const LAG_BAD_MS = 200; // from here a part of a recording may be filled too slowly
const lagHint = () => t("How late the program's threads wake up compared with schedule: the 95th percentile over the last minute, with the worst case in brackets. Up to {warn} ms is normal; {warn}–{bad} ms means the machine is busy; more than {bad} ms is an overload, and recordings may have gaps (see the ⚠ icon on the rooms).", { warn: LAG_WARN_MS, bad: LAG_BAD_MS });

export function renderSummary() {
  const s = S.state.summary;
  $("tRec").textContent = s.recording;
  $("tOnl").textContent = s.online;
  $("tTot").textContent = s.total;
  $("tOff").textContent = s.off;
  const slow = s.slow_parts || 0; // the parts of the last 24 hours that took longer to fill than they last (the rooms have their own ⚠)
  $("tSlow").hidden = !slow;
  $("tSlow").textContent = slow ? t("⚠ slow parts: {count}", { count: slow }) : "";
  $("tSlow").title = slow ? `${slowPartsText(slow)}. ${t("Rooms with such parts are marked with the ⚠ icon.")}` : "";
  const disk = S.state.disk || {};
  if (disk.total) {
    $("tDisk").textContent = fmtSize(disk.free);
    const used = 100 - (disk.free / disk.total) * 100;
    const bar = $("tDiskBar");
    bar.style.width = `${Math.max(0, Math.min(100, used)).toFixed(1)}%`;
    bar.classList.toggle("low", disk.free < disk.warn_below); // the program says where "low" begins: the guard's reserve when it is on
    $("tDiskLbl").textContent = t("free of {total}", { total: fmtSize(disk.total) });
  } else {
    $("tDisk").textContent = "—";
  }
  $("cookies").textContent = S.state.cookies || "";
  $("cookies").title = S.state.cookies || "";
  renderTitle();
  tickBar();
}

/** The title of the tab: the number of recordings in front, then the name of the program. */
export function renderTitle() {
  const recording = S.state ? S.state.summary.recording : 0;
  document.title = `${recording ? `● ${recording} · ` : ""}Live Recorder — ${t("dashboard")}`;
}

export function tickBar() {
  if (!S.state) return;
  $("barMeta").textContent = t("Running {time}", { time: fmtUptime(now() - S.state.started) });
}

let bannersSig = "";
/** The language changed: the banners are written again (the next render does it). */
export function resetBanners() { bannersSig = ""; }
export function renderBanners() {
  const list = [];
  const state = S.state;
  const disk = state ? state.disk || {} : {};
  const hold = state ? state.hold || {} : {}; // (absent in an answer of an older program: then there is no guard and no pause)
  if (state && state.shutting_down) list.push(["info", t("The program is shutting down: recordings are being closed and changes are not being accepted.")]);
  if (hold.disk_low && disk.total) list.push(["bad", diskHoldText(state, disk)]);
  else if (disk.reserve === undefined && disk.total && disk.free < disk.warn_below) list.push(["bad", t("Low disk space: {free} free. Recordings may be cut off when it runs out.", { free: fmtSize(disk.free) })]);
  // The early stage is a warning, not a stop: the favorites are recorded. Below the reserve everything is held and the banner above says so.
  if (disk.favorites_only && !hold.disk_low && disk.total) list.push(["warn", favoritesOnlyText(state, disk)]);
  if (hold.paused) list.push(["info", t("Recording is paused manually: recordings in progress are closed, new ones will not start. Uploading to Telegram continues.")]);
  for (const [site, count] of Object.entries(state ? state.throttled || {} : {})) { // the sites that refused requests in the last hour
    if (count > 0) list.push(["warn", throttledText(site, count)]);
  }
  if (S.failures > 1) list.push(["bad", t("No connection to the program. It may be stopped or frozen; the page will reconnect automatically.")]);
  const sig = JSON.stringify(list);
  if (bannersSig === sig) return;
  bannersSig = sig;
  $("banners").replaceChildren(...list.map(([kind, text]) => h("div", { class: `banner ${kind}`, text })));
}

/** The banner for a site that pushed back: the rooms of the site wait longer between looks, so a start of a broadcast may be seen late. */
function throttledText(site, count) {
  return t("{site} limited requests {count} {times} in the last hour. Its rooms are checked less often than usual, so the start of a broadcast may be noticed late.", {
    site: siteName(site), count, times: plural(count, "time|times"),
  });
}

/** The banner for a recording held back by low space: what is held, when it goes on, and why it may not (nothing frees space). */
function diskHoldText(state, disk) {
  return t("Low disk space: {free} free (reserve {reserve}). Recordings in progress are closed, new ones are on hold. Recording will continue when {resume} is free.", {
    free: fmtSize(disk.free), reserve: fmtSize(disk.reserve), resume: fmtSize(disk.resume),
  }) + diskHints(state, disk);
}

/** The banner for the early stage: only the favorites are recorded, the other rooms wait for the space. */
function favoritesOnlyText(state, disk) {
  return t("Low space: only the favorite rooms are recorded. The others wait until more than {size} is free.", { size: fmtSize(disk.favorites_only_resume) }) + diskHints(state, disk);
}

/** What may keep the space from coming back, and that the reading is not fresh. */
function diskHints(state, disk) {
  let text = "";
  const uploads = state.uploads || {};
  if (uploads.state && uploads.state !== "ready") text += ` ${t("Uploading to Telegram is not working, so the space will not be freed on its own.")}`;
  else if (uploads.state === "ready" && !uploads.delete_mode) text += ` ${t("Uploaded files stay on disk (deleting after upload is off): free some space.")}`;
  if (disk.stale) text += ` ${t("Free space cannot be measured right now: the previous decision stays in effect.")}`;
  return text;
}

export function renderProcess() {
  const usage = S.state.process;
  $("pCpu").textContent = usage ? fmtPct(usage.cpu) + (usage.cpu_ffmpeg >= 0.05 ? ` (ffmpeg ${fmtPct(usage.cpu_ffmpeg)})` : "") : "—";
  $("pMem").textContent = usage && usage.memory ? fmtSize(usage.memory) : "—";
  $("pUp").textContent = fmtUptime(now() - S.state.started);
  const lag = $("pLag"), ms = usage ? usage.lag_ms : null; // (null before the first measurement)
  const level = ms == null ? "" : ms > LAG_BAD_MS ? "bad" : ms >= LAG_WARN_MS ? "warn" : "ok";
  lag.textContent = ms == null ? "—" : `${level === "ok" ? "" : "⚠ "}${fmtMs(ms)}${usage.lag_max_ms == null ? "" : ` (${t("max. {value}", { value: fmtMs(usage.lag_max_ms) })})`}`;
  lag.className = level ? `lag-${level}` : "";
  lag.title = lagHint();
}
