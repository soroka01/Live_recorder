// The language of the page. The texts in the markup and the scripts are English and are the KEYS of the Russian dictionary
// (i18n-ru.js): `t("Close")` is "Close" in English and "Закрыть" in Russian, and a text without a translation stays English.
//   - the markup marks its texts: `data-i` (the text of the element), `data-i-title`, `data-i-placeholder`, `data-i-aria-label`
//     (the value of the mark is the English text of that attribute); `applyLang()` writes them in the language of the page;
//   - the scripts call `t(text, {name: value})` ({name} is replaced) and `plural(count, "one|other")` (Russian: "one|few|many");
//   - the language is the viewer's saved choice (localStorage `live.lang`), else the program's own (the page carries it in
//     <meta name="lang">); `setLang()` saves a new choice, rewrites the markup and tells the modules that keep texts of their own
//     (`onLangChange`) to draw them again. api.js sends the language with every request (`X-Lang`): the texts that come from the
//     program (statuses, events, the refusal of an action) are in the language of the page too.
// A text that is built here is in the language at the moment it is built: whoever shows it for long redraws it on a change.
import { RU } from "./i18n-ru.js";

const LANGS = ["en", "ru"];
const DICTIONARIES = { ru: RU };
const STORAGE_KEY = "live.lang";
const TEXT_ATTRIBUTES = ["title", "placeholder", "aria-label"];

const meta = document.querySelector('meta[name="lang"]');
const PROGRAM_LANG = meta && LANGS.includes(meta.content) ? meta.content : "en";

function savedLang() {
  try {
    const saved = localStorage.getItem(STORAGE_KEY);
    return LANGS.includes(saved) ? saved : "";
  } catch { return ""; } // private mode: the choice is just not remembered
}

let LANG = savedLang() || PROGRAM_LANG;
const listeners = [];

export const getLang = () => LANG;

/** The text in the language of the page, with {name} replaced from `params`. A text that has no translation is shown as it is. */
export function t(text, params) {
  const dictionary = DICTIONARIES[LANG];
  let out = dictionary && Object.hasOwn(dictionary, text) ? dictionary[text] : text;
  if (params) out = out.replace(/\{(\w+)\}/g, (whole, name) => (Object.hasOwn(params, name) ? String(params[name]) : whole));
  return out;
}

/** The form of a word that goes with a count. `forms` is "one|other" in English; the dictionary gives Russian "one|few|many". */
export function plural(count, forms) {
  const dictionary = DICTIONARIES[LANG];
  const parts = (dictionary && Object.hasOwn(dictionary, forms) ? dictionary[forms] : forms).split("|");
  if (LANG === "ru" && parts.length === 3) {
    const n = Math.abs(count), last = n % 10, tail = n % 100;
    if (tail >= 11 && tail <= 14) return parts[2];
    return last === 1 ? parts[0] : last >= 2 && last <= 4 ? parts[1] : parts[2];
  }
  return count === 1 ? parts[0] : parts[parts.length - 1];
}

/** Calls `fn(code)` after the language of the page was changed (for what a module keeps drawn: it draws it again). */
export function onLangChange(fn) { listeners.push(fn); }

/** Writes the marked texts of the markup (or of `root`, a part of it that was just made) in the language of the page. */
function applyLang(root = document) {
  document.documentElement.lang = LANG;
  for (const el of root.querySelectorAll("[data-i]")) {
    if (el.dataset.i0 === undefined) el.dataset.i0 = el.textContent.trim(); // the English text is kept: a new language starts from it
    el.textContent = t(el.dataset.i0);
  }
  for (const attribute of TEXT_ATTRIBUTES) {
    for (const el of root.querySelectorAll(`[data-i-${attribute}]`)) el.setAttribute(attribute, t(el.getAttribute(`data-i-${attribute}`)));
  }
  for (const button of root.querySelectorAll("[data-lang]")) {
    const on = button.dataset.lang === LANG;
    button.classList.toggle("on", on);
    button.setAttribute("aria-pressed", String(on));
  }
}

export function setLang(code) {
  if (!LANGS.includes(code) || code === LANG) return;
  LANG = code;
  try { localStorage.setItem(STORAGE_KEY, code); } catch { /* the choice is just not remembered */ }
  applyLang();
  for (const fn of listeners) {
    try { fn(code); } catch (error) { console.error("language change failed:", error); }
  }
}

export function initI18n() {
  applyLang();
  for (const button of document.querySelectorAll("[data-lang]")) button.addEventListener("click", () => setLang(button.dataset.lang));
}
