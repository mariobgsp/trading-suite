/* app.js — the single-page shell.
 * Every former route is a section here. A section loads when it comes near
 * the viewport (the plan is the only exception: it loads first), so opening
 * the page does not run seven pages' worth of work. The old .html routes
 * still exist and still work; internal links are routed to sections instead,
 * and every ticker link opens the same popup.
 */
"use strict";

import { initTheme } from "./theme.js";
import { initRefresh } from "./refresh.js";
import { initTickerModal, openTicker, closeTicker, tickerFromHash } from "./ticker-modal.js";
import { initTickerSearch } from "./ticker-search.js";
import { initOverview } from "./overview.js";
import { initTonight } from "./tonight.js";
import { initScanner } from "./scanner.js";
import { initIdeas } from "./ideas.js";
import { initBacktest } from "./backtest.js";
import { initMethod } from "./method.js";
import { initFlow } from "./flow.js";
import { initPaper } from "./paper.js";
import { esc, setHTML } from "./format.js";

/* data-section name -> renderer */
const SECTIONS = {
  overview: initOverview,
  tonight: initTonight,
  "cari-saham": initScanner,
  ideas: initIdeas,
  "uji-strategi": initBacktest,
  "cara-kerja": initMethod,
  "riset-teknikal": initFlow,
  "akun-latihan": initPaper,
};

/* old page -> the section that now carries it */
const PAGE_TO_SECTION = {
  "index.html": "overview",
  "scanner.html": "cari-saham",
  "ideas.html": "ideas",
  "backtest.html": "uji-strategi",
  "method.html": "cara-kerja",
  "flow.html": "riset-teknikal",
  "paper.html": "akun-latihan",
};

const NAV_IDS = ["hari-ini", "cari-saham", "ideas", "uji-strategi", "cara-kerja", "riset-teknikal", "akun-latihan"];
/* Anchors that live inside a lazily mounted section: the section must be
 * mounted before the anchor exists in the DOM. */
const ANCHOR_SECTION = { "daftar-pantau": "tonight", holdout: "cara-kerja" };
const mounted = new Set();
const pending = new Map();

function sectionFor(name) {
  return document.querySelector(`[data-section="${name}"]`);
}

function mountSection(name) {
  if (mounted.has(name)) return Promise.resolve();
  if (pending.has(name)) return pending.get(name);
  const sec = sectionFor(name);
  const slot = sec ? sec.querySelector("[data-slot]") : null;
  const render = SECTIONS[name];
  if (!sec || !slot || !render) return Promise.resolve();

  const work = Promise.resolve()
    .then(() => render(slot))
    .then(() => {
      mounted.add(name);
      sec.dataset.loaded = "true";
    })
    .catch((e) => {
      const message = e instanceof Error ? e.message : String(e);
      setHTML(
        slot,
        `<div class="card pad accent-left" style="border-left-color:var(--down)">
          <p class="eyebrow">Bagian ini gagal dimuat</p>
          <p class="fine dim" style="margin-top:6px;font-size:13px">Bagian lain tetap bisa dipakai. Coba muat ulang bagian ini setelah backend menjawab.</p>
          <p class="mono" style="margin-top:8px;font-size:11px;color:var(--text-ghost)">${esc(message)}</p>
          <button type="button" class="btn" data-retry-section style="margin-top:12px">Muat ulang bagian ini</button>
        </div>`,
      );
      slot.querySelector("[data-retry-section]")?.addEventListener("click", () => {
        setHTML(slot, '<p class="loading">Membaca ulang bagian ini…</p>');
        void mountSection(name);
      });
    })
    .finally(() => pending.delete(name));
  pending.set(name, work);
  return work;
}

function foldSections() {
  return [...document.querySelectorAll(".spa-fold[data-section]")];
}

function setExpanded(sec, open) {
  if (!sec || !sec.classList.contains("spa-fold")) return;
  const button = sec.querySelector("[data-fold]");
  const body = sec.querySelector("[data-slot]");
  if (!button || !body) return;
  sec.classList.toggle("is-open", open);
  button.setAttribute("aria-expanded", open ? "true" : "false");
  button.textContent = open ? "Tutup −" : "Buka ＋";
  if (open) {
    body.hidden = false;
    void mountSection(sec.dataset.section);
  } else {
    body.hidden = true;
  }
}

function syncFoldAll() {
  const button = document.querySelector("[data-fold-all]");
  if (!button) return;
  const anyClosed = foldSections().some(
    (sec) => sec.querySelector("[data-fold]")?.getAttribute("aria-expanded") !== "true",
  );
  button.textContent = anyClosed ? "Buka semua" : "Tutup semua";
  button.setAttribute("aria-label", anyClosed ? "Buka semua bagian" : "Tutup semua bagian");
}

function initFolds() {
  for (const sec of foldSections()) {
    const button = sec.querySelector("[data-fold]");
    button?.addEventListener("click", () => {
      setExpanded(sec, button.getAttribute("aria-expanded") !== "true");
      syncFoldAll();
    });
  }
  document.querySelector("[data-fold-all]")?.addEventListener("click", () => {
    const secs = foldSections();
    const anyClosed = secs.some(
      (sec) => sec.querySelector("[data-fold]")?.getAttribute("aria-expanded") !== "true",
    );
    for (const sec of secs) setExpanded(sec, anyClosed);
    syncFoldAll();
  });
  syncFoldAll();
}

