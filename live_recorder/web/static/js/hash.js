/* Links that open the page the way it was left: #open=<room key>&filter=recording&site=tango&view=list&q=text */
import { $ } from "./dom.js";
import { S, FILTERS, save, stateRoom } from "./store.js";
import { redraw, setView } from "./toolbar.js";
import { openDrawer } from "./drawer.js";

export function applyHash() {
  const params = new URLSearchParams(location.hash.slice(1));
  if (FILTERS.some((f) => f[0] === params.get("filter"))) { S.filter = params.get("filter"); save("filter", S.filter); }
  if (/^[a-z0-9_-]{1,32}$/.test(params.get("site") || "")) { S.site = params.get("site"); save("site", S.site); } // (a site no room has is dropped by the chips)
  if (params.get("fav")) { S.favOnly = params.get("fav") === "1"; save("fav", S.favOnly ? "1" : "0"); }
  if (params.get("view")) setView(params.get("view") === "list" ? "list" : "cards");
  if (params.get("q") != null) { S.query = params.get("q").trim().toLowerCase(); $("search").value = params.get("q"); }
  redraw(true);
  const open = params.get("open");
  if (open && S.state && stateRoom(open.toLowerCase())) openDrawer(open.toLowerCase());
}

export function initHash() {
  window.addEventListener("hashchange", applyHash);
}
