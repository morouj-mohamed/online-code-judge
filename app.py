"""
app.py - the web API of the online judge (Flask + Server-Sent Events).

    python3 app.py            (inside Docker: docker compose up)

ONE process does everything:

    browser --HTTP--> Flask request threads --submit()--> BoundedQueue --> worker threads
       ^                                                                     |
       |                                                                fork/exec/wait4
       +--- text/event-stream <--- EventBroker <--- publish() <-------------+

The worker pool lives INSIDE this process, so the server must run as a single
process (no `flask run --reload`, no multi-process gunicorn): a second process
would start a second pool on the same database.

Endpoints (all JSON; errors are {"error": {"code": ..., "message": ...}})

    GET  /api/problems                 list of problems (no tests)
    GET  /api/problems/<slug>          statement + the public sample only
    POST /api/submit                   {problem, language, code} -> 202 {id, status: "Pending", seq}
    POST /api/run-sample               {problem, language, code} -> runs the sample now, returns the result
    GET  /api/submissions              this session's recent submissions (?limit=)
    GET  /api/submissions/<id>         one of this session's submissions (+ per-test results, ?events=1)
    GET  /api/stream                   Server-Sent Events (?submission=<id>&since=<seq>&types=a,b)
    GET  /api/inspector/state          workers, queue, isolation level, last rlimits (admins only)
    GET  /api/judge/status             public counts: online, workers, busy, queued
    POST /api/auth/forgot | /reset | /email   password reset by email (when mail is set up)
    POST /api/inspector/stress         fires 20 submissions at the pool
    POST /api/submissions/<id>/sample-run   re-run one of YOUR submissions on the
                                       public sample and get its real output (for a diff)
    POST /api/auth/signup | login | logout, GET /api/auth/me      accounts
    /api/admin/...                     problem management (admins only)

Who owns a submission: the account it was made with, or, for a visitor who
is not logged in, the anonymous browser session. Logging in moves the
session's anonymous submissions to the account. Admins may open any one.

Pages (Phase 4, HTML rendered from templates/, behaviour in static/js/):

    /                       problem list        /problems/<slug>   statement + editor
    /submissions            your submissions    /submissions/<id>  live result
    /login  /signup         accounts            /admin             problem management
    /contests  /contests/<slug>  /contests/<slug>/standings          timed contests
    /admin/contests/<slug>  /admin/users/<name>  /admin/similarity   teacher tools

Hidden tests are never sent to a client: problem endpoints only expose the
sample, and every verdict message is rewritten by public_message() so that it
cannot carry hidden input or expected output (see that function).
"""

import builtins
import collections
import importlib
import json
import os
import re
import resource
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import sqlite3
import sys
import threading
import time

from flask import Flask, Response, abort, g, jsonify, redirect, render_template, request, send_file, stream_with_context
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.serving import WSGIRequestHandler, make_server

import config
from judge import auth
from judge import compare
from judge import concepts as conceptmod
from judge import contests as contestmod
from judge import db as dbmod
from judge import events as evmod
from judge import problemstore
from judge import queue as jqueue
from judge import mail as mailmod
from judge import reactions as reactmod
from judge import sandbox
from judge import similarity
from judge import worker as wmod

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")

FINAL_STATUSES = dbmod.FINAL_STATUSES

# Names of Python's built-in exception classes ("ZeroDivisionError", ...).
# Only these may appear in a public Runtime Error message (see public_message).
BUILTIN_EXCEPTIONS = frozenset(
    name for name, obj in vars(builtins).items()
    if isinstance(obj, type) and issubclass(obj, BaseException))

# Event detail keys that could carry program output. The sandbox does not put
# such keys in its events today; dropping them anyway keeps the stream safe if
# a later change adds one.
LEAKY_KEYS = frozenset({"stdout", "stderr", "output", "expected", "actual", "input", "message"})


class ApiError(Exception):
    """An error that becomes a JSON response: {"error": {"code", "message"}}."""

    def __init__(self, status, code, message, headers=None, **extra):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers or {}
        self.extra = extra


# ============================================================================
# Keeping hidden tests hidden
# ============================================================================
_RE_REASON = re.compile(
    r"^(terminated by signal [A-Z0-9]+(?: \([^)]*\))?"
    r"|wrote more than the allowed file size \(SIGXFSZ\)"
    r"|exited with code -?\d+)"
    r"(?:: (.*))?$", re.S)


def public_message(status, message, failed_test=None):
    """
    The judge's internal messages are detailed: a Wrong Answer says
    "line 1: expected '3000000000', got '-1294967296'" and a Runtime Error ends
    with the first line the program wrote to stderr. Both would leak hidden
    tests: the expected output directly, the input because a program can copy
    its stdin to stderr and then crash. So a client only gets this rewritten
    message. It keeps what is useful (which test, which line, which signal,
    which built-in exception) and drops anything the program or the test
    files could control. The full message stays in the database for teachers.
    """
    message = message or ""
    if status in (config.PENDING, config.RUNNING) or status not in FINAL_STATUSES:
        return ""
    if status == config.ACCEPTED:
        return "all tests passed"
    if status == config.COMPILATION_ERROR:
        # Compiler output only talks about the user's own source code; the
        # compiler never sees a test file.
        return message
    if status == config.JUDGE_ERROR:
        return "internal judge error (not caused by your code)"

    where = f"test {failed_test}" if failed_test is not None else "a test"
    body = re.sub(r"^test \d+: ", "", message)
    if status == config.WRONG_ANSWER:
        line = re.match(r"line (\d+)[:,]", body)
        detail = f" (first difference on line {line.group(1)})" if line else ""
        return f"{where}: output differs from the expected answer{detail}"
    if status in (config.TIME_LIMIT_EXCEEDED, config.MEMORY_LIMIT_EXCEEDED, config.OUTPUT_LIMIT_EXCEEDED):
        # These messages are built only from numbers the kernel measured.
        return f"{where}: {body}"
    if status == config.RUNTIME_ERROR:
        match = _RE_REASON.match(body)
        text = match.group(1) if match else "the program crashed"
        extra = (match.group(2) or "") if match else ""
        exception = extra.split(":", 1)[0].strip()
        if exception in BUILTIN_EXCEPTIONS:
            text += f" ({exception})"
        return f"{where}: {text}"
    return f"{where}: {status}"


def public_test(row):
    """One row of test_results, safe to show (no hidden data)."""
    verdict = row["verdict"]
    message = ("output matches" if verdict == config.ACCEPTED
               else public_message(verdict, row["message"], row["test_index"]))
    return {"test": row["test_index"], "verdict": verdict, "time_ms": row["time_ms"],
            "wall_ms": row["wall_ms"], "memory_kb": row["memory_kb"],
            "memory_source": row["memory_source"], "exit_code": row["exit_code"],
            "signal": row["signal"], "message": message}


def public_submission(row, detail=False):
    data = {
        "id": row["id"], "problem": row["problem_slug"], "language": row["language"],
        "status": row["status"], "failed_test": row["failed_test"],
        "message": public_message(row["status"], row["message"], row["failed_test"]),
        "tests_run": row["tests_run"], "tests_total": row["tests_total"],
        "time_ms": row["time_ms"], "memory_kb": row["memory_kb"], "worker_id": row["worker_id"],
        "created_at": row["created_at"], "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "rejudged": row["rejudged"] if "rejudged" in row.keys() else 0,
        "previous_status": row["previous_status"] if "previous_status" in row.keys() else None,
    }
    if detail:
        data["source"] = row["source"]
    return data


def safe_details(details):
    return {k: v for k, v in (details or {}).items() if k not in LEAKY_KEYS}


# What a student may see about the lifecycle of their OWN run: the step names
# (fork, setrlimit, chroot, execve, wait4...) and a few harmless facts. Never
# PIDs, uids, rlimit values, paths or isolation settings: those describe the
# machine, and only admins see them (in the Inspector).
STUDENT_DETAIL_KEYS = frozenset({"label", "test", "verdict", "time_ms", "memory_kb", "exit_code",
                                 "signal", "number", "core_dumped", "cpu_user_ms", "cpu_sys_ms",
                                 "wall_ms", "language", "skipped"})


def lifecycle_event(viewer_is_admin, pid, details):
    """(pid, details) as this viewer may see them."""
    if viewer_is_admin:
        return pid, safe_details(details)
    return None, {k: v for k, v in (details or {}).items() if k in STUDENT_DETAIL_KEYS}


# ============================================================================
# Open live streams: a counting limit, in total and per client address
# ============================================================================
class StreamSlots:
    """
    Counts the Server-Sent-Event streams that are open right now. acquire()
    returns a release function (safe to call more than once), or the reason
    the stream is refused: "server_busy" (the total cap) or "too_many_streams"
    (this address's cap).
    """

    def __init__(self, total, per_ip):
        self.total, self.per_ip = total, per_ip
        self._open = 0
        self._by_ip = collections.Counter()
        self._lock = threading.Lock()

    def acquire(self, ip):
        with self._lock:
            if self._open >= self.total:
                return None, "server_busy"
            if self._by_ip[ip] >= self.per_ip:
                return None, "too_many_streams"
            self._open += 1
            self._by_ip[ip] += 1
        released = []

        def release():
            with self._lock:
                if released:
                    return
                released.append(True)
                self._open -= 1
                self._by_ip[ip] -= 1
                if self._by_ip[ip] <= 0:
                    del self._by_ip[ip]
        return release, None

    def snapshot(self):
        with self._lock:
            return {"open": self._open, "max": self.total, "max_per_ip": self.per_ip}


# ============================================================================
# Login lock per account (see config.LOGIN_*)
# ============================================================================
class LoginGuard:
    """
    Remembers wrong passwords per account NAME (lower-case, whether or not the
    account exists) and locks the name for a growing time. In memory: a restart
    forgets the counters, which only ever makes the judge more lenient.
    """

    def __init__(self):
        self._state = {}     # name -> [failures, first_failure_at, locked_until]
        self._lock = threading.Lock()

    def locked_for(self, name, now=None):
        now = time.time() if now is None else now
        with self._lock:
            st = self._state.get(name)
            return max(0.0, st[2] - now) if st else 0.0

    def failed(self, name, now=None):
        """Record a wrong password. Returns the new lock length in seconds (0 = not locked)."""
        now = time.time() if now is None else now
        with self._lock:
            if len(self._state) > 50_000:            # never grows without bound
                self._state = {k: v for k, v in self._state.items()
                               if v[2] > now or now - v[1] < config.LOGIN_FAILURE_WINDOW_S}
            st = self._state.get(name)
            if st is None or (st[2] <= now and now - st[1] > config.LOGIN_FAILURE_WINDOW_S):
                st = self._state[name] = [0, now, 0.0]
            st[0] += 1
            extra = st[0] - config.LOGIN_FREE_FAILURES
            if extra < 0:
                return 0.0
            lock = min(config.LOGIN_LOCK_MAX_S, config.LOGIN_LOCK_BASE_S * (2 ** extra))
            st[2] = now + lock
            return lock

    def succeeded(self, name):
        with self._lock:
            self._state.pop(name, None)


# ============================================================================
# Rate limiting: a sliding window of request times per key
# ============================================================================
class RateLimiter:
    """
    For every key ("submit", "session:abc") we remember the times of the recent
    requests in a deque. A request is allowed if fewer than `limit` of them are
    younger than `window` seconds. One lock protects the dict, because Flask
    serves every request in its own thread.
    """

    def __init__(self):
        self._hits = {}
        self._lock = threading.Lock()
        self._last_prune = time.monotonic()

    def check(self, bucket, keys):
        """
        keys: [(key, (limit, window)), ...]. Records the request only if EVERY
        key allows it. Returns 0 when allowed, else the seconds to wait.
        """
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            wait = 0.0
            for key, (limit, window) in keys:
                hits = self._hits.setdefault((bucket, key), collections.deque())
                while hits and now - hits[0] >= window:
                    hits.popleft()
                if len(hits) >= limit:
                    wait = max(wait, window - (now - hits[0]))
            if wait > 0:
                return wait
            for key, _ in keys:
                self._hits[(bucket, key)].append(now)
            return 0

    def _prune(self, now):
        """Forget keys that have been quiet for a while, so memory stays small."""
        if now - self._last_prune < 60:
            return
        self._last_prune = now
        for key in [k for k, d in self._hits.items() if not d or now - d[-1] > 3600]:
            del self._hits[key]


# ============================================================================
# Problems (only public parts)
# ============================================================================
def _problem_dir(slug):
    return os.path.join(config.PROBLEMS_DIR, slug)