function goTo(name, anchorId, behavior = "smooth") {
  closeTicker();
  const sec = sectionFor(name);
  if (sec?.classList.contains("spa-fold")) setExpanded(sec, true);
  syncFoldAll();
  return mountSection(name).then(() => {
    const anchor = anchorId ? document.getElementById(anchorId) : null;
    const target = anchor ?? document.getElementById(name) ?? sectionFor(name);
    if (target) target.scrollIntoView({ block: "start", behavior });
    const hash = anchorId ? `#${anchorId}` : `#${name}`;
    history.replaceState(null, "", hash);
  });
}

function resolveSectionFromId(id) {
  const el = document.getElementById(id);
  const owner = el?.closest("[data-section]");
  if (owner) return owner.dataset.section;
  if (ANCHOR_SECTION[id]) return ANCHOR_SECTION[id];
  if (SECTIONS[id] && sectionFor(id)) return id;
  return null;
}

function interceptLinks() {
  document.addEventListener("click", (ev) => {
    if (ev.defaultPrevented || ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
    const link = ev.target.closest("a[href]");
    if (!link || link.target === "_blank") return;
    const href = link.getAttribute("href") ?? "";
    if (!href || href.startsWith("mailto:") || href.startsWith("tel:")) return;

    // In-page anchors first: on /index.html the URL path is index.html for
    // every #section link, so the page-route map must not swallow them.
    if (href.startsWith("#")) {
      ev.preventDefault();
      const id = decodeURIComponent(href.slice(1));
      if (id.toLowerCase().startsWith("ticker=")) {
        void openTicker(id.slice(7));
        return;
      }
      const owner = resolveSectionFromId(id);
      if (owner) void goTo(owner, id);
      else {
        const el = document.getElementById(id);
        if (el) el.scrollIntoView({ block: "start", behavior: "smooth" });
      }
      return;
    }

    const url = new URL(link.href, window.location.href);
    if (url.origin !== window.location.origin) return;

    const file = url.pathname.split("/").pop() || "";
    if (file === "deep.html") {
      ev.preventDefault();
      const code = url.searchParams.get("ticker");
      if (code) void openTicker(code);
      else document.getElementById("ticker-q")?.focus();
      return;
    }
    if (file === "index.html") {
      ev.preventDefault();
      const id = url.hash ? decodeURIComponent(url.hash.slice(1)) : null;
      const owner = id ? resolveSectionFromId(id) : "overview";
      void goTo(owner ?? "overview", id);
      return;
    }
    const section = PAGE_TO_SECTION[file];
    if (section) {
      ev.preventDefault();
      void goTo(section, url.hash ? decodeURIComponent(url.hash.slice(1)) : null);
    }
  });
}

function initSpy() {
  const links = [...document.querySelectorAll(".tabs [data-nav]")];
  if (!links.length) return;
  let frame = 0;
  const paint = () => {
    frame = 0;
    const line = 150;
    let current = "hari-ini";
    for (const id of NAV_IDS) {
      const el = document.getElementById(id);
      if (el && el.getBoundingClientRect().top <= line) current = id;
    }
    for (const link of links) {
      const href = link.getAttribute("href") ?? "";
      if (href === `#${current}`) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    }
    const top = document.querySelector("[data-to-top]");
    if (top) top.hidden = window.scrollY < 700;
  };
  const schedule = () => {
    if (frame) return;
    frame = requestAnimationFrame(paint);
  };
  window.addEventListener("scroll", schedule, { passive: true });
  window.addEventListener("resize", schedule);
  paint();
  document.querySelector("[data-to-top]")?.addEventListener("click", () => {
    window.scrollTo({ top: 0, behavior: "smooth" });
    history.replaceState(null, "", window.location.pathname + window.location.search);
  });
}

function handleHash() {
  const code = tickerFromHash();
  if (code) {
    void openTicker(code, { hash: false });
    return;
  }
  const id = decodeURIComponent(window.location.hash.slice(1));
  if (!id) return;
  const owner = resolveSectionFromId(id);
  if (owner) void goTo(owner, id, "auto");
}

function initShortcuts() {
  document.addEventListener("keydown", (ev) => {
    if (ev.key !== "/" || ev.metaKey || ev.ctrlKey || ev.altKey) return;
    const tag = (ev.target?.tagName ?? "").toLowerCase();
    if (tag === "input" || tag === "textarea" || tag === "select" || ev.target?.isContentEditable) return;
    ev.preventDefault();
    document.getElementById("ticker-q")?.focus();
  });
}

initTheme();
initRefresh();
initTickerModal();
initTickerSearch();
interceptLinks();
initFolds();
initSpy();
initShortcuts();
// The summary is the page. Every other section mounts on its own Buka.
void mountSection("overview");
handleHash();
window.addEventListener("hashchange", () => {
  const code = tickerFromHash();
  if (code) void openTicker(code, { hash: false });
  else closeTicker();
});
