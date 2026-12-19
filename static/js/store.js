// store.js - what the browser remembers in localStorage:
//   * per-problem status: "solved" | "attempted" (absent = unsolved)
//   * code drafts per problem and language
//   * small preferences (language, editor font size, split position)
//
// The status is a cache only: every page load replaces it with the server's
// answer for the current account or session (setStatuses / setStatus), so it
// can never claim something the judge did not say for this viewer.

const STATUS_KEY = "ocj-status";
const PREFS_KEY = "ocj-prefs";

function read(key, fallback) {
  try {
    const raw = localStorage.getItem(key);
    return raw ? JSON.parse(raw) : fallback;
  } catch {
    return fallback;
  }
}

function write(key, value) {
  try {
    localStorage.setItem(key, JSON.stringify(value));
  } catch {
    /* storage full or disabled: the app still works, it just forgets */
  }
}

export function getStatuses() {
  return read(STATUS_KEY, {});
}

export function getStatus(slug) {
  return getStatuses()[slug] || "unsolved";
}

/** Record a final verdict. "solved" is never downgraded. */
export function recordVerdict(slug, verdict) {
  const all = getStatuses();
  if (verdict === "Accepted") all[slug] = "solved";
  else if (all[slug] !== "solved") all[slug] = "attempted";
  write(STATUS_KEY, all);
}

/**
 * Replace what this browser remembers with the server's answer for the
 * current viewer ({slug: "solved" | "attempted"}). The server is the source
 * of truth: after a logout, a different account or a fresh database, marks
 * left over from before disappear instead of showing "Solved" for nothing.
 */
export function setStatuses(statuses) {
  const clean = {};
  for (const [slug, s] of Object.entries(statuses || {})) {
    if (s === "solved" || s === "attempted") clean[slug] = s;
  }
  write(STATUS_KEY, clean);
  return clean;
}

/** Add the verdicts of this viewer's own submissions (the submissions page). */
export function reconcileStatuses(submissions) {
  const all = getStatuses();
  for (const sub of submissions) {
    if (sub.status === "Accepted") all[sub.problem] = "solved";
    else if (["Pending", "Running"].includes(sub.status)) continue;
    else if (all[sub.problem] !== "solved") all[sub.problem] = "attempted";
  }
  write(STATUS_KEY, all);
  return all;
}

/** One problem's status from the server ("unsolved" removes the mark). */
export function setStatus(slug, status) {
  const all = getStatuses();
  if (status === "solved" || status === "attempted") all[slug] = status;
  else delete all[slug];
  write(STATUS_KEY, all);
}

export const STATUS_META = {
  solved: { label: "Solved", icon: "circle-check" },
  attempted: { label: "Attempted", icon: "circle-half" },
  unsolved: { label: "Not attempted", icon: "circle" },
};

export function getDraft(slug, language) {
  return read(`ocj-draft:${slug}:${language}`, null);
}

export function saveDraft(slug, language, code) {
  write(`ocj-draft:${slug}:${language}`, code);
}

export function clearDraft(slug, language) {
  try {
    localStorage.removeItem(`ocj-draft:${slug}:${language}`);
  } catch {
    /* ignore */
  }
}

export function getPref(name, fallback) {
  const prefs = read(PREFS_KEY, {});
  return name in prefs ? prefs[name] : fallback;
}

export function setPref(name, value) {
  const prefs = read(PREFS_KEY, {});
  prefs[name] = value;
  write(PREFS_KEY, prefs);
}