def load_public_problem(slug, detail=False, include_hidden=False):
    """
    Problem info for clients. Raises ApiError(404) for an unknown slug, and
    for a hidden (unpublished) problem unless include_hidden (admins).
    """
    if not isinstance(slug, str) or not SLUG_RE.match(slug):
        raise ApiError(404, "problem_not_found", f"unknown problem: {slug!r}")
    if not include_hidden and problemstore.is_hidden(slug):
        raise ApiError(404, "problem_not_found", f"unknown problem: {slug!r}")
    try:
        problem = sandbox.load_problem(slug)
    except (sandbox.ProblemError, OSError, ValueError):
        raise ApiError(404, "problem_not_found", f"unknown problem: {slug!r}") from None
    limits = {}
    for language in config.LANGUAGES:
        eff = config.effective_limits(language, problem["time_limit_ms"], problem["memory_limit_mb"])
        limits[language] = {"time_ms": eff["time_ms"], "memory_mb": eff["memory_kb"] // 1024}
    with open(os.path.join(_problem_dir(slug), "meta.json"), encoding="utf-8") as f:
        meta = json.load(f)
    tags = meta.get("tags", [])
    data = {"slug": slug, "index": str(meta.get("index", "")), "title": problem["title"],
            "difficulty": meta.get("difficulty", "Easy"),
            "tags": [t for t in tags if isinstance(t, str)] if isinstance(tags, list) else [],
            "time_limit_ms": problem["time_limit_ms"],
            "memory_limit_mb": problem["memory_limit_mb"], "tests_count": len(problem["tests"]),
            "limits_by_language": limits, "checker": problem["checker"],
            "checker_note": compare.describe_checker(problem["checker"])}
    if include_hidden:
        data["hidden"] = bool(meta.get("hidden", False))
    if detail:
        folder = _problem_dir(slug)
        with open(os.path.join(folder, "statement.md"), encoding="utf-8") as f:
            data["statement"] = f.read()
        with open(os.path.join(folder, "sample.in"), encoding="utf-8") as f:
            data["sample_input"] = f.read()
        with open(os.path.join(folder, "sample.out"), encoding="utf-8") as f:
            data["sample_output"] = f.read()
    return data


def list_problem_slugs(include_hidden=False):
    return [slug for slug in problemstore.list_slugs()
            if include_hidden or not problemstore.is_hidden(slug)]


# ============================================================================
# Who is asking: the anonymous session and, if logged in, the account
# ============================================================================
class Viewer:
    """The browser making a request: its anonymous session id and maybe a user."""

    def __init__(self, session_id, user=None):
        self.session_id = session_id
        self.user = user                      # {"id", "username", "is_admin"} or None

    @property
    def user_id(self):
        return self.user["id"] if self.user else None

    @property
    def is_admin(self):
        return bool(self.user and self.user["is_admin"])

    def owns(self, owner, allow_admin=False):
        """owner = (session_id, user_id) of a submission."""
        if owner is None:
            return False
        if allow_admin and self.is_admin:
            return True
        owner_session, owner_user = owner
        if owner_user is not None:
            return self.user_id == owner_user
        # Anonymous submission: only the same browser session, and only while
        # it is not logged in to an account (after login it was moved over).
        return self.user is None and owner_session == self.session_id


# ============================================================================
# The judge service: database + event broker + worker pool, started once
# ============================================================================
class JudgeService:
    def __init__(self, db_path=None, workers=None, capacity=None):
        self.db = dbmod.Database(db_path)
        self.broker = evmod.EventBroker()
        self.pool = wmod.WorkerPool(self.db, self.broker, n_workers=workers, capacity=capacity)
        self.limiter = RateLimiter()
        self.login_guard = LoginGuard()
        self.streams = StreamSlots(config.SSE_MAX_STREAMS, config.SSE_MAX_STREAMS_PER_IP)
        self.cgroup_v2 = sandbox.probe_cgroup_v2()   # reported in the Inspector, not used
        # "Run sample" uids: one slot per concurrent runner, after the workers'
        # slots. Our own BoundedQueue doubles as a pool of free slots: get() takes
        # one (waiting if all are busy), put() gives it back.
        self.sample_slots = jqueue.BoundedQueue(config.SAMPLE_RUNNERS)
        for i in range(config.SAMPLE_RUNNERS):
            self.sample_slots.put(self.pool.n_workers + i)
        self.started_at = time.time()
        self._lock = threading.Lock()
        self._last_limits = None
        self._limits_by_pid = collections.OrderedDict()   # pid -> limits seen so far for that run
        self._owners = collections.OrderedDict()   # submission id -> session id (cache)
        self._tracker = None
        self._tracker_sub = None
        self._stopped = False

    # ------------------------------------------------------------ lifecycle
    def start(self):
        """Start the workers (re-queuing work a previous run left unfinished)."""
        recovered = self.pool.start(recover=True)
        # Follow the judge events to remember the last limits applied to a user
        # program, for the inspector.
        self._tracker_sub = self.broker.subscribe(types={"judge"})
        self._tracker = threading.Thread(target=self._track_limits, name="limits-tracker",
                                         daemon=True)
        self._tracker.start()
        return recovered

    def stop(self):
        """
        Graceful shutdown, safe to call twice. Running submissions finish;
        waiting ones stay Pending in SQLite and are re-queued at the next start.
        Closing the broker ends every open SSE stream.
        """
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
        print("Shutting down: waiting for running submissions...", flush=True)
        stopped = self.pool.shutdown(drain=False, timeout=config.SHUTDOWN_TIMEOUT_S)
        self.broker.close()
        if self._tracker is not None:
            self._tracker.join(timeout=2)
        print(f"Worker pool stopped cleanly: {stopped}", flush=True)

    def _track_limits(self):
        for event in self._tracker_sub:
            self.observe_judge_event(event["data"], event["submission_id"])

    def observe_judge_event(self, data, submission_id):
        """Remember rlimits applied to a user program (not to the compiler)."""
        details = data.get("details", {})
        label = str(details.get("label", ""))
        if data.get("step") not in ("limits_applied", "address_space_limit_applied"):
            return
        if not label.startswith(("test", "sample")):
            return
        values = {k: v for k, v in details.items() if k.startswith("RLIMIT_")}
        pid = data.get("pid")
        with self._lock:
            # One run reports its limits in TWO events (limits_applied, then
            # address_space_limit_applied). With several workers the events of
            # different runs interleave, so merge them per pid: merging only
            # with the latest event lost the first half (CI showed a "last
            # limits" of RLIMIT_AS only).
            merged = self._limits_by_pid.pop(pid, {})
            merged.update(values)
            self._limits_by_pid[pid] = merged
            while len(self._limits_by_pid) > 32:
                self._limits_by_pid.popitem(last=False)
            self._last_limits = {"pid": pid, "label": label, "ts": data.get("ts"),
                                 "submission_id": submission_id, "values": dict(merged)}

    # ------------------------------------------------------------ ownership
    def owner_of(self, submission_id):
        """(session_id, user_id) of a submission. Cached: the stream asks for every event."""
        with self._lock:
            if submission_id in self._owners:
                self._owners.move_to_end(submission_id)
                return self._owners[submission_id]
        owner = self.db.get_owner(submission_id)
        with self._lock:
            self._owners[submission_id] = owner
            while len(self._owners) > 20000:
                self._owners.popitem(last=False)
        return owner

    def forget_owners(self):
        """Ownership changed (a login claimed anonymous submissions): drop the cache."""
        with self._lock:
            self._owners.clear()

    # ------------------------------------------------------------ actions
    def submit(self, viewer, problem, language, code, contest_id=None):
        seq = self.broker.stats()["published"]
        try:
            sid = self.pool.submit(problem, language, code, block=True,
                                   timeout=config.SUBMIT_QUEUE_WAIT_S,
                                   session_id=viewer.session_id, user_id=viewer.user_id,
                                   contest_id=contest_id)
        except jqueue.Full:
            raise ApiError(503, "queue_full", "the judge queue is full, try again in a moment",
                           headers={"Retry-After": "5"}) from None
        except wmod.PoolClosed:
            raise ApiError(503, "shutting_down", "the judge is shutting down") from None
        with self._lock:
            self._owners[sid] = (viewer.session_id, viewer.user_id)
        return sid, seq

    def rejudge(self, ids):
        seq = self.broker.stats()["published"]
        try:
            return self.pool.rejudge(ids), seq
        except wmod.PoolClosed:
            raise ApiError(503, "shutting_down", "the judge is shutting down") from None

    def _take_slot(self):
        try:
            return self.sample_slots.get(timeout=config.SAMPLE_WAIT_S)
        except (jqueue.Empty, jqueue.Closed):
            raise ApiError(503, "sample_runners_busy", "all sample runners are busy, try again",
                           headers={"Retry-After": "2"}) from None

    def validate_solution(self, problem_slug, language, code):
        """
        Admin check: run a reference solution on ALL hidden tests (stops at the
        first failure). Admins see the full, unredacted messages.
        """
        slot = self._take_slot()
        try:
            result = sandbox.judge_submission(problem_slug, language, code,
                                              on_event=lambda e: None, uid_slot=slot)
        finally:
            self.sample_slots.put(slot)
        return {
            "verdict": result["verdict"], "message": result["message"],
            "failed_test": result["failed_test"], "total_tests": result["total_tests"],
            "time_ms": result["time_ms"], "memory_kb": result["memory_kb"],
            "compile_output": (result["compile"] or {}).get("message", ""),
            "tests": [{"test": t["test"], "verdict": t["verdict"], "time_ms": t["time_ms"],
                       "memory_kb": t["memory_kb"], "message": t["message"]} for t in result["tests"]],
        }

    def run_sample(self, problem_slug, language, code):
        """Compile and run on the public sample, synchronously, outside the queue."""
        problem = sandbox.load_problem(problem_slug)
        folder = _problem_dir(problem_slug)
        problem = dict(problem)
        problem["tests"] = [{"index": 1, "input": os.path.join(folder, "sample.in"),
                             "expected": os.path.join(folder, "sample.out")}]
        slot = self._take_slot()
        try:
            def on_event(event):
                details = dict(event["details"])
                if str(details.get("label", "")).startswith("test"):
                    details["label"] = "sample"
                self.observe_judge_event({**event, "details": details}, None)

            result = sandbox.judge_submission(problem, language, code,
                                              on_event=on_event, uid_slot=slot)
        finally:
            self.sample_slots.put(slot)

        test = result["tests"][0] if result["tests"] else None
        with open(os.path.join(folder, "sample.in"), encoding="utf-8") as f:
            sample_input = f.read()
        with open(os.path.join(folder, "sample.out"), encoding="utf-8") as f:
            sample_output = f.read()
        # The sample is public, so the full message (expected vs got) and the
        # program's real output are fine here. This is the ONLY place where
        # program output leaves the server, and only for the public sample.
        message = re.sub(r"^test 1: ", "", result["message"])
        if result["verdict"] == config.ACCEPTED:
            message = "sample passed"
        return {
            "verdict": result["verdict"],
            "message": message,
            "compile_output": (result["compile"] or {}).get("message", "")
                              if result["verdict"] == config.COMPILATION_ERROR else "",
            "time_ms": result["time_ms"],
            "memory_kb": result["memory_kb"],
            "test": None if test is None else {
                "verdict": test["verdict"], "time_ms": test["time_ms"], "wall_ms": test["wall_ms"],
                "memory_kb": test["memory_kb"], "memory_source": test["memory_source"],
                "exit_code": test["exit_code"], "signal": test["signal"], "stderr": test["stderr"],
            },
            "input": sample_input,
            "expected_output": sample_output,
            "stdout": test["stdout"] if test else "",
            "isolation": result["isolation"],
        }

    def stress(self, viewer):
        """Queue the 20 mixed programs of tools/stress.py without waiting."""
        stress_mod = importlib.import_module("tools.stress")
        ids, rejected = [], 0
        for label, problem, language, path, expected, failed in \
                stress_mod.SUBMISSIONS[:config.STRESS_SUBMISSIONS]:
            with open(path, encoding="utf-8") as f:
                code = f.read()
            try:
                sid = self.pool.submit(problem, language, code, block=False,
                                       session_id=viewer.session_id, user_id=viewer.user_id)
            except (jqueue.Full, wmod.PoolClosed):
                rejected += 1
                continue
            with self._lock:
                self._owners[sid] = (viewer.session_id, viewer.user_id)
            ids.append({"id": sid, "program": label, "problem": problem, "language": language,
                        "expected": expected, "expected_failed_test": failed})
        return {"submitted": len(ids), "rejected": rejected, "submissions": ids}

    def inspector_state(self):
        snap = self.pool.snapshot()
        iso = sandbox.get_isolation()
        workers = []
        for w in snap["workers"]:
            uid = (config.SANDBOX_UID + w["uid_slot"]) if iso.drop_privileges else os.getuid()
            workers.append({**w, "sandbox_uid": uid})
        with self._lock:
            last = None if self._last_limits is None else dict(self._last_limits)
        busy = config.SAMPLE_RUNNERS - self.sample_slots.qsize()
        return {
            "server_time": time.time(),
            "server": {"pid": os.getpid(), "uptime_s": round(time.time() - self.started_at, 1),
                       "threads": threading.active_count(), "python": sys.version.split()[0]},
            # Per-language multipliers and the fixed limits from config.py.
            "languages": {k: {"label": v["label"], "time_mult": v["time_mult"], "mem_mult": v["mem_mult"]}
                          for k, v in config.LANGUAGES.items()},
            "limits_config": {"RLIMIT_NPROC": config.NPROC_LIMIT, "RLIMIT_NOFILE": config.NOFILE_LIMIT,
                              "RLIMIT_FSIZE_mb": config.FSIZE_LIMIT_MB, "RLIMIT_CORE": 0,
                              "watchdog_wall_factor": config.WATCHDOG_WALL_FACTOR,
                              "watchdog_extra_s": config.WATCHDOG_EXTRA_S,
                              "default_time_ms": config.DEFAULT_TIME_LIMIT_MS,
                              "default_memory_mb": config.DEFAULT_MEMORY_LIMIT_MB},
            "isolation": {"level": iso.level, "chroot": iso.chroot,
                          "drop_privileges": iso.drop_privileges, "no_network": iso.no_network,
                          "cgroup_v2": self.cgroup_v2[0], "cgroup_v2_reason": self.cgroup_v2[1],
                          "description": iso.description,
                          "sandbox_uid_base": config.SANDBOX_UID},
            "queue": snap["queue"],
            "workers": workers,
            "stats": snap["stats"],
            "streams": self.streams.snapshot(),
            "outstanding": snap["outstanding"],
            "sample_runners": {"total": config.SAMPLE_RUNNERS, "busy": busy},
            "last_limits": last,
            "events": self.broker.stats(),
            "submissions_by_status": self.db.count_by_status(),
        }


# ============================================================================
# Server-Sent Events
# ============================================================================
def sse_format(event_name, data, event_id=None):
    """
    One SSE message. The format is plain text:
        id: 42            the browser sends it back as Last-Event-ID on reconnect
        event: test       which addEventListener() handler receives it
        data: {...}       the payload (one line of JSON)
        <empty line>      ends the message
    """
    lines = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event_name}")
    lines.append("data: " + json.dumps(data, separators=(",", ":")))
    return "\n".join(lines) + "\n\n"


