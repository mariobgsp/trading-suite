/* ideas.js — Trade Ideas: the plan's names, why they fired, and the details.
 * One fetch (`/api/ideas`); the cards expand in place. Numbers and sentences
 * both come from the backend, so the page cannot invent a reason.
 */
"use strict";

import { api } from "./api.js";
import { esc, idr, pct, pctRaw, setHTML } from "./format.js";
import { section } from "./present.js";
import { REFRESH_EVENT } from "./refresh.js";

const state = { payload: null, error: null, filter: "all" };

const HEADER = `
  <header class="page-head">
    <p class="eyebrow">Trade ideas · rencana, bukan rekomendasi</p>
    <h1 class="page-title">Ideas</h1>
    <p class="lede">
      Nama yang lolos rantai aturan hari ini, nama yang sedang menunggu pemicu,
      dan buku latihan. Setiap kartu membawa <b>kenapa</b> dan <b>detail</b> yang
      bisa diperiksa — bukan skor karangan.
    </p>
  </header>`;

const STATUS = {
  ready: ["Siap", "var(--up)", "var(--up-dim)"],
  waiting: ["Menunggu", "var(--gold)", "rgba(149,100,0,.12)"],
  open: ["Terbuka", "var(--blue)", "rgba(37,107,235,.12)"],
  closed: ["Selesai", "var(--text-ghost)", "var(--panel-3)"],
};

function badge(status) {
  const [label, color, bg] = STATUS[status] || STATUS.closed;
  return `<span class="pill" style="color:${color};background:${bg};border-color:${color}">${esc(label)}</span>`;
}

function money(value) {
  return value == null ? "—" : `Rp${idr(value)}`;
}

function qualityBlock(quality) {
  if (!quality) return "";
  const checks = (quality.checks || [])
    .map(
      (check) => `
      <li class="idea-check ${check.passed ? "ok" : "no"}">
        <i>${check.passed ? "✓" : "×"}</i>
        <span>${esc(check.label)}</span>
        <small>${esc(check.text)}</small>
      </li>`,
    )
    .join("");
  return `
    <div class="idea-quality">
      <div class="idea-grade">${esc(quality.grade)} <small>${quality.score}/5</small></div>
      <ul class="idea-checks">${checks}</ul>
    </div>`;
}

function level(label, value, tone = "") {
  return `
    <div class="idea-level">
      <span>${esc(label)}</span>
      <b class="${tone}">${value}</b>
    </div>`;
}

function gateValue(gate, value) {
  if (value == null) return "—";
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  const unit = String(gate.unit || "");
  if (unit.includes("share of universe")) return `${(n * 100).toFixed(1)}%`;
  if (unit.includes("%")) return `${n.toFixed(2)}%`;
  if (unit.includes("percentile")) return n.toFixed(1);
  return n.toFixed(2);
}

function gateTable(gates) {
  if (!gates || !gates.length) return "";
  return `
    <table class="tbl idea-gates">
      <thead><tr><th>Kondisi</th><th>Nilai</th><th>Ambang</th><th>Sejak</th></tr></thead>
      <tbody>
        ${gates
          .map((gate) => {
            const held = gate.history ? `${gate.history.held_sessions} sesi` : "—";
            return `<tr>
              <td><span class="idea-dot ${gate.passed ? "ok" : "no"}"></span>${esc(gate.label)}</td>
              <td class="mono">${gateValue(gate, gate.value)}</td>
              <td class="mono">${gateValue(gate, gate.threshold)}</td>
              <td class="mono">${esc(held)}</td>
            </tr>`;
          })
          .join("")}
      </tbody>
    </table>`;
}

