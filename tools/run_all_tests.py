#!/usr/bin/env python3
"""
tools/run_all_tests.py - every automatic test of the judge, with one command,
and a report you can open in a browser.

    docker compose exec judge python3 tools/run_all_tests.py

It runs each suite as its own process, in this order, and keeps its output:

  verdicts      every kind of program gets the right verdict (+ reference solutions)
  attacks       26 programs that try to break out of the sandbox
  seccomp       one row per refused system call
  concurrency   worker pool, bounded buffer (semaphores + mutex), no lost or doubled work
  web security  cookies, HSTS, CSRF, login lock, password rule (in-process)
  api           the whole HTTP API against the running server (smoke test)
  streams       the cap on open live streams
  stress        20 mixed submissions at once through the running server

The last three need the server (python3 app.py, or docker compose up); if it is
not running, they are reported as skipped. At the end it prints a summary and
writes test-report.html (next to app.py, so in Docker it appears in your
project folder).

Exit status: 0 if every suite that ran passed.
"""

import argparse
import datetime
import html
import os
import re
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(ROOT, "tools")

# (key, title, OS / security concepts it proves, command, needs the server)
SUITES = [
    ("verdicts", "Verdicts", "fork, execve, wait4, signals, rlimits, chroot of the compiler",
     ["run_verdict_tests.py", "--reference"], False),
    ("attacks", "Sandbox attacks", "chroot, uid drop, rlimits, process groups, kill(-1), seccomp, disk limit",
     ["test_attacks.py"], False),
    ("seccomp", "seccomp filter", "system-call filtering (BPF), one row per refused call",
     ["test_seccomp.py"], False),
    ("concurrency", "Concurrency", "threads, bounded buffer, 2 semaphores + mutex, compare-and-swap, shutdown",
     ["test_concurrency.py"], False),
    ("websec", "Web security", "Secure cookies, HSTS, CSRF, per-account lockout, password rule",
     ["test_web_security.py"], False),
    ("api", "HTTP API", "accounts, admin, contests, hidden-test privacy, SSE, Inspector access",
     ["api_smoke_test.py"], True),
    ("streams", "Live streams", "file descriptors, poll() vs select(), per-address caps",
     ["test_streams.py"], True),
    ("stress", "Stress", "20 submissions at once: the pool, the queue, no zombie left",
     ["stress.py", "--plain"], True),
]
# A suite's own summary line: "33/33 passed", "41/41 checks passed", "26/26 attacks stopped".
SUMMARY = re.compile(r"(\d+)/(\d+) (?:checks )?(?:passed|attacks stopped)")


def server_up(base):
    try:
        with urllib.request.urlopen(base + "/api/health", timeout=3) as resp:
            return resp.status == 200
    except OSError:
        return False


def run_suite(cmd, timeout):
    t0 = time.monotonic()
    try:
        proc = subprocess.run([sys.executable] + cmd, cwd=ROOT, capture_output=True, text=True, timeout=timeout)
        out, code = proc.stdout + proc.stderr, proc.returncode
    except subprocess.TimeoutExpired as exc:
        out, code = (exc.stdout or "") + f"\n[timed out after {timeout} s]", 124
    return out, code, time.monotonic() - t0


def counts(out):
    found = SUMMARY.findall(out)
    if not found:
        return None
    passed, total = (int(x) for x in found[-1])
    return passed, total


def write_report(path, rows, started, isolation):
    total_checks = sum(r["total"] or 0 for r in rows if r["status"] != "skipped")
    passed_checks = sum(r["passed"] or 0 for r in rows if r["status"] != "skipped")
    ok = all(r["status"] in ("passed", "skipped") for r in rows)
    cards = "".join(
        f"""<section class="suite" data-status="{r['status']}">
  <header><span class="badge">{html.escape(r['status'].upper())}</span><h2>{html.escape(r['title'])}</h2>
  <span class="nums">{'' if r['total'] is None else f"{r['passed']}/{r['total']}"}</span>
  <span class="time">{r['seconds']:.1f} s</span></header>
  <p class="concepts">{html.escape(r['concepts'])}</p>
  <details><summary>output</summary><pre>{html.escape(r['output'][-20000:])}</pre></details>
</section>""" for r in rows)
    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Test report · Nova Coding Space</title>
