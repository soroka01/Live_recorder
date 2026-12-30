// The program's JSON interface. Every request has a timeout: a frozen program must show up as a failed request, never as a
// request that never ends.
import { enc } from "./dom.js";
import { getLang } from "./i18n.js"; // (a line of its own: tests/test_i18n.py looks for it)
import { t } from "./i18n.js";
import { TOKEN } from "./store.js";
import { toast } from "./toast.js";

const API_TIMEOUT_MS = 30000; // the default: reads of the log, the files, the backlog, the state of a live view
export const POLL_TIMEOUT_MS = 10000; // the state request is the heartbeat of the page
const ACTION_TIMEOUT_MS = 60000; // actions take the program's lock and may touch the disk: never shorter than the program needs

export async function api(path, { method = "GET", body, timeout = API_TIMEOUT_MS } = {}) {
  let response;
  try {
    response = await fetch(path, {
      method,
      headers: { "X-Live-Token": TOKEN, "X-Lang": getLang(), ...(body !== undefined ? { "Content-Type": "application/json" } : {}) },
      body: body !== undefined ? JSON.stringify(body) : undefined,
      cache: "no-store",
      signal: AbortSignal.timeout(timeout),
    });
  } catch (error) {
    throw error && error.name === "TimeoutError" ? new Error(t("The program is not responding")) : error;
  }
  let data = null;
  try { data = await response.json(); } catch { /* not JSON */ }
  if (response.status === 403) {
    // the program was restarted: this page holds an old token, a fresh page gets a new one
    if (!sessionStorage.getItem("live.reloaded")) {
      try { sessionStorage.setItem("live.reloaded", "1"); } catch { /* ignore */ }
      location.reload();
    }
    throw new Error(t("The page is out of date: reload it"));
  }
  if (!response.ok || (data && data.ok === false)) { // (the status and the whole answer ride along: the settings window puts a refusal at its field)
    throw Object.assign(new Error((data && data.error) || t("Error {status}", { status: response.status })), { status: response.status, details: data || {} });
  }
  return data;
}

export function post(path, body) {
  return api(path, { method: "POST", body: body || {}, timeout: ACTION_TIMEOUT_MS });
}

// After an action the page asks for the state at once. poll.js says how (api.js cannot import it: poll renders the page).
let refreshHook = () => {};
export function setRefresh(fn) { refreshHook = fn; }
export function refresh() { refreshHook(); }

const inFlight = new Set(); // the actions that wait for their answer, by what they are: the address and the body

/** Runs an action and tells how it went in a toast. While an action is in flight the same one (the same address and body: the
 *  room is in the address) is not started again: a second press changes nothing. The `button` that was pressed says aria-busy until
 *  the answer comes (it is not disabled: a disabled button would drop the keyboard focus). Returns true when the action succeeded. */
export async function act(path, body, { onDone, button } = {}) {
  const id = `${path} ${JSON.stringify(body ?? null)}`;
  if (inFlight.has(id)) return false;
  inFlight.add(id);
  if (button) button.setAttribute("aria-busy", "true");
  let done = false;
  try {
    const result = await post(path, body);
    done = true;
    if (result.message) toast(result.message);
    if (onDone) onDone(result);
  } catch (error) {
    toast(error.message, true);
  } finally {
    inFlight.delete(id);
    if (button) button.removeAttribute("aria-busy");
  }
  refresh();
  return done;
}

/** Why a live view of the room does not play ("" when the program has nothing to say). */
export async function previewError(key) {
  try { return (await api(`/api/preview/${enc(key)}/status`)).error || ""; } catch { return ""; }
}

export function initApi() {
  window.addEventListener("load", () => setTimeout(() => { try { sessionStorage.removeItem("live.reloaded"); } catch { /* ignore */ } }, 5000));
}
