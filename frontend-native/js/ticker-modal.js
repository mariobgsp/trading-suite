/* ticker-modal.js — one ticker, opened over the page.
 * The content is rendered by deep.js's renderDeepTicker, the exact function
 * the deep.html page uses, so the popup cannot drift from the full page.
 * Entry points: any deep.html?ticker= link, the header search, #ticker=CODE.
 */
"use strict";

import { disposeDeepChart, renderDeepTicker } from "./deep.js";
import { esc, setHTML } from "./format.js";

let dialog = null;
let body = null;
let codeEl = null;
let fullLink = null;
let sequence = 0;

function readHashCode() {
  const hash = window.location.hash.slice(1);
  if (!hash) return null;
  if (hash.toLowerCase().startsWith("ticker=")) return decodeURIComponent(hash.slice(7)).toUpperCase();
  return null;
}

export function initTickerModal() {
  if (dialog) return;
  dialog = document.getElementById("ticker-dialog");
  if (!dialog) return;
  body = dialog.querySelector("[data-tdialog-body]");
  codeEl = dialog.querySelector("#tdialog-code");
  fullLink = dialog.querySelector("[data-tdialog-full]");
  const closeButton = dialog.querySelector("[data-tdialog-close]");
  if (closeButton) closeButton.addEventListener("click", () => closeTicker());

  // Clicking the backdrop (the dialog element itself, outside the panel)
  // closes; clicks inside the panel bubble from descendants instead.
  dialog.addEventListener("click", (ev) => {
    if (ev.target === dialog) closeTicker();
  });
  dialog.addEventListener("close", () => {
    sequence++;
    disposeDeepChart();
    document.documentElement.classList.remove("dialog-open");
    if (body) setHTML(body, "<p class=\"loading\">Pilih saham untuk melihat detail.</p>");
    history.replaceState(null, "", window.location.pathname + window.location.search);
  });
}

export function closeTicker() {
  if (!dialog) return;
  if (dialog.open) dialog.close();
}

export function tickerFromHash() {
  return readHashCode();
}

export async function openTicker(rawCode, opts = {}) {
  const code = String(rawCode ?? "").trim().toUpperCase();
  if (!code) return;
  if (!dialog) initTickerModal();
  if (!dialog) return;

  const seq = ++sequence;
  if (codeEl) codeEl.textContent = code;
  if (fullLink) fullLink.href = `deep.html?ticker=${encodeURIComponent(code)}`;
  if (!dialog.open) {
    dialog.showModal();
    document.documentElement.classList.add("dialog-open");
  }
  if (body) body.scrollTop = 0;

  // Fresh host per open: a slow request for the previous ticker can finish
  // into a detached node instead of overwriting the ticker now on screen.
  const host = document.createElement("div");
  host.className = "tdialog-ticker";
  if (body) body.replaceChildren(host);
  setHTML(host, `<p class="loading">Membaca ${esc(code)} — profil, rantai aturan, kasus fundamental, chart, arus dana, dan berita.</p>`);

  if (opts.hash !== false) {
    history.replaceState(null, "", `#ticker=${encodeURIComponent(code)}`);
  }

  try {
    await renderDeepTicker(host, code);
  } catch (e) {
    if (seq !== sequence || !host.isConnected) return;
    setHTML(
      host,
      `<div class="card pad accent-left" style="border-left-color:var(--down)">
        <p class="eyebrow">Detail ${esc(code)} gagal dimuat</p>
        <p class="fine dim" style="margin-top:6px;font-size:13px">Coba lagi setelah backend menjawab. Pesan dari server:</p>
        <p class="mono" style="margin-top:8px;font-size:11px;color:var(--text-ghost)">${esc(e instanceof Error ? e.message : String(e))}</p>
      </div>`,
    );
  }
}
