// page-status.js - the public, read-only judge view.
//  * GET /api/judge/status: counts only (queue length, busy workers).
//  * the lifecycle of one of YOUR OWN submissions, from
//    GET /api/submissions/<id>?events=1, which for students carries step names
//    and harmless facts only (no pids, uids, limits or isolation settings).

import { api, describeError } from "./api.js";
import { boot } from "./app.js";
import { escapeHtml, verdictBadge, relativeTime } from "./format.js";

boot();

const STEP_NAMES = {
  fork: "fork()", setsid: "setsid()", stdio_ready: "dup2()", limits_applied: "setrlimit()",
  chroot_done: "chroot()", privileges_dropped: "setresuid()", network_blocked: "seccomp",
  address_space_limit_applied: "setrlimit(AS)", exec: "execve()", exited: "exit", killed_by_signal: "signal",
  watchdog_fired: "watchdog", group_cpu_limit: "group CPU limit", escaped_processes_killed: "kill(-1)", reaped: "wait4()",
};

const $ = (s) => document.querySelector(s);

async function counts() {
  try {
    const s = await api.judgeStatus();
    $(".js-queued").textContent = s.queued;
    $(".js-busy").textContent = `${s.busy} / ${s.workers}`;
    $(".js-online").textContent = s.online ? "online" : "restarting";
  } catch {
    $(".js-online").textContent = "unreachable";
  }
  if (!document.hidden) setTimeout(counts, 4000);
}
document.addEventListener("visibilitychange", () => { if (!document.hidden) counts(); });

function runsOf(events) {
  const runs = new Map();     // label -> [steps]
  for (const e of events) {
    if (e.source === "submission" || !STEP_NAMES[e.step]) continue;
    const label = e.details?.label || "run";
    if (!runs.has(label)) runs.set(label, []);
    const extra = e.step === "exited" ? ` ${e.details.exit_code}`
      : e.step === "killed_by_signal" ? ` ${e.details.signal}` : "";
    runs.get(label).push(STEP_NAMES[e.step] + extra);
  }
  // Runs with exactly the same steps share one row ("test 1–10").
  const rows = [];
  for (const [label, steps] of runs) {
    const key = steps.join("|");
    const last = rows[rows.length - 1];
    if (last && last.key === key && label.startsWith("test ")) last.labels.push(label);
    else rows.push({ key, steps, labels: [label] });
  }
  return rows.map((r) => [r.labels.length > 1
    ? `${r.labels[0]}–${r.labels[r.labels.length - 1].replace("test ", "")}` : r.labels[0], r.steps]);
}

async function show(id) {
  const box = $(".js-life");
  try {
    const sub = await api.submission(id, true);
    const runs = runsOf(sub.events || []);
    box.innerHTML = `<p class="row-wrap">${verdictBadge(sub.status)}<span class="muted">#${Number(sub.id)} · ${escapeHtml(sub.problem)} ·
        ${escapeHtml(relativeTime(sub.created_at))}</span> <a class="row-link" href="/submissions/${Number(sub.id)}">Open the result</a></p>` +
      (runs.length ? `<ol class="life-runs">${runs.map(([label, steps]) => `<li><span class="life-label">${escapeHtml(label)}</span>
        <span class="life-steps">${steps.map((s) => `<span>${escapeHtml(s)}</span>`).join("")}</span></li>`).join("")}</ol>`
        : `<p class="muted">No process yet: it is still waiting in the queue.</p>`);
  } catch (error) {
    box.innerHTML = `<p class="muted">${escapeHtml(describeError(error))}</p>`;
  }
}

async function start() {
  counts();
  const box = $(".js-life");
  try {
    const list = await api.submissions(20);
    const subs = list.submissions || [];
    if (!subs.length) {
      box.innerHTML = `<p class="muted">You have not submitted anything yet. <a href="/">Pick a problem</a>, submit, and come back here.</p>`;
      return;
    }
    const pick = $(".js-pick");
    pick.innerHTML = subs.map((s) => `<option value="${Number(s.id)}">#${Number(s.id)} · ${escapeHtml(s.problem)} · ${escapeHtml(s.status)}</option>`).join("");
    const wanted = Number(new URLSearchParams(location.search).get("submission")) || subs[0].id;
    pick.value = String(wanted);
    pick.hidden = false;
    pick.addEventListener("change", () => show(pick.value));
    show(wanted);
  } catch (error) {
    box.innerHTML = `<p class="muted">${escapeHtml(describeError(error))}</p>`;
  }
}
start();
