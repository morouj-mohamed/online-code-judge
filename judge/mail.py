"""
judge/mail.py - send the "forgot password" email.

Only one kind of email exists, so this stays small. config.SMTP_HOST decides:
  ""        mail is off (the "Forgot password" link is not shown)
  "outbox"  nothing is sent: each message is written to config.MAIL_OUTBOX as
            a .eml file (try the whole flow locally, and the tests read it)
  a host    a real SMTP server (STARTTLS on 587, or SSL on 465)

Sending happens in a background thread: a slow mail server must not slow down
the web request, and the answer to "forgot password" must take the same time
whether or not the account exists.
"""

import os
import smtplib
import ssl
import threading
import time
from email.message import EmailMessage

import config


def _message(to, subject, text):
    msg = EmailMessage()
    msg["From"] = config.MAIL_FROM or f"no-reply@{config.SITE_NAME.replace(' ', '').lower()}.local"
    msg["To"] = to
    msg["Subject"] = subject
    # Plain 7-bit text: the link stays exactly as written (no "=3D" encoding,
    # no line breaks inside it), whatever the mail program does.
    msg.set_content(text, cte="7bit")
    return msg


def _deliver(msg):
    if config.SMTP_HOST == "outbox":
        os.makedirs(config.MAIL_OUTBOX, exist_ok=True)
        name = f"{time.time():.6f}-{msg['To'].replace('@', '_at_')}.eml"
        path = os.path.join(config.MAIL_OUTBOX, name)
        with open(path, "wb") as f:
            f.write(bytes(msg))
        print(f"[mail] written to {path} (JUDGE_SMTP_HOST=outbox, nothing was sent)", flush=True)
        return
    context = ssl.create_default_context()
    if config.SMTP_SECURITY == "ssl":
        server = smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORT, timeout=20, context=context)
    else:
        server = smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=20)
    with server:
        if config.SMTP_SECURITY == "starttls":
            server.starttls(context=context)
        if config.SMTP_USER:
            server.login(config.SMTP_USER, config.SMTP_PASSWORD)
        server.send_message(msg)


def send_in_background(to, subject, text):
    """Queue one email; failures are logged, never raised to the request."""
    msg = _message(to, subject, text)

    def run():
        try:
            _deliver(msg)
        except Exception as exc:   # noqa: BLE001 - a mail failure must not crash anything
            print(f"[mail] could not send to {to}: {type(exc).__name__}: {exc}", flush=True)

    threading.Thread(target=run, name="mail", daemon=True).start()
