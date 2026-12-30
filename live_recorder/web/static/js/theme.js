// The light/dark choice (remembered; without a choice the system's one is used).
import { $ } from "./dom.js";
import { load, save } from "./store.js";

export function initTheme() {
  const root = document.documentElement;
  if (load("theme", "")) root.dataset.theme = load("theme", "");
  $("btnTheme").addEventListener("click", () => {
    const current = root.dataset.theme || (matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark");
    root.dataset.theme = current === "light" ? "dark" : "light";
    save("theme", root.dataset.theme);
  });
}
