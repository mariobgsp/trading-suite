/* washout.js — the measured bearish-regime signal, rendered.
 * The backend owns every number (app/plan/washout.py). This module only lays
 * it out: an always-visible line on the summary strip, a panel in the plan
 * fold, and a compact card inside the ticker popup.
 */
"use strict";

import { esc, fmtPct, idr, pct } from "./format.js";

const rp = (v) => (v == null ? "—" : `Rp ${idr(v)}`);
const signed = (v, digits = 1) => `${Number(v) >= 0 ? "+" : ""}${Number(v).toFixed(digits)}%`;

function tone(w) {
  if (!w) return "var(--text-ghost)";
  if (w.withheld) return "var(--down)";
  return (w.signals ?? []).length ? "var(--up)" : "var(--gold)";
}

function label(w) {
  if (!w) return "—";
  if (w.withheld) return "ditahan data";
  return (w.signals ?? []).length ? "sinyal aktif" : "menunggu breakout";
}

function signalChip(s) {
  const g = s.geometry ?? {};
  const level = g.entry_ref != null ? idr(g.entry_ref) : "—";
  return `<a class="washout-chip" href="deep.html?ticker=${encodeURIComponent(s.ticker)}" title="Buka detail ${esc(s.ticker)}">
    <b>${esc(s.ticker)}</b>
    <span class="tabular">${esc(level)}</span>
    <small>+${Number(s.breakout_pct).toFixed(2)}% tembus high</small>
  </a>`;
}

/** One line on the always-visible summary strip. */
export function washoutLine(plan) {
  const w = plan?.washout;
  if (!w) return "";
  const hits = w.signals ?? [];
  const near = (w.near_misses ?? []).length;
  if (hits.length) {
    return `<p class="today-washout">
      <span class="today-state">${w.withheld ? "Kandidat alternatif" : "Sinyal alternatif"}</span>
      <span style="display:inline-flex;flex-wrap:wrap;gap:6px">${hits.map(signalChip).join("")}</span>
      <span class="fine">${w.withheld ? "data belum aman — belum bisa dieksekusi." : "bukan metode utama."}</span>
    </p>`;
  }
  return `<p class="today-washout">
    <span class="today-state">Sinyal alternatif</span>
    <span class="fine">belum ada saham yang menembus high 40 sesi.${near ? ` ${near} nama dalam 3% dari pemicu.` : ""}</span>
  </p>`;
}

function signalCard(s, withheld) {
  const g = s.geometry ?? {};
  const price = (v) => (v == null ? "—" : idr(v));
  return `<article class="washout-signal">
    <header>
      <a class="font-display washout-ticker" href="deep.html?ticker=${encodeURIComponent(s.ticker)}">${esc(s.ticker)}</a>
      <span class="pill" style="color:var(--up);background:var(--up-dim)">+${Number(s.breakout_pct).toFixed(2)}% tembus high</span>
    </header>
    <p class="fine">Target ${signed(s.target_pct)} · stop ${signed(-s.stop_pct)} · tahan ${s.hold_bars} sesi. Target lebih dekat dari stop; win rate yang diukur lebih tinggi. Sinyal beli, bukan short.</p>
    <div class="washout-levels">
      <div><span>Entry</span><b>${price(g.entry_ref)}</b></div>
      <div><span>Target</span><b style="color:var(--up)">${price(g.target_price)}</b></div>
      <div><span>Stop</span><b style="color:var(--down)">${price(g.stop_price)}</b></div>
      <div><span>Ukuran</span><b>${rp(g.position_idr)}</b></div>
      <div><span>Risiko</span><b>${rp(g.max_loss_idr)}</b></div>
    </div>
    ${withheld ? `<p class="fine" style="color:var(--down)">Kandidat, bukan tiket: pemeriksaan data belum lolos.</p>` : ""}
    <a class="washout-open" href="deep.html?ticker=${encodeURIComponent(s.ticker)}">Buka detail ${esc(s.ticker)} →</a>
  </article>`;
}

