/* overview.js — the "hari ini" strip above the full plan.
 * One fetch (/api/plan), the verdict, three counts, and the watchlist as
 * clickable chips. Every chip opens the same ticker popup the rest of the
 * page uses; nothing here computes a number the backend did not send.
 */
"use strict";

import { api } from "./api.js";
import { esc, GATE_LABEL, idr, pct, setHTML } from "./format.js";
import { bandCopy, verdictCopy } from "./present.js";
import { REFRESH_EVENT } from "./refresh.js";
import { washoutLine } from "./washout.js";

const TIME = new Intl.DateTimeFormat("id-ID", { hour: "2-digit", minute: "2-digit" });
const DATE = new Intl.DateTimeFormat("id-ID", { day: "numeric", month: "long", year: "numeric" });

function dateText(value) {
  if (!value) return "—";
  const parsed = new Date(`${value}T00:00:00`);
  return Number.isNaN(parsed.getTime()) ? String(value) : DATE.format(parsed);
}

function kpi(label, value, sub) {
  return `<div class="today-kpi">
    <div class="k">${esc(label)}</div>
    <div class="v tabular">${esc(value)}</div>
    <div class="s">${esc(sub)}</div>
  </div>`;
}

function chip(item, kind) {
  const blocked =
    item.blocked_by === "breakout"
      ? "di bawah high 40 sesi"
      : item.blocked_by
        ? GATE_LABEL[item.blocked_by] ?? item.blocked_by
        : null;
  const distance =
    item.distance_pct != null
      ? `${item.distance_pct > 0 ? "+" : ""}${item.distance_pct.toFixed(2)}% · ${blocked ?? "menunggu"}`
      : blocked ?? `${item.gates_passed ?? "—"}/${item.gates_total ?? "—"} kondisi`;
  const price = item.close != null ? idr(item.close) : item.entry_ref != null ? idr(item.entry_ref) : "—";
  return `<a class="watch-chip ${kind}" href="deep.html?ticker=${encodeURIComponent(item.ticker)}" title="Buka detail ${esc(item.ticker)}">
    <b>${esc(item.ticker)}</b>
    <span class="tabular">${esc(price)}</span>
    <small>${esc(distance)}</small>
  </a>`;
}

function render(root, plan) {
  const v = plan.verdict ?? {};
  const band = bandCopy(plan.regime?.band);
  const decision = verdictCopy(v.state);
  const candidates = plan.candidates ?? [];
  const watchlist = plan.watchlist ?? [];
  const stale = v.state === "DATA_UNSAFE";
  const tone = stale ? "var(--down)" : band.tone;
  const loaded = TIME.format(new Date());

  return setHTML(
    root,
    `<section class="today card accent-left" style="border-left-color:${tone}" aria-live="polite">
      <div class="today-main">
        <div class="today-id">
          <p class="eyebrow">Kondisi pasar · data ${esc(plan.as_of ? dateText(plan.as_of) : plan.session_label ?? "—")}</p>
          <div class="today-verdict">
            <span class="dot" style="background:${tone}" aria-hidden></span>
            <span class="font-display today-title" style="color:${tone}">${esc(band.label)}</span>
          </div>
          <p class="today-decision"><span class="today-state">Metode utama</span> <b style="color:${decision.tone}">${esc(decision.title)}</b> <span class="today-state">${esc(v.state ?? "—")}</span></p>
          ${washoutLine(plan)}
          <p class="mono today-meta">${idr(plan.regime?.universe_size ?? 0)} saham di daftar · entry ${esc(dateText(plan.next_session))} · dibaca ${esc(loaded)}</p>
          ${stale ? `<p class="fine" style="margin-top:8px;color:var(--down)">Semua tiket ditahan sampai data diperbaiki.</p>` : ""}
        </div>
        <div class="today-kpis">
          ${kpi("Di atas MA200", pct(plan.regime?.breadth, 0), `${idr(plan.regime?.universe_size ?? 0)} saham`)}
          ${kpi("Kandidat utama", String(candidates.length), candidates.length ? "ada di rencana" : "tanpa tiket")}
          ${kpi("Daftar pantau", String(watchlist.length), watchlist.length ? "lihat di bawah" : "kosong")}
        </div>
      </div>
      <div class="today-watch">
        <p class="eyebrow">Daftar pantau hari ini <a href="#daftar-pantau" class="today-jump">buka daftar lengkap ↓</a></p>
        <div class="watch-chips">
          ${candidates.map((c) => chip(c, "up")).join("")}
          ${watchlist.map((w) => chip(w, "wait")).join("")}
          ${candidates.length + watchlist.length === 0 ? `<span class="fine">Tidak ada nama di daftar pantau pada sesi ini. Metodenya sedang menahan diri — itu jawabannya, bukan aplikasi yang kosong.</span>` : ""}
        </div>
      </div>
    </section>`,
  );
}

function backendDown(root, message) {
  setHTML(
    root,
    `<div class="card pad accent-left" style="border-left-color:var(--down)">
      <p class="eyebrow">Ringkasan belum bisa dibaca</p>
      <p class="fine dim" style="margin-top:6px;font-size:13px">Backend belum menjawab. Jalankan <code class="mono">./trading-suite run</code> lalu tekan Perbarui data.</p>
      <p class="mono" style="margin-top:8px;font-size:11px;color:var(--text-ghost)">${esc(message)}</p>
    </div>`,
  );
}

export async function initOverview(root) {
  const load = async () => {
    try {
      const plan = await api.getCached("/api/plan", { ttl: 60_000 });
      render(root, plan);
    } catch (e) {
      backendDown(root, e instanceof Error ? e.message : String(e));
    }
  };
  window.addEventListener(REFRESH_EVENT, () => void load());
  await load();
}
