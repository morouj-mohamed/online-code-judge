// hero-preview.js - the small OS Inspector card on the right of the home hero.
// Real numbers only: it reads /api/inspector/state (the same data as the
// Inspector page) every few seconds, and stops while the tab is hidden.

import { escapeHtml } from "./format.js";
import { icon } from "./icons.js";

const EVERY_MS = 3000;

export function startHeroPreview() {
  const root = document.querySelector(".hero-preview");
  if (!root) return;
  const live = root.querySelector(".js-hp-live");
  const workers = root.querySelector(".js-hp-workers");
  const queueText = root.querySelector(".js-hp-queue-text");
  const queueBar = root.querySelector(".js-hp-queue-bar");
  const iso = root.querySelector(".js-hp-iso");
  let timer = null;

  function render(s) {
    workers.innerHTML = s.workers.map((w) => {
      const busy = w.state === "busy";
      return `<li class="hp-worker" data-state="${busy ? "busy" : "idle"}"><span class="hp-dot"></span>Worker ${w.id}` +
        `<span class="hp-what">${busy ? `judging #${escapeHtml(w.submission_id)} · pid ${escapeHtml(w.child_pid ?? "…")}` : "idle"}</span></li>`;
    }).join("");
    const q = s.queue;
    queueText.textContent = `${q.length} / ${q.capacity}`;
    queueBar.style.setProperty("--fill", `${Math.min(100, (q.length / Math.max(1, q.capacity)) * 100)}%`);
    const i = s.isolation;
    const chips = [["chroot", i.chroot], ["uid drop", i.drop_privileges], ["seccomp", i.no_network], ["rlimits", true]];
    iso.innerHTML = chips.map(([name, on]) =>
      `<li data-on="${on}">${icon(on ? "check" : "x", { size: 12 })}${escapeHtml(name)}</li>`).join("");
    live.dataset.state = "open";
  }

  async function tick() {
    timer = null;
    if (document.hidden) return;
    try {
      const r = await fetch("/api/inspector/state", { headers: { Accept: "application/json" } });
      if (!r.ok) throw new Error(String(r.status));
      render(await r.json());
    } catch {
      live.dataset.state = "error";
    }
    timer = setTimeout(tick, EVERY_MS);
  }

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && !timer) tick();
  });
  tick();
}
