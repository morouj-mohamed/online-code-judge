#!/usr/bin/env python3
"""
tools/test_web_security.py - the web layer's security rules, tested in-process.

It builds the Flask app around a throw-away database (no worker threads are
started, nothing is judged) and sends real HTTP and HTTPS requests with
Flask's test client:

  [1] cookies: Secure over HTTPS, not over plain HTTP; HSTS over HTTPS for a
      real host name, never for localhost or an IP address
  [2] CSRF: a POST without Origin is refused unless its Referer is this site
  [3] login: per-account lock with a growing delay (also for unknown names),
      and a basic password-strength rule

Usage:  python3 tools/test_web_security.py
Exit status: 0 if every check passed.
"""

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))


def make_app():
    import app as appmod
    tmp = tempfile.mkdtemp(prefix="websec-")
    service = appmod.JudgeService(db_path=os.path.join(tmp, "judge.sqlite3"))
    flask_app = appmod.create_app(service)
    flask_app.testing = True
    return flask_app, service


def cookies_of(response):
    return [v for k, v in response.headers.items() if k.lower() == "set-cookie"]


def test_cookies_and_hsts(flask_app):
    print("[1] Secure cookies and HSTS")
    plain = flask_app.test_client().get("/api/auth/me", base_url="http://judge.example.edu")
    https = flask_app.test_client().get("/api/auth/me", base_url="https://judge.example.edu")
    local = flask_app.test_client().get("/api/auth/me", base_url="https://127.0.0.1:5000")
    check("plain HTTP: session cookie without Secure (it would never come back)",
          cookies_of(plain) and all("Secure" not in c for c in cookies_of(plain)))
    check("HTTPS: session cookie is Secure, HttpOnly and SameSite=Lax",
          cookies_of(https) and all("Secure" in c and "HttpOnly" in c and "SameSite=Lax" in c
                                     for c in cookies_of(https)), cookies_of(https)[0][:80] if cookies_of(https) else "")
    hsts = https.headers.get("Strict-Transport-Security", "")
    check("HTTPS on a real host: Strict-Transport-Security sent", hsts.startswith("max-age="), hsts)
    check("plain HTTP: no HSTS (it would be ignored and is meaningless there)",
          "Strict-Transport-Security" not in plain.headers)
    check("HTTPS on 127.0.0.1: Secure cookie, but no HSTS (it would pin every local site to HTTPS)",
          all("Secure" in c for c in cookies_of(local)) and "Strict-Transport-Security" not in local.headers)


def test_behind_proxy():
    print("[1b] Behind Caddy/nginx (JUDGE_TRUSTED_PROXIES=1, X-Forwarded-Proto: https)")
    import config
    old = config.TRUSTED_PROXIES
    config.TRUSTED_PROXIES = 1
    try:
        proxied, _ = make_app()
    finally:
        config.TRUSTED_PROXIES = old
    r = proxied.test_client().get("/api/auth/me", base_url="http://judge.example.edu",
                                  headers={"X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.7"})
    check("the proxy's https is trusted: Secure cookie and HSTS",
          all("Secure" in c for c in cookies_of(r)) and "Strict-Transport-Security" in r.headers)
    direct, _ = make_app()
    r = direct.test_client().get("/api/auth/me", base_url="http://judge.example.edu",
                                 headers={"X-Forwarded-Proto": "https"})
    check("without JUDGE_TRUSTED_PROXIES a forged X-Forwarded-Proto is ignored",
          "Strict-Transport-Security" not in r.headers and all("Secure" not in c for c in cookies_of(r)))


def test_csrf(flask_app):
    print("[2] CSRF: a state-changing request must prove it comes from this site")
    body = {"username": "nobody_here", "password": "wrong-password-1"}

    def post(**headers):
        r = flask_app.test_client().post("/api/auth/login", json=body, base_url="http://judge.example.edu",
                                         headers=headers)
        return r.status_code, (r.get_json(silent=True) or {}).get("error", {}).get("code")

    site = "http://judge.example.edu"
    no_header = post()
    check("no Origin and no Referer -> 403 missing_origin", no_header == (403, "missing_origin"), str(no_header))
    check("Origin of this site -> let through (401: just a wrong password)", post(Origin=site)[0] == 401)
    check("Origin of another site -> 403 bad_origin", post(Origin="https://evil.example") == (403, "bad_origin"))
    check('Origin "null" (sandboxed frame) -> 403', post(Origin="null") == (403, "bad_origin"))
    check("no Origin, Referer of this site -> let through", post(Referer=site + "/login")[0] == 401)
    check("no Origin, Referer of another site -> 403", post(Referer="https://evil.example/x") == (403, "bad_origin"))
    check("no Origin, Referer that only STARTS like this host -> 403",
          post(Referer="http://judge.example.edu.evil.example/") == (403, "bad_origin"))
    get = flask_app.test_client().get("/api/auth/me", base_url=site)
    check("GET needs no Origin (it changes nothing)", get.status_code == 200)


