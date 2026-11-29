#!/usr/bin/env python3
"""
tools/test_streams.py - the cap on open live streams (Server-Sent Events).

Every open page keeps one /api/stream connection, and each one holds a server
thread and a file descriptor. Without a cap one script could open thousands.
This test, against a RUNNING server (python3 app.py, or docker compose up):

  1. opens as many streams as one address may have (SSE_MAX_STREAMS_PER_IP),
  2. checks that one more is refused with 429 too_many_streams,
  3. checks that code is still judged while they are all open,
  4. closes them and checks that every slot comes back,
  5. checks the total cap (SSE_MAX_STREAMS -> 503 server_busy) directly on
     the StreamSlots class.

Usage:  python3 tools/test_streams.py [--base http://127.0.0.1:5000]
Exit status: 0 if every check passed.
"""

import argparse
import json
import os
import resource
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))


ADMIN = None   # an opener logged in as admin: the stream counts are in the admin-only Inspector


def admin_login(base):
    """Create (or reset) "streams-admin" with tools/manage_users.py, on the server's machine, and log in."""
    import http.cookiejar
    import secrets
    import subprocess
    password = secrets.token_urlsafe(18)
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "manage_users.py")
    env = dict(os.environ, JUDGE_ADMIN_PASSWORD=password)
    for command in ("create-admin", "set-password", "promote"):
        subprocess.run([sys.executable, script, command, "streams-admin"], env=env, capture_output=True, check=False)
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    req = urllib.request.Request(base + "/api/auth/login", headers={"Content-Type": "application/json", "Origin": base},
                                 data=json.dumps({"username": "streams-admin", "password": password}).encode())
    opener.open(req, timeout=30).read()
    return opener


def get_json(base, path):
    with ADMIN.open(base + path, timeout=30) as resp:
        return json.load(resp)


def open_stream(host, port):
    """
    Open one raw SSE request. Returns (socket, HTTP status, text read so far).
    A refused stream is a short, complete response: it is read to the end
    (the request asks the server to close), so its JSON body is all there.
    """
    s = socket.create_connection((host, port), timeout=10)
    s.sendall(f"GET /api/stream HTTP/1.1\r\nHost: {host}:{port}\r\nAccept: text/event-stream\r\n"
              f"Connection: close\r\n\r\n".encode())
    head = b""
    while b"\r\n" not in head:
        chunk = s.recv(256)
        if not chunk:
            break
        head += chunk
    status = int(head.split(b" ", 2)[1]) if head.startswith(b"HTTP/") else 0
    if status != 200:
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            head += chunk
    return s, status, head.decode(errors="replace")


def wait_open(base, want, timeout=15):
    deadline = time.monotonic() + timeout
    n = None
    while time.monotonic() < deadline:
        n = get_json(base, "/api/inspector/state")["streams"]["open"]
        if n == want:
            return n
        time.sleep(0.2)
    return n


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:5000")
    args = parser.parse_args()
    url = urllib.parse.urlparse(args.base)
    host, port = url.hostname, url.port or 80

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft != resource.RLIM_INFINITY and soft < 4096:
        resource.setrlimit(resource.RLIMIT_NOFILE, (min(4096, hard) if hard != resource.RLIM_INFINITY else 4096, hard))

    global ADMIN
    ADMIN = admin_login(args.base)
    # Streams closed just before this test (an earlier test, a closed tab)
    # are counted until the next heartbeat: let them drain first.
    import config
    wait_open(args.base, 0, timeout=config.SSE_HEARTBEAT_S + 5)
    caps = get_json(args.base, "/api/inspector/state")["streams"]
    base_open = caps["open"]
    per_ip = caps["max_per_ip"]
    print(f"Testing {args.base}: {base_open} stream(s) open now, cap {caps['max']} in total, {per_ip} per address\n")

    print(f"[1] {per_ip} streams from one address")
    held, statuses = [], []
    t0 = time.monotonic()
    try:
        for _ in range(per_ip - base_open):
            s, status, _ = open_stream(host, port)
            held.append(s)
            statuses.append(status)
        check(f"all {len(held)} accepted (200)", all(st == 200 for st in statuses),
              f"{sum(st == 200 for st in statuses)} x 200 in {time.monotonic() - t0:.1f} s")
        check("the server counts them", wait_open(args.base, per_ip) == per_ip)

        print("[2] one more from the same address")
        extra, status, body = open_stream(host, port)
        extra.close()
        check("refused with 429 too_many_streams", status == 429 and "too_many_streams" in body,
              f"status {status}")

        print("[3] judging still works while they are all open")
        code = "a, b = map(int, input().split())\nprint(a + b)\n"
        req = urllib.request.Request(args.base + "/api/run-sample",
                                     data=json.dumps({"problem": "sum-two", "language": "python", "code": code}).encode(),
                                     headers={"Content-Type": "application/json", "Origin": args.base})
        t1 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                verdict = json.load(resp)["verdict"]
        except urllib.error.HTTPError as err:
            verdict = f"HTTP {err.code}"
        check("run-sample -> Accepted", verdict == "Accepted", f"{verdict} in {time.monotonic() - t1:.2f} s")
    finally:
        for s in held:
            s.close()

    # The server notices a closed page the next time it writes to it: at the
    # latest the heartbeat, every SSE_HEARTBEAT_S seconds. So wait a bit longer.
    import config
    print(f"[4] closing them gives every slot back (within the {config.SSE_HEARTBEAT_S:g} s heartbeat)")
    t2 = time.monotonic()
    now_open = wait_open(args.base, base_open, timeout=config.SSE_HEARTBEAT_S + 10)
    check("open streams back to where they were", now_open == base_open,
          f"{now_open} open after {time.monotonic() - t2:.1f} s")
    s, status, _ = open_stream(host, port)
    s.close()
    check("a new stream is accepted again", status == 200, f"status {status}")

    print("[5] the total cap (StreamSlots)")
    from app import StreamSlots
    slots = StreamSlots(total=3, per_ip=2)
    r1, _ = slots.acquire("10.0.0.1")
    r2, _ = slots.acquire("10.0.0.1")
    _, why_ip = slots.acquire("10.0.0.1")
    r3, _ = slots.acquire("10.0.0.2")
    _, why_total = slots.acquire("10.0.0.3")
    check("per address -> too_many_streams, in total -> server_busy",
          why_ip == "too_many_streams" and why_total == "server_busy")
    r1()
    r1()   # releasing twice must not give back two slots
    r4, why = slots.acquire("10.0.0.3")
    _, why_again = slots.acquire("10.0.0.4")
    check("a release frees exactly one slot (and a double release is harmless)",
          r4 is not None and why is None and why_again == "server_busy" and slots.snapshot()["open"] == 3)
    for release in (r2, r3, r4):
        release()
    check("all released -> 0 open", slots.snapshot()["open"] == 0)

    passed = sum(results)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
