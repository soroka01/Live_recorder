// The short messages in the corner: a stack of up to four, the newest at the bottom. A click closes one.
import { $, h } from "./dom.js";
import { t } from "./i18n.js";

const MAX_TOASTS = 4; // more at once collapse: the oldest goes
const toastMs = (message, bad) => Math.min(10000, (bad ? 5000 : 3000) + 50 * message.length); // longer text, longer to read; an error stays longer

export function toast(message, bad = false) {
  message = String(message ?? "");
  if (!message) return;
  const box = $("toasts");
  const kind = bad ? "toast bad" : "toast";
  let el = [...box.children].find((x) => x.className === kind && x.textContent === message);
  if (el) { // the same message again (a poll that keeps failing): it stays, its time starts over, no copy is added
    clearTimeout(el.timer);
  } else {
    el = h("div", { class: kind, role: bad ? "alert" : "status", title: t("Click to close"), text: message });
    el.addEventListener("click", () => { clearTimeout(el.timer); el.remove(); });
    box.append(el);
    while (box.children.length > MAX_TOASTS) { clearTimeout(box.firstElementChild.timer); box.firstElementChild.remove(); }
  }
  el.timer = setTimeout(() => el.remove(), toastMs(message, bad));
}