def test_login_hardening():
    print("[3] Login: per-account lock with growing delay, and a basic password rule")
    import time
    import config
    from judge import auth
    weak = {"short": "Ab1", "common": "Password123", "one kind only": "abcdefghij",
            "repeated": "aaaaaaaa", "contains the username": "xx-lockme-99"}
    problems = {k: auth.password_problem(v, "lockme") for k, v in weak.items()}
    check("weak passwords are refused (" + ", ".join(weak) + ")", all(problems.values()),
          "; ".join(f"{k}: {v}" for k, v in problems.items() if not v))
    check("a reasonable password is accepted", auth.password_problem("blue-River-42", "lockme") is None)
    check("generated class passwords always pass the rule",
          all(auth.password_problem(auth.readable_password()) is None for _ in range(300)))

    flask_app, _ = make_app()
    site = "http://judge.example.edu"
    c = flask_app.test_client()
    r = c.post("/api/auth/signup", json={"username": "weakling", "password": "Password123"},
               base_url=site, headers={"Origin": site})
    check("sign-up with a common password -> 400 with the reason",
          r.status_code == 400 and "common" in r.get_json()["error"]["message"], r.get_json()["error"]["message"])
    r = c.post("/api/auth/signup", json={"username": "lockme", "password": "blue-River-42"},
               base_url=site, headers={"Origin": site})
    check("sign-up with a good password -> 201", r.status_code == 201)

    old_base = config.LOGIN_LOCK_BASE_S
    config.LOGIN_LOCK_BASE_S = 1.0          # short lock, so the test can wait for it to end
    try:
        def login(name, password):
            r = flask_app.test_client().post("/api/auth/login", json={"username": name, "password": password},
                                             base_url=site, headers={"Origin": site})
            return r.status_code, (r.get_json() or {}).get("error", {}).get("code"), r.headers.get("Retry-After")
        tries = [login("lockme", f"wrong-guess-{i}")[0] for i in range(config.LOGIN_FREE_FAILURES)]
        check(f"{config.LOGIN_FREE_FAILURES} wrong passwords -> 401 each", tries == [401] * config.LOGIN_FREE_FAILURES,
              str(tries))
        locked = login("lockme", "blue-River-42")
        check("then even the RIGHT password -> 429 account_locked with Retry-After",
              locked[0] == 429 and locked[1] == "account_locked" and locked[2], str(locked))
        ghost = [login("no_such_user_x", f"guess-{i}")[0] for i in range(config.LOGIN_FREE_FAILURES)]
        ghost.append(login("no_such_user_x", "anything-1")[0])
        check("an unknown username is treated exactly the same (no enumeration)",
              ghost == [401] * config.LOGIN_FREE_FAILURES + [429], str(ghost))
        time.sleep(1.2)
        again = login("lockme", "wrong-again-1")
        check("after the lock, one more wrong password -> locked again, for twice as long",
              again[0] == 401 and _locked_seconds(flask_app, "lockme") > 1.5,
              f"{again[0]}, lock {_locked_seconds(flask_app, 'lockme'):.1f} s")
        time.sleep(_locked_seconds(flask_app, "lockme") + 0.2)
        ok = login("LockMe", "blue-River-42")
        check("when the lock ends the right password works (any letter case), and the count resets",
              ok[0] == 200 and _locked_seconds(flask_app, "lockme") == 0)
    finally:
        config.LOGIN_LOCK_BASE_S = old_base


def _locked_seconds(flask_app, name):
    return flask_app.extensions["judge"].login_guard.locked_for(name)


def test_last_limits_interleaved():
    print("[4] Inspector: the last limits of a run are complete even when runs interleave")
    _app, service = make_app()
    ev = lambda pid, step, **d: ({"pid": pid, "step": step, "ts": 0, "details": {"label": "test 1", **d}}, 7)
    # Two workers: A's two events are split by B's first one (what a busy judge does).
    service.observe_judge_event(*ev(101, "limits_applied", RLIMIT_CPU_s=3, RLIMIT_NPROC=32))
    service.observe_judge_event(*ev(202, "limits_applied", RLIMIT_CPU_s=1, RLIMIT_NPROC=32))
    service.observe_judge_event(*ev(101, "address_space_limit_applied", RLIMIT_AS_mb=512))
    last = service.inspector_state()["last_limits"]
    check("pid 101 keeps CPU and NPROC from its first event, plus AS",
          last["pid"] == 101 and last["values"] == {"RLIMIT_CPU_s": 3, "RLIMIT_NPROC": 32, "RLIMIT_AS_mb": 512},
          str(last["values"]))


def test_every_verdict_has_a_sticker():
    print("[5] Every verdict has a built-in reaction sticker (the reactions page draws one per verdict)")
    import re
    from judge import reactions
    with open(os.path.join(ROOT, "static", "js", "stickers.js"), encoding="utf-8") as f:
        stickers = set(re.findall(r"^  ([a-z_]+): \{", f.read(), re.M))
    missing = sorted(set(reactions.VERDICT_KEYS.values()) - stickers)
    check("stickers.js has a sticker for every key in judge/reactions.py", not missing,
          "missing: " + ", ".join(missing) if missing else f"{len(stickers)} stickers")


def main():
    flask_app, _service = make_app()
    test_cookies_and_hsts(flask_app)
    test_behind_proxy()
    test_csrf(flask_app)
    test_login_hardening()
    test_last_limits_interleaved()
    test_every_verdict_has_a_sticker()
    passed = sum(results)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
