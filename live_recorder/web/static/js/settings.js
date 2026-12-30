// The settings window "⚙ Settings": the whitelisted settings of config.json, only what was changed goes back, and a saved change
// waits for a restart (the banner above the tiles says so). The program decides what is allowed; the checks here only mirror it.
import { $, h } from "./dom.js";
import { api, post } from "./api.js";
import { askConfirm } from "./dialogs.js";
import { restartProgram } from "./actions.js";
import { toast } from "./toast.js";
import { t } from "./i18n.js";

// The dangerous way of a switch is asked about when the changes are saved (not when the switch is touched): `when` is that value,
// `confirm()` the question (written when it is asked, in the language of the page then).
const RISKY_CONFIRM = {
  "telegram.delete_after_upload": {
    when: true,
    confirm: () => ({
      title: t("Delete files after upload?"), ok: t("Turn on"), danger: true,
      text: t("The file will be deleted from disk right after its delivery to Telegram is confirmed, not moved to the recycle bin. It cannot be restored."),
    }),
  },
  "tango.enabled": {
    when: false,
    confirm: () => ({
      title: t("Turn off Tango?"), ok: t("Turn off"), danger: true,
      text: t("The Tango rooms will stay in the list, but after the restart they will not be checked or recorded."),
    }),
  },
};
const FAVORITES_KEY = "disk.favorites_only_free_gb";
const RESERVE_KEY = "disk.min_free_gb";

let data = null; // the last answer of GET /api/settings
let busy = false; // a save is in flight
const rows = new Map(); // key -> { field, row, input, error, server } (server: the program's own complaint, until the field is touched)

function rangeText(f) {
  if (f.min != null && f.max != null && !f.min_exclusive) return t("from {min} to {max}", { min: f.min, max: f.max });
  return [
    f.min != null ? (f.min_exclusive ? t("greater than {value}", { value: f.min }) : t("at least {value}", { value: f.min })) : "",
    f.max != null ? t("at most {value}", { value: f.max }) : "",
  ].filter(Boolean).join(` ${t("and")} `);
}

/** The value of a field's control, or the complaint: the same rules as the program's (a number is a finite number in its bounds). */
function readField(f, input) {
  if (f.type === "bool") return { value: input.checked };
  if (f.type === "choice") return f.options.some((o) => o.value === input.value) ? { value: input.value } : { error: t("Choose a value from the list") };
  const text = input.value.trim();
  if (!text) return { error: t("Enter a number") };
  const number = Number(text);
  if (!Number.isFinite(number)) return { error: t("Enter an ordinary finite number") };
  if (f.type === "int" && !Number.isInteger(number)) return { error: t("Enter a whole number") };
  const below = f.min != null && (f.min_exclusive ? number <= f.min : number < f.min);
  if (below || (f.max != null && number > f.max)) return { error: t("The value must be {range}", { range: rangeText(f) }) };
  return { value: number };
}

/** Looks at every control: marks the changed rows, shows the complaints, enables "Save". Returns the changes ({key: value}). */
function evaluate() {
  const changes = {}, values = {};
  let invalid = false;
  for (const [key, r] of rows) {
    if (!r.field.editable) continue;
    const read = readField(r.field, r.input);
    r.problem = read.error || "";
    if (read.error) { invalid = true; continue; }
    values[key] = read.value;
    if (read.value !== r.field.value) changes[key] = read.value;
  }
  const favorites = rows.get(FAVORITES_KEY);
  if (favorites && favorites.field.editable && (FAVORITES_KEY in changes || RESERVE_KEY in changes) && !favorites.problem) { // the early stage: 0, or above the reserve
    const early = values[FAVORITES_KEY], reserve = RESERVE_KEY in values ? values[RESERVE_KEY] : rows.get(RESERVE_KEY).field.value;
    if (early && reserve <= 0) favorites.problem = t("Works only with the guard on: set the reserve above 0 or set this to 0");
    else if (early && early <= reserve) favorites.problem = t("Must be above the reserve or equal to 0: change both values at once");
    invalid = invalid || !!favorites.problem;
  }
  for (const [key, r] of rows) {
    const text = r.problem || r.server;
    r.error.textContent = text;
    r.error.hidden = !text;
    r.input.setAttribute("aria-invalid", text ? "true" : "false");
    r.row.classList.toggle("dirty", key in changes || !!r.problem);
  }
  $("setSave").disabled = invalid || busy || !Object.keys(changes).length;
  return changes;
}

const optionName = (f, value) => (f.options.find((o) => o.value === value) || { label: value }).label; // (the names of the choices are not translated)
const defaultText = (f) => (f.type === "bool" ? (f.default ? t("on") : t("off")) : f.type === "choice" ? optionName(f, f.default) : `${f.default}${f.unit ? ` ${f.unit}` : ""}`);