def translate_event(service, event, viewer, allow_admin=False):
    """
    Turn a broker event into (sse_event_name, data), or None if this viewer
    must not see it. Submission and judge events go only to the owner of the
    submission (or an admin watching that one submission); worker and queue
    events are about the machine and go to everybody (no code, no test data).
    """
    kind = event["type"]
    sid = event["submission_id"]
    data = event["data"]
    if kind in ("worker", "queue"):
        # Worker and queue events carry pids, uids and submission ids of
        # everybody: the Inspector's data, for admins only. Students get the
        # public numbers from GET /api/judge/status instead.
        return (kind, data) if viewer.is_admin else None
    if sid is None or not viewer.owns(service.owner_of(sid), allow_admin=allow_admin):
        return None
    if kind == "submission":
        status = data.get("status")
        out = {"submission_id": sid, "status": status, "worker_id": data.get("worker_id"),
               "failed_test": data.get("failed_test")}
        if status in FINAL_STATUSES:
            row = service.db.get_submission(sid)
            if row is not None:
                out.update(public_submission(row))
                out["submission_id"] = sid
        return "submission", out
    if kind == "judge":
        details = data.get("details", {})
        if data.get("step") == "test_result":
            return "test", {"submission_id": sid, "test": details.get("test"),
                            "verdict": details.get("verdict"), "time_ms": details.get("time_ms"),
                            "memory_kb": details.get("memory_kb")}
        pid, shown = lifecycle_event(viewer.is_admin, data.get("pid"), details)
        return "judge", {"submission_id": sid, "worker_id": data.get("worker_id") if viewer.is_admin else None,
                         "step": data.get("step"), "pid": pid, "ts": data.get("ts"), "details": shown}
    return None