function details(idea) {
  const d = idea.details || {};
  const g = d.geometry || {};
  const reason = (idea.why || {}).reason || {};
  const history = reason.history || [];
  const levels = d.levels || {};
  return `
    <details class="idea-details">
      <summary>Kenapa &amp; detail</summary>
      <div class="idea-detail-grid">
        <div>
          <h4>Rantai aturan</h4>
          ${gateTable((idea.why || {}).gates)}
          ${qualityBlock((idea.why || {}).quality)}
        </div>
        <div>
          <h4>Ukuran tiket</h4>
          <ul class="idea-list">
            <li><span>Entry</span><b>${money(idea.entry)}</b></li>
            <li><span>Stop</span><b style="color:var(--down)">${money(idea.stop)}</b></li>
            <li><span>Target</span><b style="color:var(--up)">${money(idea.target)}</b></li>
            <li><span>Reward / risk</span><b>${g.reward_risk == null ? "—" : `${g.reward_risk.toFixed(2)} : 1`}</b></li>
            <li><span>Size (rule)</span><b>${money(g.position_idr)}</b></li>
            <li><span>Risk</span><b>${money(g.max_loss_idr)}</b></li>
            <li><span>Hold max</span><b>${g.hold_bars == null ? "—" : `${g.hold_bars} sesi`}</b></li>
            <li><span>Biaya bolak-balik</span><b>${g.friction ? `${g.friction.total_pct}% <small style="color:var(--text-ghost)">(studi ${g.friction.study_model_pct}%)</small>` : "0.50%"}</b></li>
          </ul>
          ${
            d.ar
              ? `<p class="fine mono">AR: ${esc(String(d.ar.down_price ?? "—"))} – ${esc(String(d.ar.up_price ?? "—"))} · tick ${esc(String(d.ar.tick_idr ?? "—"))}</p>`
              : ""
          }
          ${
            levels.trigger != null
              ? `<p class="fine mono">Pemicu: ${money(levels.trigger)} (${pctRaw(levels.to_trigger_pct)} dari harga).</p>`
              : ""
          }
        </div>
      </div>
      ${
        history.length
          ? `<h4 style="margin-top:18px">Jejak 12 sesi</h4>
             <div class="idea-run">${history
               .map(
                 (point) =>
                   `<span title="${esc(point.session)}">${point.gates_passed}/${point.gates_total}</span>`,
               )
               .join("")}</div>
             <p class="fine">Tiap angka adalah jumlah kondisi yang benar pada sesi itu;
             yang terakhir adalah kondisi yang ditampilkan di atas.
             ${reason.entry_basis ? esc(reason.entry_basis) : ""}</p>`
          : ""
      }
      ${
        (d.risks || []).length
          ? `<h4 style="margin-top:18px">Risiko</h4>
             <ul class="idea-risks">${d.risks.map((risk) => `<li>${esc(risk)}</li>`).join("")}</ul>`
          : ""
      }
      ${
        (d.evidence || {}).caveat
          ? `<p class="fine" style="margin-top:14px">${esc(d.evidence.caveat)}</p>`
          : ""
      }
    </details>`;
}

function card(idea) {
  const status = idea.status;
  const pnl = idea.pnl_pct;
  const tone = pnl == null ? "" : pnl >= 0 ? "up" : "down";
  return `
    <article class="card idea" data-status="${esc(status)}">
      <div class="idea-head">
        <div>
          <a class="idea-ticker" href="deep.html?ticker=${encodeURIComponent(idea.ticker)}">${esc(idea.ticker)}</a>
          <span class="idea-name">${esc(idea.name || "")}</span>
        </div>
        <div class="idea-head-right">${badge(status)} ${
          (idea.why || {}).quality
            ? `<span class="pill">Grade ${esc(idea.why.quality.grade)}</span>`
            : ""
        }</div>
      </div>
      <div class="idea-levels">
        ${level("Entry", money(idea.entry))}
        ${level("Stop", money(idea.stop), "down")}
        ${level("Target", money(idea.target), "up")}
        ${level("Terakhir", money(idea.last))}
        ${level("R / R", idea.reward_risk == null ? "—" : `${idea.reward_risk.toFixed(2)} : 1`)}
        ${level("P/L", pnl == null ? "—" : pctRaw(pnl), tone)}
      </div>
      <p class="idea-why">${esc((idea.why || {}).summary || "")}</p>
      ${details(idea)}
    </article>`;
}

