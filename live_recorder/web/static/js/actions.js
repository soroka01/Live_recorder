// Actions on one room: the tile and the panel share them.
import { $, enc } from "./dom.js";
import { act } from "./api.js";
import { askConfirm } from "./dialogs.js";
import { t } from "./i18n.js";
import { S } from "./store.js";

const roomUrl = (key, action) => `/api/rooms/${enc(key)}/${action}`;
// `button` (the one that was pressed) says aria-busy while the action runs (see act)
export const checkRoom = (key, button) => act(roomUrl(key, "check"), undefined, { button });
export const openFolder = (key, button) => act(roomUrl(key, "folder"), undefined, { button });

export async function toggleRoom(r, button) {
  if (r.enabled) {
    if (r.kind === "recording" && !(await askConfirm({
      title: t("Stop recording?"),
      text: `${r.folder}\n\n${t("Recording is in progress. The current part will be closed properly and uploaded to Telegram as usual. Until you press “Start”, this room will not be recorded.")}`,
      ok: t("Stop recording"), danger: true,
    }))) return;
    act(roomUrl(r.key, "stop"), undefined, { button });
  } else {
    act(roomUrl(r.key, "start"), undefined, { button });
  }
}

/** The restart of the whole program (the button in the header and the settings banner): asks first, the page reloads itself afterwards. */
export async function restartProgram(button) {
  if (await askConfirm({
    title: t("Restart the program?"),
    text: t("Recordings will be closed properly and the program will start again in the same window. The page will refresh automatically."),
    ok: t("Restart"),
  })) {
    act("/api/app/restart", {}, { onDone: () => { $("conn").textContent = t("restarting…"); }, button });
  }
}

export function toggleFavorite(r, button) {
  act("/api/rooms/favorite", { keys: [r.key], favorite: !r.favorite }, { button });
}

/** onRemoved runs when the room's panel was open (it has nothing left to show). */
export async function removeRoom(r, onRemoved, button) {
  if (await askConfirm({ title: t("Remove the room?"), text: `${r.folder}\n\n${t("The recorded videos will stay on disk.")}`, ok: t("Remove"), danger: true })) {
    act(roomUrl(r.key, "remove"), {}, { onDone: () => { if (S.detail === r.key) onRemoved(); }, button });
  }
}