function buildRow(f) {
  const id = `set_${f.key.replace(/\W/g, "_")}`;
  const input = f.type === "bool"
    ? h("input", { type: "checkbox", id, class: "switch", role: "switch", disabled: !f.editable, "aria-describedby": `${id}_hint` })
    : f.type === "choice"
      ? h("select", { id, disabled: !f.editable, "aria-describedby": `${id}_hint` }, ...f.options.map((o) => h("option", { value: o.value, text: o.label })))
      : h("input", {
        type: "number", id, inputmode: f.type === "int" ? "numeric" : "decimal", step: f.type === "int" ? "1" : "any", min: f.min, max: f.max,
        disabled: !f.editable, "aria-describedby": `${id}_hint`,
      });
  if (f.type === "bool") input.checked = !!f.value; else input.value = String(f.value);
  const error = h("p", { class: "form-error set-error", id: `${id}_err`, role: "alert", hidden: true });
  const record = { field: f, input, error, server: "", problem: "" };
  record.row = h("div", { class: `set-row${f.risky ? " risky" : ""}${f.editable ? "" : " blocked"}`, "data-key": f.key },
    h("label", { class: "set-name", for: id }, f.label, f.risky ? h("span", { class: "risk-badge", text: t("careful") }) : null),
    h("span", { class: "set-control" }, input, f.unit ? h("span", { class: "set-unit", text: f.unit }) : null),
    h("small", { class: "set-hint", id: `${id}_hint` }, f.hint, " ", // the explanation, then why the field is unavailable (if it is), then the default
      f.editable ? null : h("span", { class: "set-blocked", text: t("Not available: {reason}.", { reason: f.blocked }) }),
      f.editable ? null : " ", h("span", { class: "set-default", text: t("Default: {value}.", { value: defaultText(f) }) })),
    error);
  input.addEventListener("input", () => { record.server = ""; $("setError").hidden = true; evaluate(); });
  rows.set(f.key, record);
  return record.row;
}

function render() {
  rows.clear();
  $("setBody").replaceChildren(...data.groups.map((g) => h("fieldset", { class: "set-group" },
    h("legend", { text: g.title }), ...g.fields.map(buildRow))));
  $("setNote").hidden = data.exists;
  $("setNote").textContent = t("There is no config.json yet: the default values are shown, the file will be created when you save.");
  showFormError(data.problem ? t("{problem}. This file cannot be edited on the dashboard: fix it manually.", { problem: data.problem }) : "", false);
  evaluate();
}

function showFormError(text, reload) {
  $("setError").textContent = text;
  $("setError").hidden = !text;
  $("setReload").hidden = !reload;
}

function showRestartBanner(on) {
  $("restartBanner").hidden = !on;
}

async function loadSettings() {
  data = await api("/api/settings");
  showRestartBanner(data.restart_pending);
  render();
}

async function openSettings(button) {
  const dlg = $("dlgSettings");
  if (dlg.open) return;
  if (button) button.setAttribute("aria-busy", "true");
  try {
    await loadSettings();
  } catch (error) {
    toast(error.message, true);
    return;
  } finally {
    if (button) button.removeAttribute("aria-busy");
  }
  dlg.showModal();
  const first = [...rows.values()].find((r) => r.field.editable);
  (first ? first.input : $("setCancel")).focus();
}

/** Anything touched and not saved (a value that is not valid yet counts too). */
function isDirty() {
  evaluate();
  return [...rows.values()].some((r) => r.row.classList.contains("dirty"));
}

async function requestClose() {
  const dlg = $("dlgSettings");
  if (isDirty() && !(await askConfirm({ title: t("Close without saving?"), text: t("The changed values will be lost."), ok: t("Close"), danger: true }))) {
    if (!dlg.open) dlg.showModal(); // (a browser may close the window on Esc although it was asked not to, when the page has had no click yet)
    return;
  }
  dlg.close();
}

function failed(error) {
  const details = error.details || {};
  const key = details.key;
  const r = key ? rows.get(key) : null;
  if (r && r.field.editable) {
    r.server = error.message; // (shown at the field; the window's own line stays empty)
    showFormError("", false);
    evaluate();
    r.input.focus();
    return;
  }
  showFormError(error.message, error.status === 409);
  if (error.status === 409) $("setError").scrollIntoView({ block: "nearest" });
}

async function save(event) {
  event.preventDefault();
  const changes = evaluate();
  if (busy || !Object.keys(changes).length || $("setSave").disabled) return;
  for (const [key, ask] of Object.entries(RISKY_CONFIRM)) {
    if (key in changes && changes[key] === ask.when && !(await askConfirm(ask.confirm()))) return;
  }
  busy = true;
  $("setSave").setAttribute("aria-busy", "true");
  showFormError("", false);
  try {
    const result = await post("/api/settings", { version: data.version, changes });
    data.version = result.version;
    for (const [key, value] of Object.entries(result.values || {})) { // (what the program took; a key this window does not show is just not remembered)
      const saved = rows.get(key);
      if (saved) saved.field.value = value;
    }
    showRestartBanner(result.restart_pending || result.restart_needed);
    $("dlgSettings").close();
    toast(result.message);
  } catch (error) {
    failed(error);
  } finally {
    busy = false;
    $("setSave").removeAttribute("aria-busy");
    evaluate();
  }
}

export function initSettings() {
  $("btnSettings").addEventListener("click", (event) => openSettings(event.currentTarget));
  $("setCancel").addEventListener("click", requestClose);
  $("setClose").addEventListener("click", requestClose);
  $("formSettings").addEventListener("submit", save);
  $("setReload").addEventListener("click", async () => {
    try { await loadSettings(); } catch (error) { showFormError(error.message, true); }
  });
  $("dlgSettings").addEventListener("cancel", (event) => { // Esc: a window with unsaved changes asks first
    if (isDirty()) { event.preventDefault(); requestClose(); }
  });
  $("btnRestartNow").addEventListener("click", (event) => restartProgram(event.currentTarget));
  api("/api/settings").then((answer) => showRestartBanner(answer.restart_pending)).catch(() => { /* the banner just stays hidden */ });
}
