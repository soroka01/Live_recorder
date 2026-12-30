// The live view of one room in a dialog.
import { $ } from "./dom.js";
import { S } from "./store.js";
import { previewError } from "./api.js";
import { previewUrl } from "./media-urls.js";
import { t } from "./i18n.js";

function setPlayerState(text, live = false) {
  $("pState").textContent = text;
  $("pState").classList.toggle("live", live);
}

function startPlayer(mode) {
  const el = $("pVideo");
  S.playing.mode = mode;
  $("pNote").hidden = true;
  $("pCompat").hidden = true;
  setPlayerState(t("connecting…"));
  el.src = previewUrl(S.playing.key, mode);
  el.play().catch(() => { /* autoplay is allowed for muted video; if not, the play button is there */ });
}

export function openPlayer(room) {
  S.playing = { key: room.key, name: room.name, mode: "copy" };
  $("pTitle").textContent = `${room.name} · ${room.id}`;
  $("dlgPlayer").showModal();
  startPlayer("copy");
}

function closePlayer() {
  const el = $("pVideo");
  el.pause();
  el.removeAttribute("src");
  el.load(); // drops the connection: the program stops reading the stream
  S.playing = null;
  if ($("dlgPlayer").open) $("dlgPlayer").close();
}

export function initPlayer() {
  $("pClose").addEventListener("click", closePlayer);
  $("dlgPlayer").addEventListener("cancel", (event) => { event.preventDefault(); closePlayer(); });
  $("pCompat").addEventListener("click", () => { if (S.playing) startPlayer("transcode"); });
  const pv = $("pVideo");
  pv.addEventListener("playing", () => setPlayerState(t("on air"), true));
  pv.addEventListener("waiting", () => setPlayerState(t("buffering…")));
  pv.addEventListener("ended", () => {
    setPlayerState(t("viewing ended"));
    $("pNote").textContent = t("The live view stopped (the broadcast ended or half an hour has passed). Close the window and open it again.");
    $("pNote").hidden = false;
  });
  pv.addEventListener("error", async () => {
    const mine = S.playing;
    if (!mine) return;
    setPlayerState(t("not playing"));
    const reason = await previewError(mine.key);
    if (S.playing !== mine) return; // the window was closed or another room opened while the answer was on its way
    $("pNote").textContent = reason || t("Could not play the stream. Try the compatibility mode.");
    $("pNote").hidden = false;
    $("pCompat").hidden = mine.mode === "transcode";
  });
}