/** The full panel inside the plan fold. */
export function washoutPanel(plan) {
  const w = plan?.washout;
  if (!w) return "";
  const ev = w.evidence ?? {};
  const hits = w.signals ?? [];
  const near = w.near_misses ?? [];
  const ex = ev.executed_exit ?? null;
  const t = tone(w);
  return `<section class="card washout accent-left" style="border-left-color:${t};margin-top:24px">
    <div class="pad">
      <div class="washout-head">
        <div>
          <p class="eyebrow">Sinyal alternatif · aturan terukur</p>
          <h2 class="washout-title">Beli setelah pasar jatuh dalam</h2>
        </div>
        <span class="badge" style="color:${t};border-color:color-mix(in srgb, currentColor 30%, transparent)">${esc(label(w))}</span>
      </div>
      <p class="washout-lede">
        Metode utama menahan diri saat pasar jatuh dalam. Studi mengukur satu aturan beli
        untuk kondisi ini: saham yang menembus high 40 sesi saat pasar jatuh dalam.
        Di data studi, hasilnya positif, tetapi lebih lemah daripada metode utama. Ini
        sinyal alternatif, bukan jaminan.
      </p>
      ${w.withheld ? `<p class="washout-warn"><b>Data belum aman.</b> Kandidat di bawah belum bisa dieksekusi.</p>` : ""}
      ${hits.length
        ? `<div class="washout-signals">${hits.map((s) => signalCard(s, w.withheld)).join("")}</div>`
        : `<p class="fine dim" style="margin-top:12px">Belum ada saham yang menembus high 40 sesi pada sesi ini. Aturannya menunggu breakout berikutnya.</p>`}
      ${near.length ? `<div class="washout-near">
        <p class="eyebrow">Hampir memicu · dalam 3% dari high 40 sesi</p>
        <div class="watch-chips">${near.map((n) => `<a class="watch-chip wait" href="deep.html?ticker=${encodeURIComponent(n.ticker)}"><b>${esc(n.ticker)}</b><span class="tabular">${idr(n.close)}</span><small>${Number(n.distance_pct).toFixed(2)}%</small></a>`).join("")}</div>
      </div>` : ""}
      <details class="fold washout-evidence">
        <summary>Angka, exit yang dipakai, dan batasnya</summary>
        <div class="washout-stats">
          <div><span>Menang</span><b>${pct(ev.win_rate, 1)}</b></div>
          <div><span>Rata-rata / transaksi</span><b>${fmtPct(ev.avg_ret_pct)}</b></div>
          <div><span>Transaksi</span><b>${idr(ev.trades)}</b></div>
          <div><span>Periode uji</span><b>${ev.folds ?? "—"} dari 6</b></div>
          <div><span>Target studi</span><b style="color:var(--gold)">80% menang / +5% — belum tercapai</b></div>
          ${ex ? `<div><span>Exit yang dipakai</span><b>${idr(ex.trades)} trade · ${pct(ex.win_rate, 1)} · ${fmtPct(ex.avg_ret_pct)}</b></div>` : ""}
        </div>
        <p class="fine" style="margin-top:12px">
          Sumber: <span class="mono">${esc(ev.source ?? "—")}</span>.
          Biaya pulang-pergi ${Number(w.rule?.cost_pct ?? 0.5).toFixed(2)}% sudah masuk.
          ${ex && (ex.folds ?? []).length === 1 ? "Semua transaksi dengan exit ini berada di satu periode uji, jadi hasilnya terkonsentrasi — bukan properti enam periode." : ""}
          Aturan ini belum mencapai target utama studi (80% menang dan +5% per transaksi).
          Tidak ada jaminan; ini hasil terukur, bukan ramalan.
        </p>
        <p class="fine" style="margin-top:8px">
          Aturan: ${esc(w.rule?.entry ?? "—")} · ${esc(w.rule?.exit ?? "—")}
        </p>
      </details>
    </div>
  </section>`;
}

/** Compact card for the ticker popup, or an empty string when not a signal. */
export function washoutDetail(plan, code) {
  const w = plan?.washout;
  const s = (w?.signals ?? []).find((row) => row.ticker === code);
  if (!w || !s) return "";
  const g = s.geometry ?? {};
  return `<section class="card washout accent-left" style="margin-top:12px;border-left-color:${tone(w)};padding:16px">
    <div class="washout-head">
      <div>
        <p class="eyebrow">Sinyal alternatif · ${esc(label(w))}</p>
        <p class="fine dim" style="margin-top:4px">Breakout high 40 sesi saat pasar washout. Sinyal alternatif, bukan metode utama.</p>
      </div>
      <span class="pill" style="color:${tone(w)};background:color-mix(in srgb, currentColor 10%, transparent)">+${Number(s.breakout_pct).toFixed(2)}%</span>
    </div>
    <div class="washout-levels" style="margin-top:12px">
      <div><span>Entry</span><b>${idr(g.entry_ref)}</b></div>
      <div><span>Target ${signed(s.target_pct)}</span><b style="color:var(--up)">${idr(g.target_price)}</b></div>
      <div><span>Stop ${signed(-s.stop_pct)}</span><b style="color:var(--down)">${idr(g.stop_price)}</b></div>
      <div><span>Tahan</span><b>${s.hold_bars} sesi</b></div>
      <div><span>Ukuran</span><b>${rp(g.position_idr)}</b></div>
      <div><span>Risiko</span><b>${rp(g.max_loss_idr)}</b></div>
    </div>
    ${w.withheld ? `<p class="fine" style="margin-top:10px;color:var(--down)">Data belum aman: kandidat ini belum bisa dieksekusi.</p>` : ""}
  </section>`;
}