function summary(p) {
  const d = p.detection;
  const detection = d
    ? `Diukur pada ${d.baseline_signals} sinyal studi: semua <b>${pct(d.baseline_win_rate)}</b>
       menang, yang lolos konfirmasi <b>${pct(d.confirmed_win_rate)}</b>
       (${d.confirmed_signals} sinyal, ${d.uplift_win_rate >= 0 ? "+" : ""}${(d.uplift_win_rate * 100).toFixed(1)} poin).
       Terkonfirmasi = close strength + tidak extended + RS ≥95. Entry di open berikutnya; exit 13/35/95.`
    : "Laporan akurasi belum dibangun; jalankan sync atau skrip detection_report.";
  return `
    <div class="card pad idea-summary">
      <div>
        <p class="eyebrow">Kenapa ide ini muncul</p>
        <p class="idea-summary-copy">${detection}</p>
      </div>
      <div class="idea-summary-counts">
        <span><b>${p.counts.ready}</b> siap</span>
        <span><b>${p.counts.waiting}</b> menunggu</span>
        <span><b>${p.counts.open}</b> terbuka</span>
        <span><b>${p.confirmed}</b> terkonfirmasi</span>
      </div>
    </div>`;
}

function render(root) {
  const p = state.payload;
  if (!p) return;
  const list = p.ideas.filter((idea) => {
    if (state.filter === "all") return true;
    if (state.filter === "confirmed") return !!((idea.why || {}).quality || {}).confirmed;
    return idea.status === state.filter;
  });
  const filters = ["all", "confirmed", "ready", "waiting", "open", "closed"];
  const label = (key) =>
    key === "all"
      ? `Semua (${p.ideas.length})`
      : key === "confirmed"
        ? `Terkonfirmasi (${p.confirmed})`
        : `${STATUS[key][0]}`;
  const buttons = filters
    .map(
      (key) =>
        `<button type="button" class="chip ${state.filter === key ? "on" : ""}" data-filter="${key}">
          ${label(key)}
        </button>`,
    )
    .join("");
  const empty =
    p.ideas.length === 0
      ? `<p class="card pad mono" style="color:var(--text-faint)">Tidak ada ide yang lolos rantai hari ini. Itu jawaban, bukan kegagalan — daftar pantau ada di halaman Hari ini.</p>`
      : list.length === 0
        ? `<p class="card pad mono" style="color:var(--text-faint)">Tidak ada ide dengan status itu.</p>`
        : `<div class="idea-grid">${list.map(card).join("")}</div>`;
  const verdict = p.verdict || {};
  const alert =
    verdict.state === "DATA_UNSAFE"
      ? `<div class="card pad idea-alert"><b>Data tidak aman — tidak ada tiket.</b>
           <span>${esc(verdict.headline || "")} ${esc(verdict.detail || "")}</span></div>`
      : "";
  setHTML(
    root,
    `${HEADER}${section({ id: "ideas", title: "Sesi " + esc(p.session_label || p.as_of || ""), subtitle: "Satu baris per nama; expand untuk kenapa dan detail.", body: alert + summary(p) + `<div class="chips" style="margin:18px 0">${buttons}</div>` + empty })}`,
  );
  for (const button of root.querySelectorAll("[data-filter]")) {
    button.addEventListener("click", () => {
      state.filter = button.getAttribute("data-filter");
      render(root);
    });
  }
}

export async function initIdeas(root) {
  const load = async () => {
    setHTML(root, `<p class="loading">Membaca ide dan buktinya…</p>`);
    try {
      const asOf = new URLSearchParams(window.location.search).get("as_of");
      const path = asOf ? `/api/ideas?as_of=${encodeURIComponent(asOf)}` : "/api/ideas";
      state.payload = await api.getCached(path, { ttl: 60_000 });
      state.error = null;
    } catch (e) {
      state.error = e instanceof Error ? e.message : String(e);
      setHTML(
        root,
        `${HEADER}<p class="card pad mono" style="color:var(--down)">Ide tidak bisa dibaca: ${esc(state.error)}</p>`,
      );
      return;
    }
    render(root);
  };
  window.addEventListener(REFRESH_EVENT, () => void load());
  await load();
}
