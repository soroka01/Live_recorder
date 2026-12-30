// The confirmation dialog and the "add a room" dialog.
import { $ } from "./dom.js";
import { post, refresh } from "./api.js";
import { toast } from "./toast.js";
import { t } from "./i18n.js";

/** Asks and answers true (confirmed) or false (cancelled). There is ONE dialog: a question asked while it is open (a second press
 *  of the same button) is refused with false, it neither changes the open question nor throws. */
export function askConfirm({ title, text, ok = t("Yes"), danger = false }) {
  const dlg = $("dlgConfirm");
  if (dlg.open) return Promise.resolve(false);
  return new Promise((resolve) => {
    $("cTitle").textContent = title;
    $("cText").textContent = text || "";
    const button = $("cOk");
    button.textContent = ok;
    button.value = "ok";
    button.classList.toggle("danger-solid", danger);
    dlg.returnValue = "";
    try {
      dlg.showModal();
    } catch { // not possible to open it now: the same as a refusal
      resolve(false);
      return;
    }
    dlg.addEventListener("close", () => resolve(dlg.returnValue === "ok"), { once: true });
    $("cCancel").focus();
  });
}

export function openAdd() {
  $("addError").hidden = true;
  $("formAdd").reset();
  $("dlgAdd").showModal();
  $("addInput").focus();
}

export function initDialogs() {
  $("cCancel").addEventListener("click", () => $("dlgConfirm").close("cancel"));
  $("addCancel").addEventListener("click", () => $("dlgAdd").close());
  $("formAdd").addEventListener("submit", async (event) => {
    event.preventDefault();
    const submit = $("addOk");
    if (submit.getAttribute("aria-busy") === "true") return; // adding goes on (a Tango name takes seconds): a second press would only answer that the room is there already
    submit.setAttribute("aria-busy", "true");
    try {
      const result = await post("/api/rooms/add", { input: $("addInput").value, name: $("addName").value, favorite: $("addFav").checked });
      $("dlgAdd").close();
      toast(result.message);
      refresh();
    } catch (error) {
      $("addError").textContent = error.message;
      $("addError").hidden = false;
    } finally {
      submit.removeAttribute("aria-busy");
    }
  });
}
