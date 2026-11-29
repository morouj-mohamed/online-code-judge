// hero-preview.js - the small "judge at work" card on the right of the home hero.
// Public numbers only (GET /api/judge/status: workers busy, queue length): the
// full Inspector, with pids, uids and limits, is for admins. Refreshed every few
// seconds, stopped while the tab is hidden.

import { api } from "./api.js";

const EVERY_MS = 3000;

export function startHeroPreview() {
  const root = document.querySelector(".hero-preview");
  if (!root) return;
  const live = root.querySelector(".js-hp-live");
  const workers = root.querySelector(".js-hp-workers");
  const queueText = root.querySelector(".js-hp-queue-text");
  const queueBar = root.querySelector(".js-hp-queue-bar");
  let timer = null;

  function render(s) {
    workers.innerHTML = Array.from({ length: Number(s.workers) }, (_, i) => {
      const busy = i < s.busy;
      return `<li class="hp-worker" data-state="${busy ? "busy" : "idle"}"><span class="hp-dot"></span>Worker ${i + 1}` +
        `<span class="hp-what">${busy ? "judging" : "idle"}</span></li>`;
    }).join("");
    queueText.textContent = `${Number(s.queued)} waiting`;
    queueBar.style.setProperty("--fill", `${Math.min(100, Number(s.queued))}%`);
    live.dataset.state = s.online ? "open" : "error";
  }

  async function tick() {
    timer = null;
    if (document.hidden) return;
    try {
      render(await api.judgeStatus());
    } catch {
      live.dataset.state = "error";
    }
    timer = setTimeout(tick, EVERY_MS);
  }

  document.addEventListener("visibilitychange", () => { if (!document.hidden && !timer) tick(); });
  tick();
}
