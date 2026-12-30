// The dialog "★ Действия": bulk actions on the rooms with a star, and on the rooms that the filters show.
import { $, h, setText } from "./dom.js";
import { S, isRecorded, visible } from "./store.js";
import { roomsOfWord, roomsWord } from "./format.js";
import { act } from "./api.js";
import { askConfirm } from "./dialogs.js";
import { t } from "./i18n.js";

function favStats() {
  const all = S.state ? S.state.rooms : [];
  const favs = all.filter((r) => r.favorite), others = all.filter((r) => !r.favorite), shown = all.filter(visible);
  return {
    favs, favsOff: favs.filter((r) => !r.enabled), othersOn: others.filter((r) => r.enabled), othersRec: others.filter(isRecorded),
    shown, shownFav: shown.filter((r) => r.favorite),
    shownOff: shown.filter((r) => !r.enabled), shownOn: shown.filter((r) => r.enabled), shownRec: shown.filter((r) => r.enabled && isRecorded(r)),
  };
}

/** The actions of the dialog with their texts (exported: the test of the texts reads them without a page). */
export function favActions() {
  const s = favStats(), none = !s.favs.length, noFav = t("First mark your favorite rooms with a star");
  const closes = (n) => (n ? ` ${t("Recordings in progress to be closed: {count}.", { count: n })}` : "");
  const unmarked = s.shown.length - s.shownFav.length;
  const nothingShown = t("Nothing is visible with the current filter");
  const shown = s.shown.length;
  return [
    { sect: t("Monitoring") },
    { id: "enable", icon: "▶", title: t("Turn on the favorites"), off: none ? noFav : !s.favsOff.length ? t("Monitoring is already on for all favorites") : "",
      text: t("Monitoring will be turned on for {rooms} of {total}. The others are not changed.", { rooms: roomsWord(s.favsOff.length), total: s.favs.length }) },
    { id: "only", icon: "★", danger: true, title: t("Favorites only"), off: none ? noFav : !s.favsOff.length && !s.othersOn.length ? t("Already set") : "",
      text: (s.favsOff.length
        ? t("Turn on the favorites ({count}) and turn off the others: {others}.", { count: s.favsOff.length, others: s.othersOn.length })
        : t("The favorites are already on. Turn off the others: {others}.", { others: s.othersOn.length })) + closes(s.othersRec.length) },
    { id: "others_off", icon: "■", danger: true, title: t("Turn off the non-favorites"), off: none ? noFav : !s.othersOn.length ? t("Monitoring is already off for the others") : "",
      text: t("Monitoring will be turned off for {rooms}; the favorites are not changed.", { rooms: roomsWord(s.othersOn.length) }) + closes(s.othersRec.length) },
    { sect: t("Marks") },
    { id: "mark", icon: "★", title: t("Mark all visible"), off: !shown ? nothingShown : !unmarked ? t("All visible rooms are already favorites") : "",
      text: t("Visible now by filter and search: {shown}. {rooms} will be added to favorites.", { shown, rooms: roomsWord(unmarked) }) },
    { id: "unmark", icon: "☆", title: t("Unmark all visible"), off: !s.shownFav.length ? t("There are no favorites among the visible rooms") : "",
      text: t("{rooms} of {shown} visible will be removed from favorites.", { rooms: roomsWord(s.shownFav.length), shown }) },
    { sect: t("Monitoring of the visible rooms") },
    { id: "visible_on", icon: "▶", title: t("Turn on monitoring for the visible rooms"), off: !shown ? nothingShown : !s.shownOff.length ? t("Monitoring is already on for all visible rooms") : "",
      text: t("Monitoring will be turned on for {rooms} of {shown} visible (by filters and search). The others are not changed.", { rooms: roomsOfWord(s.shownOff.length), shown }) },
    { id: "visible_off", icon: "■", danger: true, title: t("Turn off monitoring for the visible rooms"), off: !shown ? nothingShown : !s.shownOn.length ? t("Monitoring is already off for all visible rooms") : "",
      text: `${t("Monitoring will be turned off for {rooms} of {shown} visible (by filters and search).", { rooms: roomsOfWord(s.shownOn.length), shown })}${closes(s.shownRec.length)} ${t("The others are not changed.")}` },
  ];
}

/** The language changed: the list of actions is made again (the next render does it). */
export function resetFavDialog() {
  $("favBody").replaceChildren();
  if ($("dlgFav").open) renderFavDialog();
}

