/* refresh.js — the "Perbarui data" header button.
 * Port of frontend-web/src/components/RefreshButton.tsx: one backend job,
 * poll its status, then tell every reader to re-read via the
 * "plan:refreshed" DOM event (port of lib/refresh.ts signalRefreshDone).
 */
"use strict";

import { api } from "./api.js";

export const REFRESH_EVENT = "plan:refreshed";

export function signalRefreshDone() {
  if (typeof window !== "undefined") window.dispatchEvent(new Event(REFRESH_EVENT));
}

const POLL_START_MS = 2_000;
const POLL_MAX_MS = 8_000;
const MAX_POLL_MS = 25 * 60_000;

function fmtLabel(job, running) {
  if (running && job && job.names_total > 0) {
    return `Memperbarui ${job.names_checked}/${job.names_total}`;
  }
  if (running) return "memulai…";
  if (job && job.state === "done") return `selesai · ${job.session_after ?? ""}`;
  return "Perbarui data";
}

/** Wire every [data-refresh] cluster on the page. */
export function initRefresh() {
  for (const root of document.querySelectorAll("[data-refresh]")) {
    const btn = root.querySelector("[data-refresh-btn]");
    const bar = root.querySelector("[data-refresh-bar]");
    const stopBtn = root.querySelector("[data-refresh-stop]");
    const flag = root.querySelector("[data-refresh-flag]");
    const err = root.querySelector("[data-refresh-err]");
    if (!btn) continue;

    let job = null;
    let stopped = false;
    let startedAt = 0;

    const paint = () => {
      const running = job && job.state === "running";
      btn.disabled = !!running;
      btn.innerHTML = "";
      const dots = document.createTextNode(running ? "⋯ " : "⟳ ");
      btn.append(dots, document.createTextNode(fmtLabel(job, running)));
      if (bar) {
        const pct =
          running && job && job.names_total > 0
            ? Math.min(100, (job.names_checked / job.names_total) * 100)
            : 0;
        bar.style.width = `${pct}%`;
      }
      if (stopBtn) stopBtn.hidden = !running;
      if (flag) {
        if (!running && job && job.degraded) {
          flag.hidden = false;
          flag.textContent = `${job.names_failed} gagal`;
          flag.title =
            `${job.names_failed} dari ${job.names_total} saham tidak bisa diperbarui: ` +
            `${(job.failed_sample || []).join(", ")}`;
        } else {
          flag.hidden = true;
        }
      }
    };

    const showError = (message) => {
      if (!err) return;
      err.hidden = false;
      err.textContent = "gagal memperbarui";
      err.title = message;
    };

    async function poll(id) {
      let delay = POLL_START_MS;
      while (!stopped) {
        await new Promise((r) => setTimeout(r, delay));
        delay = Math.min(delay * 1.5, POLL_MAX_MS);
        if (stopped) return;
        if (Date.now() - startedAt > MAX_POLL_MS) {
          showError("the refresh did not finish in time");
          return;
        }
        if (document.hidden) continue; // background tab: wait, don't burn polls
        try {
          job = await api.get(`/api/plan/refresh/${id}`);
          paint();
          if (job.state === "running") continue;
          if (job.state === "done") {
            // A refresh changes the bars under every section, not just the
            // plan; drop the whole memory cache so each reader re-fetches.
            api.invalidate();
            signalRefreshDone();
          }
          return;
        } catch (e) {
          showError(e instanceof Error ? e.message : "the refresh stopped answering");
          return;
        }
      }
    }

    btn.addEventListener("click", async () => {
      if (err) err.hidden = true;
      try {
        job = await api.post("/api/plan/refresh", {});
        startedAt = Date.now();
        stopped = false;
        paint();
        if (job.state === "running") void poll(job.id);
        else if (job.state === "done") {
          api.invalidate();
          signalRefreshDone();
        }
      } catch (e) {
        showError(e instanceof Error ? e.message : "could not start the refresh");
      }
    });

    if (stopBtn) {
      stopBtn.addEventListener("click", async () => {
        if (!job) return;
        try {
          await api.post(`/api/plan/refresh/${job.id}/cancel`, {});
        } catch {
          /* the poll loop exits on its own */
        }
      });
    }

    window.addEventListener("pagehide", () => {
      stopped = true;
    });
    paint();
  }
}