<style>
:root {{ --bg:#140d12; --card:#1d141b; --text:#f4eaf0; --muted:#bba9b5; --ok:#4cc79d; --bad:#ff8a80; --skip:#bbafc0; --accent:#f06a9f; }}
* {{ box-sizing: border-box; }}
body {{ margin:0; background: radial-gradient(900px 500px at 90% -10%, #3a1029, transparent 60%), var(--bg); color:var(--text);
  font: 15px/1.55 system-ui, -apple-system, "Segoe UI", sans-serif; }}
main {{ max-width: 980px; margin: 0 auto; padding: 32px 16px 64px; }}
h1 {{ margin:0 0 4px; font-size: 30px; }} h1 b {{ color: var(--accent); }}
.meta {{ color: var(--muted); margin: 0 0 22px; }}
.total {{ display:flex; gap:16px; flex-wrap:wrap; margin: 0 0 28px; }}
.total > div {{ background: var(--card); border:1px solid #3a2a35; border-radius: 12px; padding: 14px 18px; min-width: 150px; }}
.total .v {{ font: 700 28px ui-monospace, monospace; }} .total .k {{ color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .08em; }}
.suite {{ background: var(--card); border:1px solid #3a2a35; border-radius: 12px; padding: 14px 18px; margin: 0 0 12px; }}
.suite header {{ display:flex; align-items:center; gap:12px; flex-wrap: wrap; }}
.suite h2 {{ margin:0; font-size: 17px; flex: 1; }}
.badge {{ font: 700 11px ui-monospace, monospace; padding: 3px 8px; border-radius: 99px; color:#140d12; background: var(--ok); }}
[data-status="failed"] .badge {{ background: var(--bad); }} [data-status="skipped"] .badge {{ background: var(--skip); }}
[data-status="failed"] {{ border-color: var(--bad); }}
.nums {{ font: 700 16px ui-monospace, monospace; }} .time {{ color: var(--muted); font-size: 13px; }}
.concepts {{ color: var(--muted); margin: 6px 0 4px; }}
details summary {{ cursor: pointer; color: var(--accent); font-size: 13px; }}
pre {{ background:#0e090c; border-radius: 8px; padding: 12px; overflow:auto; font-size: 12px; line-height: 1.45; max-height: 480px; }}
</style></head><body><main>
<h1><b>Nova Coding Space</b> · test report</h1>
<p class="meta">{html.escape(started)} · {html.escape(isolation)}</p>
<div class="total">
  <div><div class="v" style="color:{'var(--ok)' if ok else 'var(--bad)'}">{'ALL PASSED' if ok else 'FAILURES'}</div><div class="k">result</div></div>
  <div><div class="v">{passed_checks}/{total_checks}</div><div class="k">checks</div></div>
  <div><div class="v">{sum(1 for r in rows if r['status'] == 'passed')}/{len(rows)}</div><div class="k">suites passed</div></div>
  <div><div class="v">{sum(r['seconds'] for r in rows):.0f} s</div><div class="k">time</div></div>
</div>
{cards}
</main></body></html>"""
    with open(path, "w", encoding="utf-8") as f:
        f.write(page)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base", default="http://127.0.0.1:5000", help="the running server, for the API suites")
    parser.add_argument("--report", default=os.path.join(ROOT, "test-report.html"))
    parser.add_argument("--only", nargs="*", help="run only these suites (keys: " + ", ".join(s[0] for s in SUITES) + ")")
    args = parser.parse_args()

    sys.path.insert(0, ROOT)
    from judge import sandbox
    isolation = sandbox.get_isolation().description
    started = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    up = server_up(args.base)
    print(f"Nova Coding Space - all tests\nIsolation: {isolation}\nServer at {args.base}: "
          f"{'running' if up else 'NOT running (the API suites are skipped)'}\n")

    rows = []
    for key, title, concepts, cmd, needs_server in SUITES:
        if args.only and key not in args.only:
            continue
        cmd = [os.path.join(TOOLS, cmd[0])] + cmd[1:]
        if needs_server and not up:
            rows.append({"key": key, "title": title, "concepts": concepts, "status": "skipped", "passed": None,
                         "total": None, "seconds": 0.0, "output": "skipped: the server is not running"})
            print(f"  {title:18} SKIPPED (server not running)")
            continue
        print(f"  {title:18} ...", end=" ", flush=True)
        out, code, secs = run_suite(cmd, timeout=900)
        got = counts(out)
        status = "passed" if code == 0 else "failed"
        passed, total = got if got else (None, None)
        if key == "stress" and code == 0 and got is None:
            passed, total = 20, 20     # stress.py prints one line per submission, no N/N line
        rows.append({"key": key, "title": title, "concepts": concepts, "status": status, "passed": passed,
                     "total": total, "seconds": secs, "output": out})
        nums = "" if total is None else f"{passed}/{total}"
        print(f"{status.upper():7} {nums:>9}  {secs:6.1f} s")

    write_report(args.report, rows, started, isolation)
    ran = [r for r in rows if r["status"] != "skipped"]
    checks = sum(r["total"] or 0 for r in ran)
    good = sum(r["passed"] or 0 for r in ran)
    failed = [r["title"] for r in ran if r["status"] != "passed"]
    print(f"\n{good}/{checks} checks in {len(ran)} suites, {sum(r['seconds'] for r in rows):.0f} s"
          + (f"  -  FAILED: {', '.join(failed)}" if failed else "  -  all passed"))
    print(f"Report: {args.report}")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
