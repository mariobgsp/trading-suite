/* ticker-search.js — the header search. Codes come from /api/scanner
 * (already cached by the scanner section); choosing one opens the ticker
 * popup. No navigation, no second source of truth.
 */
"use strict";

import { api } from "./api.js";
import { esc, idr, setHTML } from "./format.js";
import { openTicker } from "./ticker-modal.js";

let rows = null;
let loading = null;
let matches = [];
let active = -1;

async function universe() {
  if (rows) return rows;
  if (!loading) {
    loading = api
      .getCached("/api/scanner", { ttl: 600_000 })
      .then((payload) => {
        rows = (payload.rows ?? []).slice().sort((a, b) => b.rs_rating - a.rs_rating);
        return rows;
      })
      .catch(() => {
        rows = [];
        return rows;
      })
      .finally(() => {
        loading = null;
      });
  }
  return loading;
}

function paint(input, drop, query) {
  if (!drop) return;
  const needle = query.trim().toUpperCase();
  if (!rows) {
    setHTML(drop, `<li class="searchempty">Membaca daftar saham…</li>`);
    drop.hidden = false;
    return;
  }
  const source = needle
    ? rows.filter((r) => r.ticker.includes(needle))
    : rows.slice(0, 8);
  matches = source
    .sort((a, b) => a.ticker.length - b.ticker.length || b.rs_rating - a.rs_rating)
    .slice(0, 8);
  active = -1;
  if (!matches.length) {
    setHTML(drop, `<li class="searchempty">Tidak ada kode yang cocok.</li>`);
    drop.hidden = false;
    return;
  }
  setHTML(
    drop,
    matches
      .map(
        (r, i) => `<li>
          <button type="button" role="option" data-code="${esc(r.ticker)}" data-index="${i}">
            <span class="searchcode">${esc(r.ticker)}</span>
            <span class="searchmeta"><span class="tabular">${idr(r.close)}</span><span>RS ${esc(r.rs_rating)}</span></span>
          </button>
        </li>`,
      )
      .join(""),
  );
  drop.hidden = false;
  drop.querySelectorAll("[data-code]").forEach((b) =>
    b.addEventListener("click", () => choose(b.getAttribute("data-code"))),
  );
}

function choose(code) {
  if (!code) return;
  const drop = document.getElementById("ticker-drop");
  const input = document.getElementById("ticker-q");
  if (drop) {
    drop.hidden = true;
    setHTML(drop, "");
  }
  if (input) {
    input.value = code;
    input.setAttribute("aria-expanded", "false");
    input.blur();
  }
  matches = [];
  active = -1;
  void openTicker(code);
}

function highlight(items) {
  items.forEach((el, i) => el.setAttribute("aria-selected", i === active ? "true" : "false"));
}

export function initTickerSearch() {
  const input = document.getElementById("ticker-q");
  const drop = document.getElementById("ticker-drop");
  const form = document.getElementById("ticker-search");
  if (!input || !drop || !form) return;

  const open = async (query) => {
    input.setAttribute("aria-expanded", "true");
    await universe();
    paint(input, drop, query);
  };
  const close = () => {
    input.setAttribute("aria-expanded", "false");
    drop.hidden = true;
  };

  input.addEventListener("focus", () => void open(input.value));
  input.addEventListener("input", () => void open(input.value));
  input.addEventListener("keydown", (ev) => {
    const items = [...drop.querySelectorAll("[data-code]")];
    if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
      if (!items.length) return;
      ev.preventDefault();
      active = ev.key === "ArrowDown" ? (active + 1) % items.length : (active - 1 + items.length) % items.length;
      highlight(items);
      items[active]?.focus();
      return;
    }
    if (ev.key === "Escape") {
      close();
      input.blur();
      return;
    }
    if (ev.key === "Enter") {
      ev.preventDefault();
      if (active >= 0 && items[active]) choose(items[active].getAttribute("data-code"));
      else if (input.value.trim()) choose(input.value.trim().toUpperCase());
    }
  });
  drop.addEventListener("keydown", (ev) => {
    if (ev.key !== "Escape") return;
    close();
    input.focus();
  });
  input.addEventListener("blur", () => {
    // The click on a suggestion has to land before the list goes away.
    window.setTimeout(() => {
      if (!drop.contains(document.activeElement)) close();
    }, 150);
  });
  form.addEventListener("submit", (ev) => {
    ev.preventDefault();
    if (input.value.trim()) choose(input.value.trim().toUpperCase());
  });
  document.addEventListener("click", (ev) => {
    if (!form.contains(ev.target)) close();
  });
}
