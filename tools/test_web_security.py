#!/usr/bin/env python3
"""
tools/test_web_security.py - the web layer's security rules, tested in-process.

It builds the Flask app around a throw-away database (no worker threads are
started, nothing is judged) and sends real HTTP and HTTPS requests with
Flask's test client:

  [1] cookies: Secure over HTTPS, not over plain HTTP; HSTS over HTTPS for a
      real host name, never for localhost or an IP address
  [2] CSRF: a POST without Origin is refused unless its Referer is this site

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


def main():
    flask_app, _service = make_app()
    test_cookies_and_hsts(flask_app)
    test_behind_proxy()
    test_csrf(flask_app)
    passed = sum(results)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