/** The list of actions is fixed: built once, afterwards only the texts and `disabled` change, so a focus and a press survive a poll. */
export function renderFavDialog() {
  setText($("favTitleCount"), `· ${S.state ? S.state.rooms.filter((r) => r.favorite).length : 0}`);
  const body = $("favBody");
  const actions = favActions();
  if (body.children.length !== actions.length) {
    body.replaceChildren(...actions.map((a) => a.sect ? h("div", { class: "fav-sect", text: a.sect }) :
      h("button", { class: `fav-act${a.danger ? " danger" : ""}`, type: "button", "data-act": a.id },
        h("i", { text: a.icon }), h("strong", { text: a.title }), h("span"))));
  }
  actions.forEach((a, i) => {
    if (a.sect) return;
    const button = body.children[i];
    button.disabled = !!a.off;
    setText(button.querySelector("span"), a.off || a.text);
  });
}

const BULK_CHUNK = 500; // the most keys that /api/rooms/bulk and /api/rooms/favorite take in one request

/** Sends `keys` to a route that takes at most BULK_CHUNK of them: in several requests, in order, none is dropped. `body(chunk)` makes
 *  the body of each. Stops at the first failure (it is already in a toast). */
async function inChunks(path, keys, body) {
  for (let from = 0; from < keys.length; from += BULK_CHUNK) {
    if (!(await act(path, body(keys.slice(from, from + BULK_CHUNK))))) break;
  }
}

/** Switches monitoring on or off for the rooms that the page shows now. The request ALWAYS carries the keys: without them the
 *  program would take it for «all the rooms». More than BULK_CHUNK rooms go in several requests, in order, none is dropped. */
async function switchVisible(on, s) {
  const keys = (on ? s.shownOff : s.shownOn).map((r) => r.key);
  if (!keys.length) return;
  if (!on && !(await askConfirm({
    title: t("Turn off monitoring for the visible rooms?"),
    text: t("Monitoring will be turned off for {rooms} of {shown} visible.", { rooms: roomsOfWord(keys.length), shown: s.shown.length })
      + (s.shownRec.length ? ` ${t("Recordings in progress ({count}) will be closed properly and uploaded to Telegram.", { count: s.shownRec.length })}` : "")
      + ` ${t("You can restore it with the “Turn on monitoring for the visible rooms” button.")}`,
    ok: t("Turn off"), danger: true,
  }))) return;
  await inChunks("/api/rooms/bulk", keys, (chunk) => ({ action: on ? "start" : "stop", keys: chunk }));
}

async function runFavAction(id) {
  const s = favStats();
  if (id === "visible_on" || id === "visible_off") { await switchVisible(id === "visible_on", s); return; }
  if (id === "enable") { await act("/api/rooms/favorites", { mode: "enable" }); return; }
  if (id === "only" || id === "others_off") {
    const head = id === "only" && s.favsOff.length
      ? t("Monitoring will be turned on for the favorites ({count}) and off for the others ({others}).", { count: s.favsOff.length, others: s.othersOn.length })
      : t("Monitoring will be turned off for the others: {others}.", { others: s.othersOn.length });
    const tail = (s.othersRec.length ? ` ${t("Recordings in progress of the others ({count}) will be closed properly.", { count: s.othersRec.length })}` : "")
      + ` ${t("You can restore all the rooms with the “Start all” button.")}`;
    if (await askConfirm({ title: id === "only" ? t("Keep only the favorites?") : t("Turn off the non-favorites?"), text: head + tail, ok: t("Proceed"), danger: true })) {
      await act("/api/rooms/favorites", { mode: id });
    }
    return;
  }
  const mark = id === "mark";
  const keys = s.shown.filter((r) => !!r.favorite !== mark).map((r) => r.key);
  await inChunks("/api/rooms/favorite", keys, (chunk) => ({ keys: chunk, favorite: mark }));
}

export function initFavorites() {
  $("btnFav").addEventListener("click", () => { if (S.state) { renderFavDialog(); $("dlgFav").showModal(); } });
  $("favClose").addEventListener("click", () => $("dlgFav").close());
  $("favBody").addEventListener("click", (event) => {
    const button = event.target.closest("[data-act]");
    if (!button || button.disabled) return;
    $("dlgFav").close();
    runFavAction(button.dataset.act);
  });
}
