// The Telegram panel: the account line, the counters, the notes and the transfers in progress.
import { $, h, setText } from "./dom.js";
import { S } from "./store.js";
import { fmtEta, fmtSize } from "./format.js";
import { act, api } from "./api.js";
import { askConfirm } from "./dialogs.js";
import { toast } from "./toast.js";
import { t } from "./i18n.js";

// The state of the upload account: [the colour of the dot, the text (written when it is asked for)].
const TG_STATES = {
  disabled: ["warn", () => t("Uploading is off")],
  not_configured: ["bad", () => t("Telegram is not configured")],
  starting: ["warn", () => t("Connecting…")],
  offline: ["warn", () => t("No connection, reconnecting…")],
  unauthorized: ["bad", () => t("Not signed in to the account: restart the program and sign in with the QR code")],
  error: ["bad", () => t("Error")],
  stopped: ["warn", () => t("Stopped")],
};

function stat(label, value, cls = "") {
  return h("span", { class: `stat ${cls}` }, label, h("b", { text: String(value) }));
}

async function openBacklog() {
  try {
    const b = await api("/api/backlog");
    if (!b.backlog_files && !b.failed_files) { toast(t("No backlogged or failed recordings")); return; }
    const lines = [];
    if (b.backlog_files) lines.push(t("Recordings closed earlier: {count}, {size} in total.", { count: b.backlog_files, size: fmtSize(b.backlog_bytes) }));
    if (b.failed_files) lines.push(t("Upload failed after all attempts: {count}, {size} in total.", { count: b.failed_files, size: fmtSize(b.failed_bytes) }));
    lines.push("", t("They will be uploaded to Telegram after the fresh recordings.") + " " + (b.delete_after_upload
      ? t("Each file will be deleted from disk permanently (not to the recycle bin) once its upload is confirmed.") : t("The files stay on disk.")));
    if (await askConfirm({ title: t("Upload the backlog?"), text: lines.join("\n"), ok: t("Upload"), danger: !!b.delete_after_upload })) {
      act("/api/backlog/send");
    }
  } catch (error) {
    toast(error.message, true);
  }
}

// The counters are built once and only their numbers and `hidden` change: the "backlog" button must not be replaced
// under a pointer or a focus every time the state arrives (a new language makes them again).
let tgChips = null;
/** The language changed: the counters are made again with their new words (the next render does it). */
export function resetTelegram() { tgChips = null; }
function renderTelegramChips(u) {
  if (!tgChips) {
    const button = h("button", { class: "stat info", type: "button", title: t("Upload the backlog") }, t("backlog"), h("b"));
    button.addEventListener("click", openBacklog);
    tgChips = [
      ["pending", stat(t("to upload"), 0, "info")], ["uploaded", stat(t("uploaded"), 0)], ["uncertain", stat(t("unconfirmed"), 0, "warn")],
      ["failed", stat(t("errors"), 0, "bad")], ["cut_off", stat(t("cut off"), 0)], ["deleted", stat(t("deleted from disk"), 0)], ["backlog", button],
    ];
    $("tgChips").replaceChildren(...tgChips.map(([, el]) => el));
  }
  const on = u.state === "ready" || u.active;
  const shown = {
    pending: on, uploaded: on, uncertain: on && u.uncertain, failed: on && u.failed, cut_off: on && u.cut_off,
    deleted: on && u.delete_mode, backlog: on && (u.backlog || u.failed),
  };
  const value = { pending: u.pending + u.uploading, uploaded: u.uploaded, uncertain: u.uncertain, failed: u.failed, cut_off: u.cut_off, deleted: u.deleted, backlog: u.backlog };
  for (const [id, el] of tgChips) {
    el.hidden = !shown[id];
    setText(el.querySelector("b"), String(value[id]));
  }
}

const MIN_ETA_SPEED = 1000; // bytes per second: slower than this the estimate means nothing (a stall, the first moments of a transfer)

/** "about 3 min left" for a transfer in progress; "" when the size or the speed is not known (or it is nearly nothing). */
function transferEta(transfer) {
  if (!(transfer.total > 0) || !(transfer.sent >= 0) || transfer.sent >= transfer.total || !(transfer.speed >= MIN_ETA_SPEED)) return "";
  const eta = fmtEta((transfer.total - transfer.sent) / transfer.speed);
  return eta ? t("about {time} left", { time: eta }) : "";
}

function transferRow(transfer) {
  const eta = transferEta(transfer);
  const speed = transfer.speed ? ` · ${t("{n} MB/s", { n: (transfer.speed / 1e6).toFixed(1) })}` : "";
  return h("div", { class: "transfer" },
    h("div", { class: "row" },
      h("span", { class: "name", text: transfer.name, title: transfer.name }),
      h("span", { class: "fig", text: `${Math.round(transfer.fraction * 100)}% · ${fmtSize(transfer.sent)} / ${fmtSize(transfer.total)}${speed}${transfer.stage === "send" ? ` · ${t("uploading…")}` : ""}` })),
    h("div", { class: "progress" }, h("i", { style: { width: `${(transfer.fraction * 100).toFixed(1)}%` } })),
    eta ? h("div", { class: "eta", text: eta }) : null);
}

export function renderTelegram() {
  const state = S.state;
  const u = state.uploads;
  const line = $("tgLine");
  line.replaceChildren();
  let level = "ok", text;
  if (u.state === "ready") {
    text = `${u.account || t("account")}${u.group ? ` ${t("→ “{group}”", { group: u.group })}` : ""}`;
  } else {
    const known = TG_STATES[u.state];
    [level, text] = known ? [known[0], known[1]()] : ["warn", u.state];
  }
  line.append(h("span", { class: `dot ${level}` }), h("span", { text }));
  if (u.premium && u.state === "ready") line.append(h("span", { class: "pill", text: "Premium" }));
  if (state.bot) line.append(h("span", { class: "pill", text: t("bot {name}", { name: state.bot }), title: t("Telegram control bot") }));
  renderTelegramChips(u);
  const note = $("tgNote");
  const notes = [];
  if (u.note && u.state !== "ready") notes.push(u.note);
  if (u.delete_mode) notes.push(t("Files are deleted from disk permanently once the upload is confirmed."));
  note.hidden = notes.length === 0;
  note.textContent = notes.join(" ");
  $("transfers").replaceChildren(...u.transfers.map(transferRow));
}
