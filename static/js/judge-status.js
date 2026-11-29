// judge-status.js - the small "judge status" chip: how many workers are busy
// and how long the queue is. It reads the PUBLIC counts (GET /api/judge/status)
// every few seconds; the live worker/queue events are for admins only.

import { api } from "./api.js";

const EVERY_MS = 4000;

export function startJudgeStatus(chip) {
  const dot = chip.querySelector(".dot");
  const text = chip.querySelector(".js-status-text");
  let timer = null;
  let stopped = false;

  function render(s) {
    dot.dataset.state = s.busy ? "busy" : "live";
    text.innerHTML = `Judge online <span class="sep" aria-hidden="true"></span>
      <span class="num">${Number(s.busy)}</span>/<span class="num">${Number(s.workers)}</span> workers busy
      <span class="sep" aria-hidden="true"></span> queue <span class="num">${Number(s.queued)}</span>`;
  }

  async function tick() {
    timer = null;
    if (stopped || document.hidden) return;
    try {
      const s = await api.judgeStatus();
      if (s.online) render(s);
      else { dot.dataset.state = "offline"; text.textContent = "Judge restarting…"; }
    } catch {
      dot.dataset.state = "offline";
      text.textContent = "Judge unreachable";
    }
    timer = setTimeout(tick, EVERY_MS);
  }

  document.addEventListener("visibilitychange", () => { if (!document.hidden && !timer && !stopped) tick(); });
  tick();
  return () => { stopped = true; clearTimeout(timer); };
}
