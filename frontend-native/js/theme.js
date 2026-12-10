/* theme.js — one theme: dark.
 * The suite used to follow the OS and offer Auto/Terang/Gelap. It now ships
 * a single dark palette, so this module only guarantees the class before any
 * page module paints and removes a stale toggle if one is still in the DOM.
 */
"use strict";

export function initTheme() {
  document.documentElement.classList.add("dark");
  for (const button of document.querySelectorAll("[data-theme-toggle]")) {
    button.remove();
  }
  try {
    localStorage.removeItem("ts-theme");
  } catch {
    /* storage disabled: the class above is enough */
  }
}
