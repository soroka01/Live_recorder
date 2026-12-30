// The "last recordings" list of the room panel: asked for every 6 s while the panel is open and the tab is visible.
import { $, h, enc } from "./dom.js";
import { S, FILE_STATE } from "./store.js";
import { fmtDateTime, fmtSize } from "./format.js";
import { api } from "./api.js";
import { t } from "./i18n.js";

let filesTimer = 0;
let filesSig = "";

function fileRow(f) {
  const [label, kind] = f.state === "uploaded" && f.local === "deleted" ? [t("uploaded, the file is deleted from disk"), "ok"]
    : FILE_STATE[f.state] ? [FILE_STATE[f.state][0](), FILE_STATE[f.state][1]] : [f.state, ""];
  return h("div", { class: "file-row" },
    h("span", { class: "fn", text: f.name, title: f.name }),
    h("span", { class: "fm", text: `${fmtDateTime(f.mtime)} · ${fmtSize(f.size)}` }),
    h("span", { class: `fs ${kind}`, text: label + (f.error && f.state !== "uploaded" ? ` · ${f.error}` : "") }));
}

async function loadFiles() {
  const key = S.detail;
  if (!key || document.hidden) return; // (a tab nobody sees asks for nothing; initFiles asks once when it is shown again)
  try {
    const { files } = await api(`/api/rooms/${enc(key)}/files`);
    if (key !== S.detail) return; // another room was opened meanwhile
    const box = $("drFiles");
    const sig = JSON.stringify(files);
    if (sig === filesSig && box.dataset.key === key) return;
    filesSig = sig;
    box.dataset.key = key;
    box.hidden = !files.length;
    box.replaceChildren(...(files.length ? [h("h3", { text: t("Latest recordings") }), ...files.map(fileRow)] : []));
  } catch { /* the connection indicator already says so */ }
}

/** The language changed: the list is written again in it (the next look at the folder does it). */
export function resetFiles() {
  filesSig = "";
  loadFiles();
}

/** The panel opened (newRoom: for another room than before). */
export function watchFiles(newRoom) {
  if (newRoom) { filesSig = ""; $("drFiles").hidden = true; }
  clearInterval(filesTimer);
  loadFiles();
  filesTimer = setInterval(loadFiles, 6000);
}
export function unwatchFiles() {
  clearInterval(filesTimer);
}
export function initFiles() {
  document.addEventListener("visibilitychange", () => { if (!document.hidden) loadFiles(); });
}
