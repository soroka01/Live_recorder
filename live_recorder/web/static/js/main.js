// The entry of the page: wires the modules together and starts the polling. No page logic of its own.
import { $ } from "./dom.js";
import { S } from "./store.js";
import { initApi } from "./api.js";
import { initI18n, t } from "./i18n.js";
import { initDialogs } from "./dialogs.js";
import { initFavorites } from "./favorites.js";
import { initToolbar, setView } from "./toolbar.js";
import { closeDrawer, initDrawer } from "./drawer.js";
import { initFeed } from "./feed.js";
import { initPlayer } from "./player.js";
import { initWall } from "./wall.js";
import { initSettings } from "./settings.js";
import { initTheme } from "./theme.js";
import { initPoll, poll } from "./poll.js";
import { applyHash, initHash } from "./hash.js";

initI18n();
$("conn").textContent = t("connecting…");
initApi();
initDialogs();
initFavorites();
initToolbar();
initDrawer();
initFeed();
initPlayer();
initWall();
initTheme();
initSettings();
initPoll();
initHash();
document.addEventListener("keydown", (event) => {
  const typing = /INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName);
  if (event.key === "/" && !typing) { event.preventDefault(); $("search").focus(); }
  if (event.key === "Escape" && S.detail && !document.querySelector("dialog[open]")) closeDrawer();
});

setView(S.view);
poll().then(applyHash);