# ============================================================================
# The Flask application
# ============================================================================
def create_app(service=None):
    app = Flask(__name__)
    if config.TRUSTED_PROXIES > 0:
        # Trust exactly that many X-Forwarded-* hops (see config.TRUSTED_PROXIES).
        n = config.TRUSTED_PROXIES
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=n, x_proto=n, x_host=n)
    app.config["MAX_CONTENT_LENGTH"] = config.MAX_REQUEST_BYTES
    app.json.sort_keys = False
    service = service or JudgeService()
    app.extensions["judge"] = service

    # ---------------------------------------------------------------- session
    @app.before_request
    def assign_session():
        sid = request.cookies.get(config.SESSION_COOKIE, "")
        g.new_session = not SESSION_RE.match(sid)
        # 18 random bytes from the OS (secrets uses os.urandom) -> 24 URL-safe characters.
        g.session_id = secrets.token_urlsafe(18) if g.new_session else sid
        # Logged in? The cookie holds a random token; the database knows its hash.
        token = request.cookies.get(config.AUTH_COOKIE, "")
        user = service.db.get_auth_user(auth.token_hash(token)) if 20 <= len(token) <= 100 else None
        g.viewer = Viewer(g.session_id, user)
        g.clear_auth_cookie = bool(token) and user is None

    @app.before_request
    def check_origin():
        """
        Cross-site request forgery (CSRF) protection. A page on another site
        could make the browser send a POST here with our cookies attached.
        Every state-changing request must PROVE it comes from this site:
          1. Origin present: it must be this server (and "null" is refused:
             sandboxed frames and some redirects send it).
          2. No Origin (very old browsers, some privacy tools): the Referer
             must be a page of this server.
          3. Neither: refused. Before, a request without Origin was let
             through, so a client that could drop the header bypassed the check.
        Command-line tools must send an Origin header too (the test tools do).
        """
        if request.method in ("GET", "HEAD", "OPTIONS"):
            return None
        origin = request.headers.get("Origin")
        if origin is not None:
            # Compare host:port only: the same server answers on http:// and https://.
            if origin == "null" or origin.split("://", 1)[-1].rstrip("/") != request.host:
                raise ApiError(403, "bad_origin", "cross-site requests are not allowed")
            return None
        referer = request.headers.get("Referer")
        if referer:
            parts = referer.split("://", 1)
            if len(parts) == 2 and parts[1].split("/", 1)[0] == request.host:
                return None
            raise ApiError(403, "bad_origin", "cross-site requests are not allowed")
        raise ApiError(403, "missing_origin", "this request has no Origin or Referer header; "
                                              "send Origin: <this site> (browsers do it by themselves)")

    @app.before_request
    def upload_limit():
        # Test ZIPs are bigger than any other request: raise the limit for that one URL.
        if request.path.startswith("/api/admin/") and request.path.endswith("/tests"):
            request.max_content_length = problemstore.MAX_ZIP_BYTES + 1024 * 1024
        elif request.path.startswith("/api/admin/problems/") and request.path.endswith("/assets"):
            request.max_content_length = problemstore.ASSET_MAX_BYTES + 64 * 1024
        elif request.path == "/api/admin/reactions" and request.method == "POST":
            request.max_content_length = reactmod.MAX_BYTES + 64 * 1024

    @app.context_processor
    def template_globals():
        return {"viewer": g.get("viewer"), "allow_signup": config.ALLOW_SIGNUP, "site_name": config.SITE_NAME,
                "exams_enabled": config.EXAMS_ENABLED, "email_reset_enabled": config.EMAIL_RESET_ENABLED,
                "about": {"course": config.COURSE_NAME, "institution": config.INSTITUTION,
                          "team": config.TEAM, "year": config.PROJECT_YEAR, "repo": config.REPOSITORY_URL}}

    def cookie_secure():
        if config.COOKIE_SECURE_MODE == "1":
            return True
        if config.COOKIE_SECURE_MODE == "0":
            return False
        # request.is_secure is True for the built-in TLS and, with ProxyFix
        # (JUDGE_TRUSTED_PROXIES), for X-Forwarded-Proto: https.
        return request.is_secure

    def local_host():
        host = (request.host or "").rsplit(":", 1)[0].strip("[]").lower()
        return host in ("localhost", "") or host.endswith(".localhost") or re.fullmatch(r"[\d.]+|[0-9a-f:]+", host)

    @app.after_request
    def finish_response(response):
        secure = cookie_secure()
        if g.get("new_session"):
            response.set_cookie(config.SESSION_COOKIE, g.session_id,
                                max_age=config.SESSION_COOKIE_MAX_AGE_S, httponly=True,
                                samesite="Lax", secure=secure)
        if g.get("set_auth_token"):
            response.set_cookie(config.AUTH_COOKIE, g.set_auth_token, max_age=config.AUTH_TTL_S,
                                httponly=True, samesite="Lax", secure=secure)
        if request.is_secure and config.HSTS_MAX_AGE_S > 0 and not local_host():
            # HSTS: from now on the browser itself turns http:// into https:// for
            # this site, so a man-in-the-middle cannot downgrade the connection
            # and read the cookies. Not for localhost or IP addresses.
            response.headers["Strict-Transport-Security"] = f"max-age={config.HSTS_MAX_AGE_S}"
        elif g.get("clear_auth_cookie"):
            response.delete_cookie(config.AUTH_COOKIE, samesite="Lax")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        if response.mimetype == "text/html":
            # Content Security Policy: the pages may only load scripts, fonts and
            # data from this server. Even if an attacker managed to inject HTML,
            # the browser would refuse to run any script that is not our own file.
            # ('unsafe-inline' for styles only: the code editor sets styles at runtime.)
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; "
                "base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        if request.path.startswith("/api/") and "Cache-Control" not in response.headers:
            response.headers["Cache-Control"] = "no-store"
        return response

    # ---------------------------------------------------------------- errors
    @app.errorhandler(ApiError)
    def api_error(err):
        body = {"error": {"code": err.code, "message": err.message, **err.extra}}
        return jsonify(body), err.status, err.headers

    @app.errorhandler(HTTPException)
    def http_error(err):
        if err.code == 404 and not request.path.startswith("/api") \
                and not request.path.startswith("/static"):
            return render_template("not_found.html", page="not-found"), 404
        codes = {400: "bad_request", 404: "not_found", 405: "method_not_allowed",
                 413: "request_too_large", 415: "unsupported_media_type"}
        message = err.description
        if err.code == 413:
            message = f"request body is larger than {config.MAX_REQUEST_BYTES} bytes"
        return jsonify({"error": {"code": codes.get(err.code, "http_error"),
                                  "message": message}}), err.code

    @app.errorhandler(Exception)
    def internal_error(err):
        app.logger.exception("unhandled error")
        return jsonify({"error": {"code": "internal_error",
                                  "message": "internal server error"}}), 500

    # ---------------------------------------------------------------- helpers
    def rate_limit(bucket):
        limits = config.RATE_LIMITS[bucket]
        who = f"user:{g.viewer.user_id}" if g.viewer.user else f"session:{g.session_id}"
        wait = service.limiter.check(bucket, [
            (who, limits["session"]),
            (f"ip:{request.remote_addr}", limits["ip"]),
        ])
        if wait:
            seconds = max(1, int(wait + 0.999))
            raise ApiError(429, "rate_limited", f"too many requests, retry in {seconds} s",
                           headers={"Retry-After": str(seconds)}, retry_after=seconds)

    def read_code_request():
        """Validate {problem, language, code}. Returns the three values."""
        if not request.is_json:
            raise ApiError(415, "unsupported_media_type", "send JSON with Content-Type: application/json")
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise ApiError(400, "invalid_json", "the body must be a JSON object")
        problem, language, code = body.get("problem"), body.get("language"), body.get("code")
        if not isinstance(problem, str) or not isinstance(language, str) or not isinstance(code, str):
            raise ApiError(400, "missing_fields",
                           "fields 'problem', 'language' and 'code' are required strings")
        if language not in config.LANGUAGES:
            raise ApiError(400, "unsupported_language",
                           f"language must be one of {sorted(config.LANGUAGES)}")
        size = len(code.encode("utf-8"))
        if size > config.MAX_CODE_BYTES:
            raise ApiError(413, "code_too_large",
                           f"code is {size} bytes, the limit is {config.MAX_CODE_BYTES}")
        if not code.strip():
            raise ApiError(400, "empty_code", "the code is empty")
        if "\x00" in code:
            raise ApiError(400, "invalid_code", "the code contains a NUL byte")
        contest_slug = body.get("contest")
        g.contest = None
        if contest_slug is not None:
            g.contest = contest_for_submit(contest_slug, problem)
        try:
            load_public_problem(problem, include_hidden=g.viewer.is_admin or g.contest is not None)
        except ApiError:
            raise ApiError(400, "unknown_problem", f"unknown problem: {problem!r}") from None
        return problem, language, code

    # ------------------------------------------------------------ contest rules
    def visible_contest(slug):
        contest = service.db.get_contest(slug) if isinstance(slug, str) else None
        if contest is None or (contest["hidden"] and not g.viewer.is_admin):
            raise ApiError(404, "contest_not_found", f"unknown contest: {slug!r}")
        return contest

    def contest_opens_problem(contest, problem_slug):
        """A contest shows its problems once it has started (admins: always)."""
        if problem_slug not in service.db.contest_problems(contest["id"]):
            return False
        return g.viewer.is_admin or contestmod.phase(contest) != "upcoming"

    def contest_for_submit(contest_slug, problem_slug):
        contest = visible_contest(contest_slug)
        if problem_slug not in service.db.contest_problems(contest["id"]):
            raise ApiError(400, "not_in_contest", "this problem is not part of the contest")
        if not g.viewer.user:
            raise ApiError(401, "login_required", "log in to take part in a contest")
        current = contestmod.phase(contest)
        if current != "running":
            raise ApiError(403, "contest_not_running",
                           "the contest has not started yet" if current == "upcoming"
                           else "the contest is over: submissions are closed")
        if contest["exam_mode"] and service.db.exam_state(contest["id"], g.viewer.user_id)["locked"]:
            # Enforced HERE, on the server: hiding the warning in the browser does not help.
            raise ApiError(403, "exam_locked", "your exam is locked because you left the exam page too often; "
                                               "ask the teacher to unlock it")
        return contest

    def read_json():
        if not request.is_json:
            raise ApiError(415, "unsupported_media_type", "send JSON with Content-Type: application/json")
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise ApiError(400, "invalid_json", "the body must be a JSON object")
        return body

    def require_admin():
        if not g.viewer.user:
            raise ApiError(401, "login_required", "log in first")
        if not g.viewer.is_admin:
            raise ApiError(403, "admin_only", "only admins can do this")

    def log_in(user_id):
        """Start a login session for this browser and give it its anonymous work."""
        token, token_hash = auth.new_token()
        service.db.create_auth_session(token_hash, user_id, config.AUTH_TTL_S)
        service.db.touch_login(user_id)
        moved = service.db.claim_submissions(g.session_id, user_id)
        service.forget_owners()
        g.set_auth_token = token
        return moved

    def public_user(user):
        return None if not user else {"username": user["username"], "is_admin": bool(user["is_admin"])}

    def own_submission(submission_id, allow_admin=True):
        row = service.db.get_submission(submission_id)
        # Somebody else's submission answers exactly like a missing one, so ids
        # of other sessions cannot even be probed.
        owner = (row["session_id"], row["user_id"]) if row else None
        if not g.viewer.owns(owner, allow_admin=allow_admin):
            raise ApiError(404, "submission_not_found", f"no submission {submission_id}")
        return row

    # ---------------------------------------------------------------- routes
    # ---------------------------------------------------------------- pages
    # The HTML is a thin shell; each page's ES module (static/js/page-*.js)
    # fetches the data from the JSON API below and keeps it live with SSE.
    @app.get("/")
    def page_problems():
        return render_template("problems.html", page="problems")

    @app.get("/problems/<slug>")
    def page_problem(slug):
        contest = None
        contest_slug = request.args.get("contest")
        if contest_slug:
            try:
                contest = visible_contest(contest_slug)
            except ApiError:
                abort(404)
            if not contest_opens_problem(contest, slug):
                abort(404)
        try:
            problem = load_public_problem(slug, include_hidden=g.viewer.is_admin or contest is not None)
        except ApiError:
            abort(404)
        return render_template("problem.html", page="problem", problem=problem,
                               contest=contest, contest_phase=contestmod.phase(contest) if contest else None)

    @app.get("/contests")
    def page_contests():
        return render_template("contests.html", page="contests")

    @app.get("/contests/<slug>")
    @app.get("/contests/<slug>/standings")
    def page_contest(slug):
        try:
            contest = visible_contest(slug)
        except ApiError:
            abort(404)
        view = "standings" if request.path.endswith("/standings") else "overview"
        return render_template("contest.html", page="contests", contest=contest, view=view)

    @app.get("/admin/contests/new")
    @app.get("/admin/contests/<slug>")
    def page_admin_contest(slug=None):
        if not g.viewer.user:
            return redirect(f"/login?next={request.path}")
        if not g.viewer.is_admin or (slug and service.db.get_contest(slug) is None):
            abort(404)
        return render_template("admin_contest.html", page="admin", slug=slug or "")

    @app.get("/admin/users/<username>")
    def page_admin_user(username):
        if not g.viewer.user:
            return redirect(f"/login?next={request.path}")
        if not g.viewer.is_admin or service.db.get_user_by_name(username) is None:
            abort(404)
        return render_template("admin_user.html", page="admin", username=username)

    @app.get("/account")
    def page_account():
        if not g.viewer.user:
            return redirect(f"/login?next={request.path}")
        return render_template("account.html", page="account",
                               email=service.db.get_user(g.viewer.user["id"])["email"])

    @app.get("/admin/reactions")
    def page_admin_reactions():
        if not g.viewer.user:
            return redirect(f"/login?next={request.path}")
        if not g.viewer.is_admin:
            abort(404)
        return render_template("admin_reactions.html", page="admin", max_mb=config.REACTION_MAX_MB,
                               max_per_verdict=reactmod.MAX_PER_VERDICT)

    @app.get("/admin/students")
    def page_admin_students():
        if not g.viewer.user:
            return redirect(f"/login?next={request.path}")
        if not g.viewer.is_admin:
            abort(404)
        if not config.EXAMS_ENABLED:
            abort(404)
        return render_template("admin_students.html", page="admin")

    @app.get("/admin/similarity")
    def page_admin_similarity():
        if not g.viewer.user:
            return redirect(f"/login?next={request.path}")
        if not g.viewer.is_admin:
            abort(404)
        return render_template("admin_similarity.html", page="admin")

    @app.get("/login")
    def page_login():
        if g.viewer.user:
            return redirect("/")
        return render_template("auth.html", page="login", mode="login")

    @app.get("/forgot-password")
    def page_forgot():
        if not config.EMAIL_RESET_ENABLED:
            abort(404)
        return render_template("password_reset.html", page="forgot", mode="forgot")

    @app.get("/reset-password")
    def page_reset():
        # The token is in the URL fragment (#token=...): browsers never send a
        # fragment to the server, so it stays out of logs and Referer headers.
        if not config.EMAIL_RESET_ENABLED:
            abort(404)
        return render_template("password_reset.html", page="reset", mode="reset")

    @app.get("/signup")
    def page_signup():
        if g.viewer.user:
            return redirect("/")
        if not config.ALLOW_SIGNUP:
            abort(404)
        return render_template("auth.html", page="signup", mode="signup")

    @app.get("/admin")
    def page_admin():
        if not g.viewer.user:
            return redirect("/login?next=/admin")
        if not g.viewer.is_admin:
            abort(404)
        return render_template("admin.html", page="admin")

    @app.get("/admin/problems/new")
    @app.get("/admin/problems/<slug>")
    def page_admin_problem(slug=None):
        if not g.viewer.user:
            return redirect(f"/login?next={request.path}")
        if not g.viewer.is_admin or (slug and not problemstore.exists(slug)):
            abort(404)
        return render_template("admin_problem.html", page="admin", slug=slug or "")

    @app.get("/submissions")
    def page_submissions():
        return render_template("submissions.html", page="submissions")

    @app.get("/submissions/<int:submission_id>")
    def page_result(submission_id):
        return render_template("result.html", page="result", submission_id=submission_id)

    @app.get("/api")
    def api_index():
        return jsonify({"name": f"{config.SITE_NAME} API", "endpoints": [
            "GET /api/problems", "GET /api/problems/<slug>", "POST /api/submit",
            "POST /api/run-sample", "GET /api/submissions", "GET /api/submissions/<id>",
            "POST /api/submissions/<id>/sample-run", "GET /api/stream",
            "GET /api/inspector/state", "POST /api/inspector/stress", "GET /api/judge/status",
            "POST /api/auth/forgot", "POST /api/auth/reset", "POST /api/auth/email"]})

    def viewer_statuses():
        """Solved / attempted per problem, from THIS viewer's own submissions only."""
        if g.viewer.user:
            return service.db.problem_statuses(user_id=g.viewer.user_id)
        return service.db.problem_statuses(session_id=g.session_id)

    @app.get("/api/problems")
    def problems():
        admin = g.viewer.is_admin
        return jsonify({"problems": [load_public_problem(s, include_hidden=admin)
                                     for s in list_problem_slugs(include_hidden=admin)],
                        "languages": {k: v["label"] for k, v in config.LANGUAGES.items()},
                        "statuses": viewer_statuses()})

    @app.get("/api/problems/<slug>")
    def problem(slug):
        opened = False
        if request.args.get("contest"):
            opened = contest_opens_problem(visible_contest(request.args["contest"]), slug)
        data = load_public_problem(slug, detail=True, include_hidden=g.viewer.is_admin or opened)
        data["my_status"] = viewer_statuses().get(slug, "unsolved")
        return jsonify(data)

    @app.get("/api/health")
    def health():
        """
        For Docker / a load balancer: 200 when the judge can serve and judge,
        503 otherwise. It checks the things that really break: the database
        answers, every worker thread is alive, and the pool is not shutting down.
        """
        snap = service.pool.snapshot()
        alive = service.pool.threads_alive()
        try:
            service.db.count_by_status()
            db_ok = True
        except Exception:                 # noqa: BLE001 - any database failure means "unhealthy"
            db_ok = False
        ok = db_ok and not snap["closing"] and alive == len(snap["workers"]) > 0
        body = {"ok": ok, "database": db_ok, "workers": len(snap["workers"]), "workers_alive": alive,
                "busy": sum(1 for w in snap["workers"] if w["state"] == "busy"),
                "queue": snap["queue"]["length"], "exams": config.EXAMS_ENABLED}
        response = jsonify(body)
        response.status_code = 200 if ok else 503
        return response

    @app.post("/api/submit")
    def submit():
        problem_slug, language, code = read_code_request()
        rate_limit("submit")
        contest = g.get("contest")
        sid, seq = service.submit(g.viewer, problem_slug, language, code,
                                  contest_id=contest["id"] if contest else None)
        return jsonify({"id": sid, "status": config.PENDING, "seq": seq,
                        "stream": f"/api/stream?submission={sid}&since={seq}"}), 202

    @app.post("/api/run-sample")
    def run_sample():
        problem_slug, language, code = read_code_request()
        rate_limit("run_sample")
        try:
            return jsonify(service.run_sample(problem_slug, language, code))
        except sandbox.SandboxError as exc:
            raise ApiError(500, "judge_error", f"the judge failed: {exc}") from None

    @app.get("/api/submissions")
    def submissions():
        try:
            limit = int(request.args.get("limit", 20))
        except ValueError:
            raise ApiError(400, "invalid_limit", "limit must be an integer") from None
        limit = max(1, min(limit, config.SUBMISSIONS_PAGE_MAX))
        scope = request.args.get("scope", "mine")
        if scope == "all" and g.viewer.is_admin:
            rows = service.db.list_submissions(limit=limit, with_username=True)
        elif g.viewer.user:
            rows = service.db.list_submissions(limit=limit, user_id=g.viewer.user_id, with_username=True)
        else:
            rows = service.db.list_submissions(limit=limit, session_id=g.session_id, anonymous_only=True)
        out = []
        for r in rows:
            item = public_submission(r)
            if "username" in r:
                item["username"] = r["username"]
            out.append(item)
        return jsonify({"submissions": out, "scope": "all" if scope == "all" and g.viewer.is_admin else "mine",
                        "account": public_user(g.viewer.user)})

    @app.get("/api/submissions/<int:submission_id>")
    def submission(submission_id):
        row = own_submission(submission_id)
        data = public_submission(row, detail=True)
        if row["contest_id"]:
            contest = service.db.get_contest_by_id(row["contest_id"])
            if contest:
                data["contest"] = {"slug": contest["slug"], "title": contest["title"],
                                   "exam_mode": bool(contest["exam_mode"])}
        if g.viewer.is_admin and row["user_id"]:
            owner = service.db.get_user(row["user_id"])
            data["username"] = owner["username"] if owner else None
        data["tests"] = [public_test(t) for t in service.db.get_test_results(submission_id)]
        if request.args.get("events") == "1":
            events = []
            for e in service.db.get_events(submission_id):
                details = e["details"]
                if e["source"] == "submission":
                    details = {**details, "message": public_message(
                        details.get("status"), details.get("message"), details.get("failed_test"))}
                    pid = e["pid"]
                else:
                    pid, details = lifecycle_event(g.viewer.is_admin, e["pid"], details)
                events.append({"id": e["id"], "source": e["source"], "step": e["step"],
                               "ts": e["ts"], "pid": pid if g.viewer.is_admin else None,
                               "worker_id": e["worker_id"] if g.viewer.is_admin else None,
                               "details": details})
            data["events"] = events
        return jsonify(data)

    @app.post("/api/submissions/<int:submission_id>/sample-run")
    def submission_sample_run(submission_id):
        """
        Run one of this session's submissions on the PUBLIC sample only, so the
        Result page can show a real side-by-side diff after a Wrong Answer.
        The hidden tests are not involved at all.
        """
        row = own_submission(submission_id, allow_admin=False)
        rate_limit("run_sample")
        try:
            return jsonify(service.run_sample(row["problem_slug"], row["language"], row["source"]))
        except sandbox.SandboxError as exc:
            raise ApiError(500, "judge_error", f"the judge failed: {exc}") from None

    @app.get("/api/stream")
    def stream():
        viewer = g.viewer
        only = request.args.get("submission")
        submission_id = None
        if only is not None:
            if not only.isdigit():
                raise ApiError(400, "invalid_submission", "submission must be an id")
            submission_id = int(only)
            own_submission(submission_id)
        since = request.headers.get("Last-Event-ID") or request.args.get("since")
        if since is not None:
            if not str(since).isdigit():
                raise ApiError(400, "invalid_since", "since / Last-Event-ID must be a number")
            since = int(since)
        # Admins may watch EVERY submission's processes (the Inspector page).
        everything = request.args.get("scope") == "all" and viewer.is_admin
        types = request.args.get("types")
        wanted = set(t.strip() for t in types.split(",") if t.strip()) if types else None

        # Take a slot before anything else; it is given back when the stream
        # ends or the browser goes away (generator closed, or response closed).
        release, refused = service.streams.acquire(request.remote_addr)
        if refused == "server_busy":
            raise ApiError(503, "server_busy", "too many live streams are open; the page retries by itself",
                           headers={"Retry-After": "10"}, retry_after=10)
        if refused:
            raise ApiError(429, "too_many_streams", "too many live streams from this address",
                           headers={"Retry-After": "10"}, retry_after=10)

        # Subscribe BEFORE reading the current state, so nothing that happens
        # in between can be missed.
        try:
            sub = service.broker.subscribe(submission_id=submission_id, since_seq=since)
            state = service.db.get_submission(submission_id) if submission_id is not None else None
        except BaseException:
            release()
            raise

        def generate():
            try:
                yield f"retry: {config.SSE_RETRY_MS}\n\n"
                yield sse_format("hello", {"session": "anonymous",
                                           "seq": service.broker.stats()["published"],
                                           "submission_id": submission_id,
                                           "history_gap": sub.history_gap})
                # Without `since` there is no replay, so tell the client where
                # the submission stands right now. (With `since`, the replayed
                # events already tell the whole story in order.)
                if state is not None and since is None:
                    yield sse_format("snapshot", public_submission(state))

                def emit(event):
                    out = translate_event(service, event, viewer,
                                          allow_admin=submission_id is not None or everything)
                    if out is None:
                        return None, False
                    name, data = out
                    done = (submission_id is not None and name == "submission"
                            and data.get("status") in FINAL_STATUSES)
                    if wanted is not None and name not in wanted and not done:
                        return None, False
                    return sse_format(name, data, event["seq"]), done

                # 1) events replayed from history (only when `since` was given)
                for event in sub.drain():
                    text, done = emit(event)
                    if text:
                        yield text
                    if done:
                        yield sse_format("end", {"submission_id": submission_id})
                        return
                # 2) the submission may already be finished (stream opened late)
                if submission_id is not None:
                    row = service.db.get_submission(submission_id)
                    if row is not None and row["status"] in FINAL_STATUSES:
                        yield sse_format("submission", {**public_submission(row),
                                                        "submission_id": submission_id})
                        yield sse_format("end", {"submission_id": submission_id})
                        return
                # 3) live events
                while True:
                    event = sub.get(timeout=config.SSE_HEARTBEAT_S)
                    if event is None:
                        if sub.closed:          # the server is shutting down
                            yield sse_format("end", {"reason": "server shutting down"})
                            return
                        # A comment line: ignored by EventSource, keeps the
                        # connection alive, and fails if the client has gone.
                        yield ": ping\n\n"
                        continue
                    text, done = emit(event)
                    if text:
                        yield text
                    if done:
                        yield sse_format("end", {"submission_id": submission_id})
                        return
            finally:
                # Runs when the stream ends AND when the browser disconnects
                # (the next write fails and Python closes the generator).
                sub.close()
                release()

        response = Response(stream_with_context(generate()), mimetype="text/event-stream",
                            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        # Also when the generator never started (the client left at once).
        response.call_on_close(lambda: (sub.close(), release()))
        return response

    @app.get("/inspector")
    def page_inspector():
        # The full Inspector shows pids, uids, rlimits, isolation settings and
        # every student's runs: teachers only. Students have /status.
        if not g.viewer.user:
            return redirect(f"/login?next={request.path}")
        if not g.viewer.is_admin:
            return redirect("/status")
        return render_template("inspector.html", page="inspector")

    @app.get("/api/inspector/concepts")
    def inspector_concepts():
        require_admin()
        return jsonify(conceptmod.catalog())

    @app.get("/api/inspector/state")
    def inspector_state():
        require_admin()
        return jsonify(service.inspector_state())

    @app.get("/status")
    def page_status():
        return render_template("status.html", page="status")

    @app.get("/api/judge/status")
    def judge_status():
        """
        The public, read-only view: how busy the judge is. Counts only: no
        pids, uids, submission ids, limits or isolation settings.
        """
        snap = service.pool.snapshot()
        return jsonify({"online": not snap["closing"],
                        "workers": len(snap["workers"]),
                        "busy": sum(1 for w in snap["workers"] if w["state"] == "busy"),
                        "queued": snap["queue"]["length"]})

    @app.post("/api/inspector/stress")
    def inspector_stress():
        # Teacher only: 20 submissions with infinite loops and a fork bomb keep
        # every worker busy, so anyone else pressing it would delay every
        # student's verdict (about 0.3 s -> 16 s after three presses).
        require_admin()
        rate_limit("stress")
        return jsonify(service.stress(g.viewer)), 202

    # ---------------------------------------------------------------- contests
    def contest_summary(contest):
        return {"slug": contest["slug"], "title": contest["title"], "starts_at": contest["starts_at"],
                "ends_at": contest["ends_at"], "phase": contestmod.phase(contest),
                "exam_mode": bool(contest["exam_mode"]), "max_exits": contest["max_exits"],
                "hidden": bool(contest["hidden"]), "problem_count": len(service.db.contest_problems(contest["id"]))}

    def contest_table(contest):
        problems = service.db.contest_problems(contest["id"])
        return contestmod.standings(contest, problems, service.db.contest_submissions(contest["id"]))

    def problem_titles(slugs):
        titles = {}
        for slug in slugs:
            try:
                titles[slug] = problemstore.read_meta(slug).get("title", slug)
            except (OSError, ValueError):
                titles[slug] = slug
        return titles

    @app.get("/api/contests")
    def contests():
        rows = service.db.list_contests(include_hidden=g.viewer.is_admin)
        return jsonify({"contests": [contest_summary(c) for c in rows], "server_time": time.time()})

    @app.get("/api/contests/<slug>")
    def contest_detail(slug):
        contest = visible_contest(slug)
        data = contest_summary(contest)
        data["description"] = contest["description"]
        data["server_time"] = time.time()
        data["problems"] = []
        if g.viewer.is_admin or data["phase"] != "upcoming":
            table = contest_table(contest)
            mine = next((r for r in table["rows"] if g.viewer.user and r["username"] == g.viewer.user["username"]), None)
            for i, slug_ in enumerate(table["problems"]):
                try:
                    meta = problemstore.read_meta(slug_)
                except (OSError, ValueError):
                    continue
                cell = mine["cells"][slug_] if mine else None
                data["problems"].append({
                    "letter": contestmod.letter(i), "slug": slug_, "title": meta.get("title", slug_),
                    "difficulty": meta.get("difficulty", "Easy"),
                    "solved_by": sum(1 for r in table["rows"] if r["cells"][slug_]["solved"]),
                    "tried_by": sum(1 for r in table["rows"] if r["cells"][slug_]["solved"] or r["cells"][slug_]["attempts"]),
                    "mine": None if cell is None else ("solved" if cell["solved"] else "attempted" if cell["attempts"] else None),
                })
        data["participating"] = bool(g.viewer.user)
        return jsonify(data)

    @app.get("/api/contests/<slug>/standings")
    def contest_standings(slug):
        contest = visible_contest(slug)
        table = contest_table(contest) if (g.viewer.is_admin or contestmod.phase(contest) != "upcoming") \
            else {"problems": [], "rows": [], "first_solves": {}}
        titles = problem_titles(table["problems"])
        if g.viewer.is_admin and contest["exam_mode"]:
            # Only the teacher sees how often each student left the exam.
            counts = service.db.contest_event_counts(contest["id"])
            by_name = {}
            for user_id, entry in counts.items():
                owner = service.db.get_user(user_id)
                if owner:
                    by_name[owner["username"]] = entry
            # A student who left the exam but has not submitted yet has no row:
            # add one, so the teacher sees them (and can unlock them).
            listed = {r["username"] for r in table["rows"]}
            for name in sorted(set(by_name) - listed, key=str.lower):
                table["rows"].append({"username": name, "solved": 0, "penalty": 0, "last_ac_min": 0,
                                      "rank": len(table["rows"]) + 1,
                                      "cells": {p: {"solved": False, "attempts": 0, "time_min": None, "pending": 0}
                                                for p in table["problems"]}})
            for row in table["rows"]:
                row["integrity"] = by_name.get(row["username"], {"total": 0})
                owner = service.db.get_user_by_name(row["username"])
                row["locked"] = bool(owner and service.db.exam_state(contest["id"], owner["id"])["locked"])
        return jsonify({**contest_summary(contest), "server_time": time.time(),
                        "problems": [{"letter": contestmod.letter(i), "slug": p, "title": titles[p]}
                                     for i, p in enumerate(table["problems"])],
                        "rows": table["rows"], "first_solves": table["first_solves"],
                        "me": g.viewer.user["username"] if g.viewer.user else None})

    # ------------------------------------------------------------ announcements
    ANNOUNCEMENT_MAX = 500

    def announcement_payload(row, admin):
        data = {"id": row["id"], "body": row["body"], "created_at": row["created_at"]}
        if admin:
            data["created_by"] = row["created_by"]
        return data

    @app.get("/api/contests/<slug>/announcements")
    def contest_announcements(slug):
        """Polled every few seconds by open contest and problem pages (cheap: "after" = last id seen)."""
        contest = visible_contest(slug)
        try:
            after = max(0, int(request.args.get("after", 0)))
        except ValueError:
            after = 0
        rows = service.db.list_announcements(contest["id"], after)
        return jsonify({"announcements": [announcement_payload(r, g.viewer.is_admin) for r in rows],
                        "server_time": time.time()})

    @app.post("/api/admin/contests/<slug>/announcements")
    def admin_add_announcement(slug):
        require_admin()
        contest = admin_contest(slug)
        body = read_json().get("body")
        if not isinstance(body, str) or not body.strip():
            raise ApiError(400, "missing_fields", "write the announcement")
        body = body.strip()
        if len(body) > ANNOUNCEMENT_MAX:
            raise ApiError(400, "too_long", f"an announcement is at most {ANNOUNCEMENT_MAX} characters")
        aid = service.db.add_announcement(contest["id"], body, g.viewer.user["username"])
        return jsonify({"id": aid, "announcements": [announcement_payload(r, True)
                                                     for r in service.db.list_announcements(contest["id"])]}), 201

    @app.delete("/api/admin/contests/<slug>/announcements/<int:announcement_id>")
    def admin_delete_announcement(slug, announcement_id):
        require_admin()
        contest = admin_contest(slug)
        if not service.db.delete_announcement(contest["id"], announcement_id):
            raise ApiError(404, "not_found", "no such announcement")
        return jsonify({"announcements": [announcement_payload(r, True)
                                          for r in service.db.list_announcements(contest["id"])]})

    @app.get("/api/contests/<slug>/standings.csv")
    def contest_standings_csv(slug):
        require_admin()
        contest = visible_contest(slug)
        table = contest_table(contest)
        body = contestmod.standings_csv(contest, table, problem_titles(table["problems"]))
        return Response(body, mimetype="text/csv", headers={
            "Content-Disposition": f'attachment; filename="{contest["slug"]}-standings.csv"'})

    @app.post("/api/contests/<slug>/integrity")
    def contest_integrity(slug):
        """
        Exam mode: the exam page reports when the student leaves it. A web page
        cannot STOP a student from switching windows (the browser does not
        allow that), but it can notice and record it, with the time.
        """
        contest = visible_contest(slug)
        if not g.viewer.user or not contest["exam_mode"] or contestmod.phase(contest) != "running":
            return jsonify({"recorded": False})
        body = read_json()
        kind = body.get("kind")
        if kind not in contestmod.EVENT_KINDS:
            raise ApiError(400, "invalid_event", "unknown event kind")
        detail = str(body.get("detail", ""))[:200]
        # At most 120 records a minute per student, so a script cannot flood the table.
        if service.db.count_recent_contest_events(contest["id"], g.viewer.user_id, time.time() - 60) >= 120:
            return jsonify({"recorded": False})
        service.db.add_contest_event(contest["id"], g.viewer.user_id, kind, detail)
        return jsonify({"recorded": True, **exam_status_for(contest)})

    def exam_status_for(contest):
        state = service.db.exam_state(contest["id"], g.viewer.user_id)
        limit = contest["max_exits"]
        if limit and not state["locked"] and state["exits"] >= limit:
            service.db.lock_exam(contest["id"], g.viewer.user_id)
            state["locked"] = True
        return {"locked": state["locked"], "exits": state["exits"], "max_exits": limit,
                "exits_left": None if not limit else max(0, limit - state["exits"])}

    @app.get("/api/contests/<slug>/exam-status")
    def contest_exam_status(slug):
        contest = visible_contest(slug)
        if not g.viewer.user or not contest["exam_mode"]:
            return jsonify({"locked": False, "exits": 0, "max_exits": 0, "exits_left": None})
        return jsonify(exam_status_for(contest))

    # ------------------------------------------------------- admin: contests
    def admin_contest(slug):
        contest = service.db.get_contest(slug)
        if contest is None:
            raise ApiError(404, "contest_not_found", f"unknown contest: {slug!r}")
        return contest

    def admin_contest_payload(contest):
        return {**contest_summary(contest), "description": contest["description"],
                "problems": service.db.contest_problems(contest["id"])}

    @app.get("/api/admin/contests")
    def admin_contests():
        require_admin()
        return jsonify({"contests": [contest_summary(c) for c in service.db.list_contests(include_hidden=True)]})

    @app.get("/api/admin/contests/<slug>")
    def admin_contest_get(slug):
        require_admin()
        return jsonify(admin_contest_payload(admin_contest(slug)))

    @app.post("/api/admin/contests")
    def admin_contest_create():
        require_admin()
        try:
            slug, title, description, start, end, problems, exam_mode, max_exits = contestmod.clean(
                read_json(), creating=True, known_problems=set(problemstore.list_slugs()))
        except contestmod.ContestError as exc:
            raise ApiError(400, "invalid_contest", str(exc)) from None
        if service.db.get_contest(slug):
            raise ApiError(409, "contest_exists", f"a contest with the slug '{slug}' already exists")
        contest_id = service.db.create_contest(slug, title, description, start, end)
        service.db.update_contest(contest_id, title, description, start, end, exam_mode, max_exits)
        service.db.set_contest_problems(contest_id, problems)
        return jsonify(admin_contest_payload(service.db.get_contest(slug))), 201

    @app.put("/api/admin/contests/<slug>")
    def admin_contest_update(slug):
        require_admin()
        contest = admin_contest(slug)
        try:
            _, title, description, start, end, problems, exam_mode, max_exits = contestmod.clean(
                read_json(), creating=False, known_problems=set(problemstore.list_slugs()))
        except contestmod.ContestError as exc:
            raise ApiError(400, "invalid_contest", str(exc)) from None
        service.db.update_contest(contest["id"], title, description, start, end, exam_mode, max_exits)
        service.db.set_contest_problems(contest["id"], problems)
        return jsonify(admin_contest_payload(service.db.get_contest(slug)))

    @app.post("/api/admin/contests/<slug>/visibility")
    def admin_contest_visibility(slug):
        require_admin()
        contest = admin_contest(slug)
        service.db.set_contest_hidden(contest["id"], bool(read_json().get("hidden")))
        return jsonify(admin_contest_payload(service.db.get_contest(slug)))

    @app.post("/api/admin/contests/<slug>/unlock")
    def admin_contest_unlock(slug):
        require_admin()
        contest = admin_contest(slug)
        user = service.db.get_user_by_name(str(read_json().get("username", "")))
        if user is None:
            raise ApiError(404, "user_not_found", "unknown account")
        released = service.db.unlock_exam(contest["id"], user["id"], g.viewer.user["username"])
        return jsonify({"unlocked": bool(released), "username": user["username"]})

    @app.delete("/api/admin/contests/<slug>")
    def admin_contest_delete(slug):
        require_admin()
        contest = admin_contest(slug)
        if read_json().get("confirm") != slug:
            raise ApiError(400, "confirm_required", "send {\"confirm\": \"<slug>\"} to delete")
        service.db.delete_contest(contest["id"])
        return jsonify({"deleted": slug})

    # --------------------------------------------------- admin: one student
    @app.get("/api/admin/users/<username>")
    def admin_user(username):
        require_admin()
        user = service.db.get_user_by_name(username)
        if user is None:
            raise ApiError(404, "user_not_found", f"no account {username!r}")
        subs = service.db.list_submissions(limit=100000, user_id=user["id"])
        verdicts = {}
        per_problem = {}
        for s_ in reversed(subs):                               # oldest first
            verdicts[s_["status"]] = verdicts.get(s_["status"], 0) + 1
            p = per_problem.setdefault(s_["problem_slug"], {"problem": s_["problem_slug"], "attempts": 0,
                                                            "solved": False, "first_ac_id": None,
                                                            "last_id": None, "last_status": None})
            p["attempts"] += 1
            p["last_id"], p["last_status"] = s_["id"], s_["status"]
            if s_["status"] == config.ACCEPTED and not p["solved"]:
                p["solved"], p["first_ac_id"] = True, s_["id"]
        titles = problem_titles(per_problem)
        for slug_, p in per_problem.items():
            p["title"] = titles[slug_]
        return jsonify({
            "user": {"username": user["username"], "is_admin": bool(user["is_admin"]), "email": user["email"],
                     "created_at": user["created_at"], "last_login_at": user["last_login_at"]},
            "totals": {"submissions": len(subs), "solved": sum(p["solved"] for p in per_problem.values()),
                       "tried": len(per_problem), "verdicts": verdicts},
            "problems": sorted(per_problem.values(), key=lambda p: p["problem"]),
            "submissions": [public_submission(r) for r in subs[:300]],
            "exam_events": [{**e, "label": contestmod.EVENT_KINDS.get(e["kind"], e["kind"])}
                            for e in service.db.contest_events_of_user(user["id"])] if config.EXAMS_ENABLED else [],
        })

    # ------------------------------------------- admin: accounts in bulk
    @app.post("/api/admin/users/bulk")
    def admin_bulk_users():
        """
        Create many student accounts at once (a class list). Each one gets a
        random password, returned ONCE in this answer (the server keeps only
        the hash), so the teacher can print or download them right away.
        Only with exams on: in practice mode students sign up themselves.
        """
        if not config.EXAMS_ENABLED:
            raise ApiError(404, "exams_off", "class accounts are only available with exams on (JUDGE_EXAMS=1)")
        require_admin()
        body = read_json()
        rows = body.get("users")
        if not isinstance(rows, list) or not rows:
            raise ApiError(400, "missing_users", "send {\"users\": [{\"username\": ...}, ...]}")
        if len(rows) > config.BULK_USERS_MAX:
            raise ApiError(400, "too_many_users", f"at most {config.BULK_USERS_MAX} accounts per upload")
        created, skipped, seen = [], [], set()
        for row in rows:
            username = (row.get("username") if isinstance(row, dict) else row) or ""
            username = str(username).strip()
            password = row.get("password") if isinstance(row, dict) else None
            key = username.lower()
            if not username or key in seen:
                if username:
                    skipped.append({"username": username, "reason": "listed twice"})
                continue
            seen.add(key)
            try:
                auth.validate_username(username)
                password = auth.validate_password(password, username) if password else auth.readable_password()
            except auth.ValidationError as exc:
                skipped.append({"username": username, "reason": str(exc)})
                continue
            try:
                service.db.create_user(username, auth.hash_password(password))
            except sqlite3.IntegrityError:
                skipped.append({"username": username, "reason": "already exists"})
                continue
            created.append({"username": username, "password": password})
        return jsonify({"created": created, "skipped": skipped}), 201 if created else 200

    @app.post("/api/admin/users/<username>/reset-password")
    def admin_reset_password(username):
        require_admin()
        user = service.db.get_user_by_name(username)
        if user is None:
            raise ApiError(404, "user_not_found", f"no account {username!r}")
        password = auth.readable_password()
        service.db.set_password(user["id"], auth.hash_password(password))   # also logs them out
        return jsonify({"username": user["username"], "password": password})

    # ----------------------------------------------- admin: similarity check
    @app.get("/api/admin/similarity")
    def admin_similarity():
        require_admin()
        problem_slug = request.args.get("problem", "")
        if not problemstore.exists(problem_slug):
            raise ApiError(400, "unknown_problem", "choose a problem")
        contest_id = None
        if request.args.get("contest"):
            contest_id = admin_contest(request.args["contest"])["id"]
        try:
            threshold = min(1.0, max(0.0, float(request.args.get("threshold", 0.5))))
        except ValueError:
            raise ApiError(400, "invalid_threshold", "threshold must be a number between 0 and 1") from None
        result = similarity.compare_submissions(
            service.db.submissions_of_problem(problem_slug, contest_id), threshold=threshold)
        return jsonify({**result, "problem": problem_slug, "threshold": threshold})

    @app.get("/api/admin/similarity/pair")
    def admin_similarity_pair():
        require_admin()
        try:
            a = service.db.get_submission(int(request.args.get("a", "")))
            b = service.db.get_submission(int(request.args.get("b", "")))
        except ValueError:
            a = b = None
        if not a or not b:
            raise ApiError(404, "submission_not_found", "unknown submission")
        lines_a, lines_b = similarity.shared_lines(a["source"], b["source"], a["language"])
        fp_a = similarity.fingerprints(similarity.normalize(a["source"], a["language"]))
        fp_b = similarity.fingerprints(similarity.normalize(b["source"], b["language"]))

        def side(row, lines):
            owner = service.db.get_user(row["user_id"]) if row["user_id"] else None
            return {"submission_id": row["id"], "username": owner["username"] if owner else "anonymous",
                    "language": row["language"], "status": row["status"], "source": row["source"],
                    "shared_lines": lines}
        return jsonify({"score": round(similarity.score(fp_a, fp_b), 3),
                        "a": side(a, lines_a), "b": side(b, lines_b)})

    # ---------------------------------------------------------------- accounts
    @app.get("/api/auth/me")
    def auth_me():
        user = public_user(g.viewer.user)
        if user:
            # The email is shown only to its own account (and to admins elsewhere).
            user["email"] = service.db.get_user(g.viewer.user["id"])["email"]
        return jsonify({"user": user, "allow_signup": config.ALLOW_SIGNUP,
                        "email_reset": config.EMAIL_RESET_ENABLED})

    @app.post("/api/auth/signup")
    def auth_signup():
        if not config.ALLOW_SIGNUP:
            raise ApiError(403, "signup_closed", "new accounts are disabled on this server")
        body = read_json()
        rate_limit("auth")
        try:
            username = auth.validate_username(body.get("username"))
            password = auth.validate_password(body.get("password"), username)
            email = auth.validate_email(body.get("email"))
        except auth.ValidationError as exc:
            raise ApiError(400, "invalid_account", str(exc)) from None
        try:
            user_id = service.db.create_user(username, auth.hash_password(password), email=email)
        except sqlite3.IntegrityError:
            if email and service.db.get_user_by_email(email):
                raise ApiError(409, "email_taken", "another account already uses this email") from None
            raise ApiError(409, "username_taken", "this username is already taken") from None
        moved = log_in(user_id)
        return jsonify({"user": {"username": username, "is_admin": False},
                        "moved_submissions": moved}), 201

    @app.post("/api/auth/login")
    def auth_login():
        body = read_json()
        rate_limit("auth")
        username, password = body.get("username"), body.get("password")
        if not isinstance(username, str) or not isinstance(password, str) or len(password) > 1024:
            raise ApiError(400, "missing_fields", "username and password are required")
        name = username.strip().lower()[:64]
        wait = service.login_guard.locked_for(name)
        if wait:
            # Locked: refuse even the RIGHT password, without checking it (but
            # after the same delay as a check, so the timing tells nothing).
            auth.burn_time(password)
            seconds = max(1, int(wait + 0.999))
            raise ApiError(429, "account_locked", f"too many wrong passwords for this account; "
                                                  f"try again in {seconds} s",
                           headers={"Retry-After": str(seconds)}, retry_after=seconds)
        user = service.db.get_user_by_name(username)
        if user is None:
            auth.burn_time(password)           # same delay as a real check
            ok = False
        else:
            ok = auth.verify_password(password, user["password_hash"])
        if not ok:
            # The same counting for real and unknown names (no enumeration),
            # and one message for "no such user" and "wrong password".
            service.login_guard.failed(name)
            raise ApiError(401, "invalid_credentials", "wrong username or password")
        service.login_guard.succeeded(name)
        moved = log_in(user["id"])
        return jsonify({"user": public_user(user), "moved_submissions": moved})

    @app.post("/api/auth/password")
    def auth_change_password():
        """
        A logged-in user changes their own password. The current password is
        required (a stolen, still-open browser alone is not enough). Every
        other login session of the account is ended; this browser gets a new
        session so the user stays logged in here.
        """
        user = g.viewer.user
        if not user:
            raise ApiError(401, "login_required", "log in first")
        body = read_json()
        rate_limit("auth")
        current, new = body.get("current_password"), body.get("new_password")
        if not isinstance(current, str) or not isinstance(new, str) or len(current) > 1024:
            raise ApiError(400, "missing_fields", "current_password and new_password are required")
        full = service.db.get_user(user["id"])
        if not auth.verify_password(current, full["password_hash"]):
            raise ApiError(403, "wrong_password", "your current password is not correct")
        try:
            auth.validate_password(new, user["username"])
        except auth.ValidationError as exc:
            raise ApiError(400, "invalid_password", str(exc)) from None
        if new == current:
            raise ApiError(400, "same_password", "choose a password different from the current one")
        service.db.set_password(user["id"], auth.hash_password(new))     # ends every session
        log_in(user["id"])                                               # a fresh one for this browser
        return jsonify({"user": public_user(full), "changed": True})

    @app.post("/api/auth/email")
    def auth_change_email():
        """Add, change or remove (empty) the email of the logged-in account. Needs the password."""
        user = g.viewer.user
        if not user:
            raise ApiError(401, "login_required", "log in first")
        body = read_json()
        rate_limit("auth")
        current = body.get("current_password")
        if not isinstance(current, str) or len(current) > 1024:
            raise ApiError(400, "missing_fields", "current_password is required")
        full = service.db.get_user(user["id"])
        if not auth.verify_password(current, full["password_hash"]):
            raise ApiError(403, "wrong_password", "your current password is not correct")
        try:
            email = auth.validate_email(body.get("email"))
        except auth.ValidationError as exc:
            raise ApiError(400, "invalid_email", str(exc)) from None
        try:
            service.db.set_email(user["id"], email)
        except sqlite3.IntegrityError:
            raise ApiError(409, "email_taken", "another account already uses this email") from None
        return jsonify({"email": email})

    @app.post("/api/auth/forgot")
    def auth_forgot():
        """
        Email a one-time reset link. The answer is the same whether or not the
        account exists or has an email, so this cannot be used to find out who
        is registered. The mail is sent in the background.
        """
        if not config.EMAIL_RESET_ENABLED:
            raise ApiError(404, "email_reset_off", "password reset by email is not set up on this server; "
                                                   "ask your teacher for a new password")
        body = read_json()
        rate_limit("forgot")
        login = body.get("login")
        if not isinstance(login, str) or not login.strip() or len(login) > 254:
            raise ApiError(400, "missing_fields", "enter your username or email")
        login = login.strip()
        user = service.db.get_user_by_email(login) if "@" in login else service.db.get_user_by_name(login)
        # At most 3 emails an hour to one account, however many people ask.
        if user and user["email"] and not service.limiter.check("forgot_account", [(f"user:{user['id']}", (3, 3600))]):
            token, token_hash = auth.new_token()
            service.db.create_password_reset(token_hash, user["id"], config.RESET_TTL_S)
            link = f"{config.PUBLIC_URL}/reset-password#token={token}"
            minutes = config.RESET_TTL_S // 60
            mailmod.send_in_background(
                user["email"], f"Reset your {config.SITE_NAME} password",
                f"Hello {user['username']},\n\n"
                f"Someone (hopefully you) asked to reset the password of your account on {config.SITE_NAME}.\n"
                f"Open this link within {minutes} minutes to choose a new password (it works once):\n\n"
                f"{link}\n\n"
                f"If you did not ask for this, ignore this email: your password stays the same.\n")
        return jsonify({"ok": True, "message": "If an account with that username or email has an email "
                                               "address, a reset link is on its way. Check your inbox and spam."})

    @app.post("/api/auth/reset")
    def auth_reset():
        """Choose a new password with the token from the email. Logs in on success."""
        if not config.EMAIL_RESET_ENABLED:
            raise ApiError(404, "email_reset_off", "password reset by email is not set up on this server")
        body = read_json()
        rate_limit("auth")
        token, new = body.get("token"), body.get("password")
        if not isinstance(token, str) or not token or len(token) > 200 or not isinstance(new, str):
            raise ApiError(400, "missing_fields", "token and password are required")
        token_hash = auth.token_hash(token)
        # Validate the password before using the token, so a weak password
        # does not burn the link.
        owner = service.db.user_of_reset(token_hash)
        try:
            auth.validate_password(new, owner["username"] if owner else "")
        except auth.ValidationError as exc:
            raise ApiError(400, "invalid_password", str(exc)) from None
        user_id = service.db.reset_password_with_token(token_hash, auth.hash_password(new))
        if user_id is None:
            raise ApiError(400, "invalid_token", "this reset link is not valid anymore: it was used, "
                                                 "it expired, or a newer one was sent. Ask for a new one.")
        log_in(user_id)
        return jsonify({"user": public_user(service.db.get_user(user_id)), "reset": True})

    @app.post("/api/auth/logout")
    def auth_logout():
        token = request.cookies.get(config.AUTH_COOKIE, "")
        if token:
            service.db.delete_auth_session(auth.token_hash(token))
        g.clear_auth_cookie = True
        return jsonify({"user": None})

    # ---------------------------------------------------------------- admin
    def admin_problem_payload(slug):
        meta = problemstore.read_meta(slug)
        folder = _problem_dir(slug)
        with open(os.path.join(folder, "statement.md"), encoding="utf-8") as f:
            statement = f.read()
        with open(os.path.join(folder, "sample.in"), encoding="utf-8") as f:
            sample_in = f.read()
        with open(os.path.join(folder, "sample.out"), encoding="utf-8") as f:
            sample_out = f.read()
        return {"slug": slug, "index": meta.get("index", ""), "title": meta.get("title", slug),
                "difficulty": meta.get("difficulty", "Easy"), "tags": meta.get("tags", []),
                "time_limit_ms": meta.get("time_limit_ms", config.DEFAULT_TIME_LIMIT_MS),
                "memory_limit_mb": meta.get("memory_limit_mb", config.DEFAULT_MEMORY_LIMIT_MB),
                "checker": compare.normalize_checker(meta.get("checker")),
                "hidden": bool(meta.get("hidden", False)), "validation": meta.get("validation"),
                "submissions_count": len(service.db.finished_ids_of_problem(slug)),
                "assets": problemstore.list_assets(slug),
                "updated_at": meta.get("updated_at"), "statement": statement,
                "sample_input": sample_in, "sample_output": sample_out,
                "tests": problemstore.tests_info(slug)}

    def admin_slug(slug):
        if not problemstore.exists(slug):
            raise ApiError(404, "problem_not_found", f"unknown problem: {slug!r}")
        return slug

    @app.get("/api/admin/problems")
    def admin_problems():
        require_admin()
        counts = {}
        for row in service.db.list_submissions(limit=100000):
            c = counts.setdefault(row["problem_slug"], {"submissions": 0, "accepted": 0})
            c["submissions"] += 1
            c["accepted"] += row["status"] == config.ACCEPTED
        items = []
        for slug in problemstore.list_slugs():
            meta = problemstore.read_meta(slug)
            items.append({"slug": slug, "index": meta.get("index", ""), "title": meta.get("title", slug),
                          "difficulty": meta.get("difficulty", "Easy"), "tags": meta.get("tags", []),
                          "hidden": bool(meta.get("hidden", False)), "validation": meta.get("validation"),
                "submissions_count": len(service.db.finished_ids_of_problem(slug)),
                "assets": problemstore.list_assets(slug),
                          "tests": problemstore.tests_info(slug), **counts.get(slug, {"submissions": 0, "accepted": 0})})
        return jsonify({"problems": items, "next_index": problemstore.next_index(),
                        "users": service.db.list_users()})

    @app.get("/api/admin/problems/<slug>")
    def admin_problem(slug):
        require_admin()
        return jsonify(admin_problem_payload(admin_slug(slug)))

    @app.post("/api/admin/problems")
    def admin_create_problem():
        require_admin()
        try:
            slug = problemstore.save_problem(read_json(), creating=True)
        except problemstore.ProblemStoreError as exc:
            raise ApiError(400, "invalid_problem", str(exc)) from None
        return jsonify(admin_problem_payload(slug)), 201

    @app.put("/api/admin/problems/<slug>")
    def admin_update_problem(slug):
        require_admin()
        admin_slug(slug)
        try:
            problemstore.save_problem(read_json(), slug=slug)
        except problemstore.ProblemStoreError as exc:
            raise ApiError(400, "invalid_problem", str(exc)) from None
        return jsonify(admin_problem_payload(slug))

    @app.delete("/api/admin/problems/<slug>")
    def admin_delete_problem(slug):
        require_admin()
        admin_slug(slug)
        if read_json().get("confirm") != slug:
            raise ApiError(400, "confirm_required", "send {\"confirm\": \"<slug>\"} to delete")
        problemstore.delete_problem(slug)
        return jsonify({"deleted": slug})

    @app.post("/api/admin/problems/<slug>/visibility")
    def admin_visibility(slug):
        require_admin()
        admin_slug(slug)
        hidden = bool(read_json().get("hidden"))
        if not hidden and problemstore.tests_info(slug)["count"] == 0:
            raise ApiError(400, "no_tests", "upload tests before publishing")
        problemstore.set_hidden(slug, hidden)
        return jsonify(admin_problem_payload(slug))

    @app.post("/api/admin/problems/<slug>/tests")
    def admin_upload_tests(slug):
        require_admin()
        admin_slug(slug)
        upload = request.files.get("file")
        if upload is None:
            raise ApiError(400, "missing_file", "send the ZIP as multipart form field 'file'")
        try:
            info = problemstore.replace_tests(slug, upload.read(problemstore.MAX_ZIP_BYTES + 1))
        except problemstore.ProblemStoreError as exc:
            raise ApiError(400, "invalid_tests", str(exc)) from None
        return jsonify({**admin_problem_payload(slug), "uploaded": info})

    @app.post("/api/admin/problems/<slug>/validate")
    def admin_validate(slug):
        require_admin()
        admin_slug(slug)
        body = read_json()
        language, code = body.get("language"), body.get("code")
        if language not in config.LANGUAGES or not isinstance(code, str) or not code.strip():
            raise ApiError(400, "missing_fields", "language and code are required")
        if len(code.encode("utf-8")) > config.MAX_CODE_BYTES:
            raise ApiError(413, "code_too_large", "the code is too large")
        if problemstore.tests_info(slug)["count"] == 0:
            raise ApiError(400, "no_tests", "upload tests first")
        rate_limit("validate")
        try:
            result = service.validate_solution(slug, language, code)
        except sandbox.SandboxError as exc:
            raise ApiError(500, "judge_error", f"the judge failed: {exc}") from None
        problemstore.set_validation(slug, {"verdict": result["verdict"], "language": language,
                                           "at": time.time(), "time_ms": result["time_ms"],
                                           "tests": result["total_tests"],
                                           "by": g.viewer.user["username"]})
        return jsonify(result)

    # ------------------------------------------------------------ statement images
    def problem_visible_to_viewer(slug):
        """Same rule as the problem page: public, or admin, or opened by a visible contest."""
        if not problemstore.exists(slug):
            return False
        if g.viewer.is_admin or not problemstore.is_hidden(slug):
            return True
        return any(not c["hidden"] and contest_opens_problem(c, slug)
                   for c in service.db.contests_with_problem(slug))

    @app.get("/problems/<slug>/assets/<name>")
    def problem_asset(slug, name):
        if not problem_visible_to_viewer(slug):
            abort(404)
        path = problemstore.asset_path(slug, name)
        if path is None:
            abort(404)
        # no-cache = "ask the server every time": a replaced or deleted picture is
        # seen at once, and an unchanged one costs only a tiny 304 (ETag).
        response = send_file(path, mimetype=problemstore.asset_mime(name), conditional=True, etag=True, max_age=0)
        response.cache_control.no_cache = True
        response.headers["Content-Disposition"] = "inline"
        return response

    @app.post("/api/admin/problems/<slug>/assets")
    def admin_upload_asset(slug):
        require_admin()
        admin_slug(slug)
        upload = request.files.get("file")
        if upload is None:
            raise ApiError(400, "missing_file", "send the image as multipart form field 'file'")
        try:
            name = problemstore.save_asset(slug, upload.read(problemstore.ASSET_MAX_BYTES + 1), upload.filename)
        except problemstore.ProblemStoreError as exc:
            raise ApiError(400, "invalid_image", str(exc)) from None
        return jsonify({"name": name, "markdown": f"![Describe the picture]({name})",
                        "assets": problemstore.list_assets(slug)}), 201

    @app.delete("/api/admin/problems/<slug>/assets/<name>")
    def admin_delete_asset(slug, name):
        require_admin()
        admin_slug(slug)
        try:
            problemstore.delete_asset(slug, name)
        except problemstore.ProblemStoreError as exc:
            raise ApiError(404, "image_not_found", str(exc)) from None
        return jsonify({"assets": problemstore.list_assets(slug)})

    # ------------------------------------------------------------ rejudge
    @app.post("/api/admin/submissions/<int:submission_id>/rejudge")
    def admin_rejudge_submission(submission_id):
        require_admin()
        if service.db.get_submission(submission_id) is None:
            raise ApiError(404, "submission_not_found", "no such submission")
        ids, seq = service.rejudge([submission_id])
        if not ids:
            raise ApiError(409, "still_judging", "this submission is still being judged")
        return jsonify({"queued": len(ids), "ids": ids, "seq": seq,
                        "stream": f"/api/stream?submission={submission_id}&since={seq}"}), 202

    @app.post("/api/admin/problems/<slug>/rejudge")
    def admin_rejudge_problem(slug):
        require_admin()
        admin_slug(slug)
        body = read_json()
        contest_id = None
        if body.get("contest"):
            contest = service.db.get_contest(str(body["contest"]))
            if contest is None:
                raise ApiError(404, "contest_not_found", "no such contest")
            contest_id = contest["id"]
        if problemstore.tests_info(slug)["count"] == 0:
            raise ApiError(400, "no_tests", "upload tests first")
        ids, seq = service.rejudge(service.db.finished_ids_of_problem(slug, contest_id))
        return jsonify({"queued": len(ids), "seq": seq}), 202

    # ------------------------------------------------------------ reactions
    def reactions_payload():
        grouped = {key: [] for key in reactmod.KEYS}
        for row in service.db.list_reactions():
            if row["verdict"] in grouped:
                grouped[row["verdict"]].append(reactmod.public(row))
        return {"enabled": service.db.get_setting("reactions", "on") == "on",
                "verdicts": reactmod.VERDICT_KEYS, "reactions": grouped}

    @app.get("/api/reactions")
    def api_reactions():
        return jsonify(reactions_payload())

    @app.get("/media/reactions/<int:reaction_id>")
    def media_reaction(reaction_id):
        row = service.db.get_reaction(reaction_id)
        if row is None:
            abort(404)
        try:
            path = reactmod.path_of(row["filename"])
        except reactmod.ReactionError:
            abort(404)
        if not os.path.isfile(path):
            abort(404)
        # conditional=True: Range requests (needed to seek in videos) and 304s.
        response = send_file(path, mimetype=row["mime"], conditional=True, max_age=86400)
        response.headers["Content-Disposition"] = "inline"
        return response

    @app.get("/api/admin/reactions")
    def admin_reactions():
        require_admin()
        payload = reactions_payload()
        sizes = {row["id"]: row["size"] for row in service.db.list_reactions()}
        for items in payload["reactions"].values():
            for item in items:
                item["size"] = sizes.get(item["id"], 0)
        return jsonify(payload)

    @app.post("/api/admin/reactions")
    def admin_add_reaction():
        require_admin()
        verdict = request.form.get("verdict", "")
        upload = request.files.get("file")
        if upload is None:
            raise ApiError(400, "missing_file", "send the picture or video as multipart form field 'file'")
        if verdict in reactmod.KEYS and service.db.count_reactions(verdict) >= reactmod.MAX_PER_VERDICT:
            raise ApiError(400, "too_many", f"at most {reactmod.MAX_PER_VERDICT} reactions per verdict")
        try:
            fields = reactmod.save(upload.read(reactmod.MAX_BYTES + 1), verdict, request.form.get("caption", ""))
        except reactmod.ReactionError as exc:
            raise ApiError(400, "invalid_reaction", str(exc)) from None
        reaction_id = service.db.add_reaction(fields, g.viewer.user["username"])
        return jsonify(reactmod.public(service.db.get_reaction(reaction_id))), 201

    @app.delete("/api/admin/reactions/<int:reaction_id>")
    def admin_delete_reaction(reaction_id):
        require_admin()
        row = service.db.get_reaction(reaction_id)
        if row is None:
            raise ApiError(404, "not_found", "no such reaction")
        service.db.delete_reaction(reaction_id)
        reactmod.delete_file(row["filename"])
        return jsonify({"deleted": reaction_id})

    @app.put("/api/admin/reactions/settings")
    def admin_reaction_settings():
        require_admin()
        body = read_json()
        if not isinstance(body.get("enabled"), bool):
            raise ApiError(400, "missing_fields", "enabled must be true or false")
        service.db.set_setting("reactions", "on" if body["enabled"] else "off")
        return jsonify(reactions_payload())

    return app


# ============================================================================
# Entry point
# ============================================================================
class FriendlyRequestHandler(WSGIRequestHandler):
    """
    The development server speaks plain HTTP. When a browser insists on HTTPS
    (Edge/Chrome "automatic HTTPS", private windows), it sends an encrypted TLS
    "hello" that starts with the bytes 0x16 0x03, and the server would print
    pages of binary garbage. Print one clear line instead.
    """
    _warned_at = 0.0

    def log_error(self, format, *args):
        if self.raw_requestline[:2] == b"\x16\x03":
            return                                   # reported once in log_request below
        super().log_error(format, *args)

    def log_request(self, code="-", size="-"):
        if self.raw_requestline[:2] == b"\x16\x03":
            now = time.time()
            if now - FriendlyRequestHandler._warned_at > 10:
                FriendlyRequestHandler._warned_at = now
                print(f"  ! A browser tried HTTPS on this plain-HTTP server. Open http://127.0.0.1:{config.PORT} "
                      "(with http://, not https://) or turn off 'automatic HTTPS' in the browser.", flush=True)
            return
        super().log_request(code, size)


# ============================================================================
# http:// and https:// on the same port
# ============================================================================
class QuietSSLSocket(ssl.SSLSocket):
    """
    When a browser closes an https connection (for example by leaving a page
    with a live stream), the next read/write fails with an ssl.SSLError.
    Werkzeug treats ConnectionError as an ordinary "client went away" and stays
    quiet, but prints a full traceback for SSLError. Translate it.
    """

    def send(self, data, flags=0):
        try:
            return super().send(data, flags)
        except ssl.SSLError as exc:
            raise ConnectionResetError(str(exc)) from exc

    def read(self, len=1024, buffer=None):
        try:
            return super().read(len, buffer)
        except ssl.SSLError as exc:
            raise ConnectionResetError(str(exc)) from exc


def tls_context():
    """
    Some browsers insist on https:// even for 127.0.0.1. So the server also
    speaks TLS, with a self-signed certificate it creates once (with the
    openssl tool) and keeps next to the database. The browser shows a warning
    for a self-signed certificate the first time ("Advanced" -> "Continue").
    Returns None if openssl is not available (then only http:// works).
    """
    folder = config.TLS_DIR
    cert, key = os.path.join(folder, "cert.pem"), os.path.join(folder, "key.pem")
    if not (os.path.isfile(cert) and os.path.isfile(key)):
        openssl = shutil.which("openssl")
        if openssl is None:
            return None
        os.makedirs(folder, exist_ok=True)
        try:
            # A system tool run once at start-up (never user code).
            subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "825",
                            "-keyout", key, "-out", cert, "-subj", f"/CN={config.SITE_NAME} (local)",
                            "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"],
                           check=True, capture_output=True, timeout=60)
            os.chmod(key, 0o600)
        except (OSError, subprocess.SubprocessError):
            return None
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    context.sslsocket_class = QuietSSLSocket
    return context


def serve_both_protocols(server, context):
    """
    Look at the first byte of every new connection without consuming it
    (MSG_PEEK). A TLS connection always starts with 0x16 ("handshake"); plain
    HTTP starts with a letter ("GET", "POST"). TLS connections are wrapped in
    an SSL socket, so the rest of the server reads plain HTTP from both.
    This runs in the per-connection thread, so a slow client blocks nobody.
    """
    original = server.finish_request

    def finish_request(request, client_address):
        wrapped = None
        try:
            request.settimeout(10)
            first = request.recv(1, socket.MSG_PEEK)
            if not first:
                return
            if first == b"\x16":
                wrapped = context.wrap_socket(request, server_side=True)
                request = wrapped
            request.settimeout(None)
        except (OSError, ssl.SSLError):
            return                          # the browser closed or refused the certificate
        try:
            original(request, client_address)
        finally:
            if wrapped is not None:
                try:
                    wrapped.close()
                except OSError:
                    pass
    server.finish_request = finish_request


def _exit_on_sigterm(signum, frame):
    # `docker stop` sends SIGTERM. Python's default would kill us without
    # running `finally` blocks; turning it into SystemExit lets the server loop
    # end normally so service.stop() below can shut the workers down cleanly.
    raise SystemExit(0)


def _raise_open_file_limit():
    """
    Every open browser stream holds a descriptor. Many systems start programs
    with a soft limit of 1024 although the hard limit is far higher; raise the
    soft limit as far as allowed (capped), so SSE_MAX_STREAMS is reachable.
    """
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = 65536 if hard == resource.RLIM_INFINITY else min(hard, 65536)
    if soft != resource.RLIM_INFINITY and soft < want:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
        except (ValueError, OSError):
            pass


def main():
    service = JudgeService()
    app = create_app(service)
    _raise_open_file_limit()
    recovered = service.start()
    iso = sandbox.get_isolation()
    print(f"{config.SITE_NAME} API on http://{config.HOST}:{config.PORT}", flush=True)
    print(f"  isolation : {iso.description}", flush=True)
    print(f"  workers   : {service.pool.n_workers}, queue capacity {service.pool.queue.capacity}, "
          f"re-queued after restart: {recovered}", flush=True)
    print(f"  database  : {service.db.path}", flush=True)
    signal.signal(signal.SIGTERM, _exit_on_sigterm)
    # threaded=True: every request (and every open SSE stream) gets its own
    # thread. One single process: a second one would start a second worker pool.
    server = make_server(config.HOST, config.PORT, app, threaded=True,
                         request_handler=FriendlyRequestHandler)
    context = tls_context()
    if context is not None:
        serve_both_protocols(server, context)
    shown = "127.0.0.1" if config.HOST in ("0.0.0.0", "127.0.0.1") else config.HOST
    print(f"  open      : http://{shown}:{config.PORT}"
          + (f"   (https://{shown}:{config.PORT} works too, self-signed certificate)" if context else ""),
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        service.stop()


if __name__ == "__main__":
    main()
