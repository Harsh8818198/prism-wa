"""E-mail sent from the server for Email Outreach (28/29-Nov-2026, the owner: "the email outreach needs to be working even when the prism
app is not turned on.. host it on render with prism wa so that we could send the mails and burst even when prism is off").

Email Outreach on the desktop sends one message to a list from the customer's own account, at a pace, with attachments. Here the same send
is handed to Render and keeps going with the desktop closed:

    connect_mailbox   the customer's OWN mailbox: SMTP to send, IMAP for the Sent-folder copy and to read bounces. The login is tried
                      before anything is kept, and the password is stored encrypted (vault.py), bound to the mailbox's id
    create_blast      one message to a list: subject and text ({name} filled for each person here), attachments, when it starts, the pace
                      (a gap plus a random extra, a daily cap) and whether a copy goes into Sent. An address that bounced or said stop
                      before is left out, and said so
    run_due           the worker's step: at most ONE mail per mailbox per pass, never before the gap (and its random extra) since the last,
                      never more than the daily cap, only in the mailbox's hours (all day, every day, unless set). A list longer than a
                      day's cap carries on the next day by itself
    pause / resume / stop   take effect before the next mail
    follow-ups        up to MAX_FOLLOWUPS more mails in the same thread, each N days after the one before, only to people who have
                      not replied; a reply (or an out-of-office, when asked) stops them for that person
    schedule          each send has its own days, hours and time zone; the account has the daily cap and the gap (a minimum plus a
                      random extra), shared by every send from it
    safety            a send pauses itself when more than its bounce limit bounce; every mail carries a one-click unsubscribe link
                      (RFC 8058) to email_pages.py when this server knows its public address
    send_test         one mail, now, to the owner, exactly as the first person will get it; nothing is counted or logged
    email_in.py       reads the inbox: a bounce marks that person and suppresses the address; a reply is noted and stops follow-ups
    email_pay.py      payment reminders (kind = 'payment', one ladder per unpaid invoice) and deadline reminders (kind = 'reminder',
                      one mail per person after their date): rungs on fixed dates, kept in step with the desktop; they use this
                      engine's sending, pace and crash safety, and are transactional (SCHEDULED)

Every mail is written as "sending" BEFORE the SMTP call and committed, so a crash between the two never sends it twice: a "sending" row that
outlives REAP_AFTER becomes "unknown" and the list moves on.
"""
from __future__ import annotations

import base64
import binascii
import imaplib
import json
import logging
import os
import random
import re
import secrets
import smtplib
import socket
import ssl
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from typing import Callable, Optional
from zoneinfo import ZoneInfo

log = logging.getLogger("prism_wa.email_out")

MAX_RECIPIENTS = 10_000
MAX_BODY = 50_000
MAX_FILES_BYTES = 10 * 1024 * 1024             # attachments of one blast, together
MAX_ATTEMPTS = 3
MAX_FOLLOWUPS = 3
MAX_VERSIONS = 8                               # wordings of one send; each person gets one (10-Dec-2026)
BOUNCE_MIN_SAMPLE = 10                         # the bounce limit is only judged once this many have been tried
ALL_DAYS = (0, 1, 2, 3, 4, 5, 6)               # Monday = 0
REAP_AFTER = timedelta(minutes=15)
SCHEDULED = ("payment", "reminder")          # transactional kinds on fixed dates (email_pay.py); "outreach" is a send to a list
MAILBOX_PAUSE = timedelta(minutes=30)          # the server refused the login, or could not be reached
SLOW_DOWN_PAUSE = timedelta(minutes=15)        # the server said 421 / 451: too many for now
TIMEOUT = 20

_EMAIL = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24}$")

# The usual settings by the address's domain (or its mail host): (smtp host, port, security, imap host). Anything else is typed in.
PRESETS = {
    "gmail.com": ("smtp.gmail.com", 465, "ssl", "imap.gmail.com"),
    "googlemail.com": ("smtp.gmail.com", 465, "ssl", "imap.gmail.com"),
    "outlook.com": ("smtp-mail.outlook.com", 587, "starttls", "outlook.office365.com"),
    "hotmail.com": ("smtp-mail.outlook.com", 587, "starttls", "outlook.office365.com"),
    "office365": ("smtp.office365.com", 587, "starttls", "outlook.office365.com"),
    "zoho.in": ("smtp.zoho.in", 465, "ssl", "imap.zoho.in"),
    "zoho.com": ("smtp.zoho.com", 465, "ssl", "imap.zoho.com"),
    "secureserver.net": ("smtpout.secureserver.net", 465, "ssl", "imap.secureserver.net"),      # GoDaddy Workspace e-mail
    "hostinger": ("smtp.hostinger.com", 465, "ssl", "imap.hostinger.com"),
    "yahoo.com": ("smtp.mail.yahoo.com", 465, "ssl", "imap.mail.yahoo.com"),
}
_IMAP_FOR_SMTP = {"smtpout.secureserver.net": "imap.secureserver.net", "smtp.gmail.com": "imap.gmail.com",
                  "smtp.office365.com": "outlook.office365.com", "smtp-mail.outlook.com": "outlook.office365.com",
                  "smtp.zoho.in": "imap.zoho.in", "smtp.zoho.com": "imap.zoho.com", "smtp.hostinger.com": "imap.hostinger.com"}
# Providers whose SMTP already files what it sends into Sent: a second copy would be a duplicate.
_SMTP_FILES_SENT = ("smtp.gmail.com",)
_SENT_NAMES = ("Sent", "Sent Items", "Sent Mail", "INBOX.Sent", "[Gmail]/Sent Mail")


class EmailError(Exception):
    """A refusal in words for the owner. `reason` is for the screen to act on."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def clean_email(value) -> str:
    text = str(value or "").strip().strip("<>").strip().lower()
    return text if _EMAIL.match(text) else ""


def preset_for(address: str, hint: str = "") -> dict:
    """The usual SMTP/IMAP settings for an address ({} when not known). `hint` may name the provider ("secureserver.net", "office365")."""
    domain = (clean_email(address).partition("@")[2] or "").lower()
    for key in (hint.strip().lower(), domain):
        if key and key in PRESETS:
            smtp_host, port, security, imap_host = PRESETS[key]
            return {"smtp_host": smtp_host, "smtp_port": port, "smtp_security": security, "imap_host": imap_host, "imap_port": 993}
    return {}


def imap_for(smtp_host: str) -> str:
    """The inbox server that goes with an outgoing one: the known pairs, else smtp.x -> imap.x."""
    host = (smtp_host or "").strip().lower()
    if host in _IMAP_FOR_SMTP:
        return _IMAP_FOR_SMTP[host]
    for prefix in ("smtpout.", "smtp.", "mail."):
        if host.startswith(prefix):
            return "imap." + host[len(prefix):]
    return ""


# ── talking to a mail server (seams: tests pass their own) ───────────────────

def open_smtp(host: str, port: int, security: str):
    """A connected SMTP session, TLS already on, not logged in."""
    context = ssl.create_default_context()
    if security == "ssl":
        return smtplib.SMTP_SSL(host, port, timeout=TIMEOUT, context=context)
    s = smtplib.SMTP(host, port, timeout=TIMEOUT)
    s.ehlo()
    s.starttls(context=context)
    s.ehlo()
    return s


def open_imap(host: str, port: int):
    return imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=TIMEOUT)


def check_login(settings: dict, password: str, *, smtp_factory: Callable = open_smtp, imap_factory: Callable = open_imap) -> None:
    """Log in to the outgoing server and out again, or raise EmailError saying why. The inbox is tried too; one that refuses is not
    fatal (sending works without it) and is kept as `inbox_error` by the caller."""
    try:
        s = smtp_factory(settings["smtp_host"], settings["smtp_port"], settings["smtp_security"])
    except (OSError, smtplib.SMTPException) as exc:
        raise EmailError("cannot_reach", "Couldn't reach %s on port %s (%s)." % (settings["smtp_host"], settings["smtp_port"], _short(exc))) from None
    try:
        s.login(settings["username"], password)
    except smtplib.SMTPAuthenticationError:
        raise EmailError("login_refused", "%s refused the address and password. For Gmail, Outlook and Zoho use an app password, not the "
                         "account password." % settings["smtp_host"]) from None
    except (OSError, smtplib.SMTPException) as exc:
        raise EmailError("cannot_reach", "%s did not accept the login (%s)." % (settings["smtp_host"], _short(exc))) from None
    finally:
        _quietly(s.quit)


def inbox_problem(settings: dict, password: str, imap_factory: Callable = open_imap) -> str:
    """"" when the inbox takes the login, else why not (the Sent copy and bounce reading need it; sending does not)."""
    if not settings.get("imap_host"):
        return "no inbox server set"
    try:
        m = imap_factory(settings["imap_host"], settings.get("imap_port") or 993)
    except OSError as exc:
        return "couldn't reach %s (%s)" % (settings["imap_host"], _short(exc))
    try:
        m.login(settings["username"], password)
        return ""
    except Exception as exc:                                    # noqa: BLE001 — imaplib raises its own error class for a refusal
        return "%s refused the login (%s)" % (settings["imap_host"], _short(exc))
    finally:
        _quietly(m.logout)


def _short(exc) -> str:
    return (str(exc) or exc.__class__.__name__)[:160]


def _quietly(fn) -> None:
    try:
        fn()
    except Exception:                                           # noqa: BLE001
        pass


def _context(mailbox_id) -> str:
    return "email-mailbox:%s" % mailbox_id


def public_url() -> str:
    """This server's own https address, for the unsubscribe link: PUBLIC_URL, or the one Render sets. "" when neither is known."""
    url = (os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    return url if url.startswith("https://") else ""


def unsubscribe_url(token: str) -> str:
    base = public_url()
    return "%s/u/%s" % (base, token) if base and token else ""


# ── mailboxes ────────────────────────────────────────────────────────────────

_MAILBOX_COLS = ("id", "address", "from_name", "smtp_host", "smtp_port", "smtp_security", "imap_host", "imap_port", "username", "daily_cap",
                 "gap_seconds", "jitter_seconds", "start_hour", "end_hour", "skip_sundays", "timezone", "footer", "enabled", "last_sent_at",
                 "next_allowed_at", "paused_until", "last_error", "inbox_checked_at", "inbox_error", "created_at")
_LIMITS = {"daily_cap": (0, 100000), "gap_seconds": (1, 3600), "jitter_seconds": (0, 3600), "start_hour": (0, 23), "end_hour": (1, 24)}
_DEFAULTS = {"daily_cap": 50, "gap_seconds": 10, "jitter_seconds": 0, "start_hour": 0, "end_hour": 24}


def _int(d: dict, key: str, default: int) -> int:
    value = d.get(key, default)
    try:
        value = int(round(float(value)))
    except (TypeError, ValueError):
        raise EmailError("bad_setting", "%s must be a number." % key) from None
    low, high = _LIMITS.get(key, (value, value))
    if not low <= value <= high:
        raise EmailError("bad_setting", "%s must be between %s and %s." % (key, low, high))
    return value


def _zone(name: str) -> str:
    try:
        ZoneInfo(name)
    except Exception:                                           # noqa: BLE001
        raise EmailError("bad_setting", "Unknown time zone: %s." % name) from None
    return name


def _settings(d: dict, current: Optional[dict] = None) -> dict:
    """The mailbox's sending settings from a request, checked, over what it has now."""
    cur = dict(current or {})
    out = {}
    for key, default in _DEFAULTS.items():
        if key in d or key not in cur:
            out[key] = _int(d, key, cur.get(key, default))
    start, end = out.get("start_hour", cur.get("start_hour")), out.get("end_hour", cur.get("end_hour"))
    if start is not None and end is not None and start >= end:
        raise EmailError("bad_setting", "The sending hours must start before they end.")
    for key, default in (("skip_sundays", False), ("enabled", True)):
        if key in d or key not in cur:
            out[key] = bool(d.get(key, cur.get(key, default)))
    if "timezone" in d or "timezone" not in cur:
        out["timezone"] = _zone(str(d.get("timezone") or cur.get("timezone") or "Asia/Kolkata"))
    if "from_name" in d or "from_name" not in cur:
        out["from_name"] = str(d.get("from_name") or "").strip()[:120]
    if "footer" in d or "footer" not in cur:
        out["footer"] = str(d.get("footer") or "").strip()[:500]
    return out


def connect_mailbox(cur, tenant_id, vault, d: dict, *, test: Optional[Callable] = None, inbox: Optional[Callable] = None) -> dict:
    """Add a mailbox (or change the login of one with the same address): the outgoing login is tried first, nothing is kept if it fails."""
    if vault is None:
        raise LookupError("sending e-mail is not set up on this server (no token key)")
    address = clean_email(d.get("address"))
    if not address:
        raise EmailError("bad_address", "That is not an e-mail address.")
    password = str(d.get("password") or "")
    if not password:
        raise EmailError("no_password", "The mailbox's password (or app password) is needed.")
    preset = preset_for(address, str(d.get("provider") or ""))
    smtp_host = str(d.get("smtp_host") or preset.get("smtp_host") or "").strip().lower()
    login = {
        "smtp_host": smtp_host,
        "smtp_port": int(d.get("smtp_port") or preset.get("smtp_port") or 465),
        "smtp_security": str(d.get("smtp_security") or preset.get("smtp_security") or "").strip().lower(),
        "imap_host": str(d.get("imap_host") if d.get("imap_host") is not None else preset.get("imap_host") or imap_for(smtp_host)).strip().lower(),
        "imap_port": int(d.get("imap_port") or preset.get("imap_port") or 993),
        "username": str(d.get("username") or address).strip(),
    }
    if not login["smtp_host"]:
        raise EmailError("need_server", "Say the mailbox's outgoing (SMTP) server: it is not one Prism knows by its address.")
    if login["smtp_port"] not in (465, 587):
        raise EmailError("bad_port", "Use port 465 (SSL) or 587 (STARTTLS). Port 25 is blocked on the server.")
    if not login["smtp_security"]:
        login["smtp_security"] = "ssl" if login["smtp_port"] == 465 else "starttls"
    if login["smtp_security"] not in ("ssl", "starttls"):
        raise EmailError("bad_setting", "Security must be ssl or starttls.")
    (test or check_login)(login, password)
    inbox_error = (inbox or inbox_problem)(login, password) or None
    cur.execute("select " + ", ".join(_MAILBOX_COLS) + " from email_mailboxes where tenant_id = %s and lower(address) = %s", (tenant_id, address))
    row = cur.fetchone()
    current = dict(zip(_MAILBOX_COLS, row)) if row else None
    mailbox_id = current["id"] if current else str(uuid.uuid4())      # text: psycopg2 can't adapt a UUID object
    blob, ver = vault.encrypt(password, context=_context(mailbox_id))
    fields = {**login, **_settings(d, current), "secret_enc": blob, "secret_ver": ver, "inbox_error": inbox_error}
    if current:
        sets = ", ".join("%s = %%s" % k for k in fields)
        cur.execute("update email_mailboxes set " + sets + ", paused_until = null, last_error = null, updated_at = now()"
                    " where id = %s and tenant_id = %s", (*fields.values(), mailbox_id, tenant_id))
    else:
        cols = ["id", "tenant_id", "address"] + list(fields)
        cur.execute("insert into email_mailboxes (" + ", ".join(cols) + ") values (" + ", ".join(["%s"] * len(cols)) + ")",
                    (mailbox_id, tenant_id, address, *fields.values()))
    return get_mailbox(cur, tenant_id, mailbox_id)


def _mailbox_row(cur, tenant_id, mailbox_id) -> dict:
    if not _is_uuid(mailbox_id):
        raise EmailError("unknown_mailbox", "There is no such mailbox.")
    cur.execute("select " + ", ".join(_MAILBOX_COLS) + " from email_mailboxes where tenant_id = %s and id = %s", (tenant_id, mailbox_id))
    row = cur.fetchone()
    if not row:
        raise EmailError("unknown_mailbox", "There is no such mailbox.")
    return dict(zip(_MAILBOX_COLS, row))


def _is_uuid(value) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except (TypeError, ValueError):
        return False


def _day_start(mb: dict, now: datetime) -> datetime:
    local = now.astimezone(ZoneInfo(mb["timezone"]))
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def in_hours(mb: dict, now: datetime) -> bool:
    local = now.astimezone(ZoneInfo(mb["timezone"]))
    if mb["skip_sundays"] and local.weekday() == 6:
        return False
    return mb["start_hour"] <= local.hour < mb["end_hour"]


def next_window(mb: dict, now: datetime) -> datetime:
    """The first moment at or after `now` inside the mailbox's sending hours."""
    zone = ZoneInfo(mb["timezone"])
    t = now.astimezone(zone)
    for _ in range(9):
        if mb["skip_sundays"] and t.weekday() == 6:
            t = (t + timedelta(days=1)).replace(hour=mb["start_hour"], minute=0, second=0, microsecond=0)
            continue
        if t.hour < mb["start_hour"]:
            return t.replace(hour=mb["start_hour"], minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        if t.hour >= mb["end_hour"]:
            t = (t + timedelta(days=1)).replace(hour=mb["start_hour"], minute=0, second=0, microsecond=0)
            continue
        return t.astimezone(timezone.utc)
    return now


def sent_today(cur, mb: dict, now: datetime) -> int:
    cur.execute("select count(*) from email_sends where mailbox_id = %s and state in ('sending', 'sent', 'unknown') and at >= %s",
                (mb["id"], _day_start(mb, now)))
    return cur.fetchone()[0]


def _capped(mb: dict, today: int) -> bool:
    return bool(mb["daily_cap"]) and today >= mb["daily_cap"]


def get_mailbox(cur, tenant_id, mailbox_id, now: Optional[datetime] = None) -> dict:
    """A mailbox as the screen shows it: its settings (never the password), today's count, how many wait, and when the next goes."""
    now = now or utcnow()
    mb = _mailbox_row(cur, tenant_id, mailbox_id)
    cur.execute("select count(*) filter (where e.next_due_at <= %s), count(*) from email_enrolments e"
                " left join email_blasts b on b.id = e.blast_id"
                " where e.mailbox_id = %s and e.state = 'active' and (b.id is null or b.state = 'sending')", (now, mb["id"]))
    due, waiting = cur.fetchone()
    mb["sent_today"] = sent_today(cur, mb, now)
    mb["due_now"], mb["waiting"] = due, waiting
    mb["next_send_at"] = _next_send(mb, now) if due else None
    return mb


def _next_send(mb: dict, now: datetime) -> datetime:
    at = now
    for stamp in (mb["paused_until"], mb["next_allowed_at"]):
        if stamp and stamp > at:
            at = stamp
    if _capped(mb, mb["sent_today"]):
        at = max(at, _day_start(mb, now) + timedelta(days=1))
    return next_window(mb, at)


def list_mailboxes(cur, tenant_id, now: Optional[datetime] = None) -> list:
    cur.execute("select id from email_mailboxes where tenant_id = %s order by created_at", (tenant_id,))
    return [get_mailbox(cur, tenant_id, r[0], now) for r in cur.fetchall()]


def update_mailbox(cur, tenant_id, d: dict) -> dict:
    mb = _mailbox_row(cur, tenant_id, d.get("mailbox_id"))
    fields = _settings(d, mb)
    if fields:
        sets = ", ".join("%s = %%s" % k for k in fields)
        cur.execute("update email_mailboxes set " + sets + ", updated_at = now() where id = %s and tenant_id = %s",
                    (*fields.values(), mb["id"], tenant_id))
    if d.get("enabled") is True:                                  # switching it back on also lifts a pause
        cur.execute("update email_mailboxes set paused_until = null where id = %s", (mb["id"],))
    return get_mailbox(cur, tenant_id, mb["id"])


def delete_mailbox(cur, tenant_id, mailbox_id) -> int:
    """Remove a mailbox and its password; its blasts go with it. Returns how many people were still waiting."""
    mb = _mailbox_row(cur, tenant_id, mailbox_id)
    cur.execute("select count(*) from email_enrolments where mailbox_id = %s and state = 'active'", (mb["id"],))
    waiting = cur.fetchone()[0]
    cur.execute("delete from email_mailboxes where id = %s and tenant_id = %s", (mb["id"], tenant_id))
    return waiting


# ── blasts: one message to a list ────────────────────────────────────────────

def _parse_time(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise EmailError("bad_time", "start_at is not a date and time.") from None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def suppressed(cur, tenant_id, emails) -> dict:
    emails = [e for e in emails if e]
    if not emails:
        return {}
    cur.execute("select email, reason from email_suppressions where tenant_id = %s and email = any(%s)", (tenant_id, list(emails)))
    return dict(cur.fetchall())


def fill(text: str, name: str) -> str:
    """{name} as Email Outreach fills it: the person's name, or "there"."""
    return text.replace("{name}", (name or "").strip() or "there")


def _files(raw) -> list:
    out, total = [], 0
    for f in raw or ():
        f = f if isinstance(f, dict) else {}
        name = " ".join(str(f.get("name") or "").split())[:200]
        try:
            data = base64.b64decode(str(f.get("data") or ""), validate=True)
        except (binascii.Error, ValueError):
            raise EmailError("bad_file", "%s could not be read." % (name or "A file")) from None
        if not name or not data:
            raise EmailError("bad_file", "A file has no name or is empty.")
        total += len(data)
        if total > MAX_FILES_BYTES:
            raise EmailError("files_too_big", "Attachments over 10 MB together cannot be sent from the server; send a link instead.")
        mime = str(f.get("mime") or "application/octet-stream")
        out.append((name, mime if "/" in mime else "application/octet-stream", data))
    return out


def _schedule(d: dict) -> dict:
    """A send's days, hours and time zone, checked. Missing = any day, any time, India time."""
    raw = d.get("days")
    days = ALL_DAYS if raw is None else tuple(sorted({int(x) for x in raw if str(x).lstrip("-").isdigit() and 0 <= int(x) <= 6}))
    if not days:
        raise EmailError("bad_schedule", "Pick at least one day to send on.")
    start, end = _int(d, "start_hour", 0), _int(d, "end_hour", 24)
    if start >= end:
        raise EmailError("bad_schedule", "The sending hours must start before they end.")
    return {"days": list(days), "start_hour": start, "end_hour": end, "timezone": _zone(str(d.get("timezone") or "Asia/Kolkata"))}


def _followups(raw) -> list:
    """Up to MAX_FOLLOWUPS follow-ups: {after_days (1-60, days after the mail before), subject ("" = "Re: " + the first), body}."""
    out = []
    for i, f in enumerate(raw or ()):
        f = f if isinstance(f, dict) else {}
        try:
            after = int(f.get("after_days") or 0)
        except (TypeError, ValueError):
            after = 0
        if not 1 <= after <= 60:
            raise EmailError("bad_followup", "Follow-up %s: wait 1 to 60 days." % (i + 1))
        body = str(f.get("body") or "").strip()[:MAX_BODY]
        if not body:
            raise EmailError("bad_followup", "Follow-up %s has no text." % (i + 1))
        out.append({"after_days": after, "subject": " ".join(str(f.get("subject") or "").split())[:300], "body": body})
    if len(out) > MAX_FOLLOWUPS:
        raise EmailError("bad_followup", "At most %s follow-ups." % MAX_FOLLOWUPS)
    return out


def _versions(raw) -> list:
    """The wordings of one send (10-Dec-2026): [{"subject", "body"}], at most MAX_VERSIONS. None given = one, the send's own."""
    if raw in (None, []):
        return []
    if not isinstance(raw, list) or len(raw) > MAX_VERSIONS:
        raise EmailError("bad_versions", "At most %s versions of the message." % MAX_VERSIONS)
    out = []
    for v in raw:
        v = v if isinstance(v, dict) else {}
        subject = " ".join(str(v.get("subject") or "").split())[:300]
        body = str(v.get("body") or "").strip()[:MAX_BODY]
        if not subject or not body:
            raise EmailError("bad_versions", "Every version needs a subject and a message.")
        out.append({"subject": subject, "body": body})
    return out


def _steps_for(subject: str, body: str, followups: list, name: str, version: Optional[int] = None) -> list:
    """Everything one person gets: the first mail, then each follow-up on its day (days counted from the first mail). `version` is noted
    on the first mail when the send has several wordings."""
    first = {"after_days": 0, "subject": fill(subject, name), "body": fill(body, name)}
    if version is not None:
        first["version"] = version
    steps, day = [first], 0
    for f in followups:
        day += f["after_days"]
        steps.append({"after_days": day, "subject": fill(f["subject"], name), "body": fill(f["body"], name)})
    return steps


def _pace(d: dict) -> dict:
    """The account's pace from a request: `gap_min_seconds` and `gap_max_seconds` (or the older `gap_seconds` + `jitter_seconds`)."""
    out = {}
    if "gap_min_seconds" in d:
        low = max(1, int(round(float(d.get("gap_min_seconds") or 1))))
        high = max(low, int(round(float(d.get("gap_max_seconds") or low))))
        out.update(gap_seconds=low, jitter_seconds=high - low)
    else:
        out.update({k: d[k] for k in ("gap_seconds", "jitter_seconds") if k in d})
    if "daily_cap" in d:
        out["daily_cap"] = d["daily_cap"]
    return out


def _version_of(person: dict, versions: list) -> Optional[int]:
    """Which wording a person gets: the one the app chose (balanced over the list), else one at random."""
    if not versions:
        return None
    v = person.get("version")
    if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < len(versions):
        return v
    return random.randrange(len(versions))


def create_blast(cur, tenant_id, d: dict, now: Optional[datetime] = None) -> dict:
    """One message to a list on a mailbox, with up to MAX_FOLLOWUPS follow-ups, on its own schedule. Also sets the account's pace (daily
    cap, gap range) when given. Returns {"blast": {...}, "skipped": [{"email", "reason"}]}."""
    now = now or utcnow()
    mb = _mailbox_row(cur, tenant_id, d.get("mailbox_id"))
    subject = " ".join(str(d.get("subject") or "").split())[:300]
    body = str(d.get("body") or "").strip()[:MAX_BODY]
    if not subject or not body:
        raise EmailError("empty", "A subject and a message are needed.")
    people = d.get("recipients")
    if not isinstance(people, list) or not people:
        raise EmailError("nobody", "Nobody to send to.")
    if len(people) > MAX_RECIPIENTS:
        raise EmailError("too_many", "At most %s people in one send." % MAX_RECIPIENTS)
    files = _files(d.get("files"))
    versions = _versions(d.get("versions"))
    schedule = _schedule(d)
    followups = _followups(d.get("followups"))
    try:
        bounce_limit = int(d.get("bounce_pause_percent", 5))
    except (TypeError, ValueError):
        bounce_limit = 5
    if not 0 <= bounce_limit <= 100:
        raise EmailError("bad_setting", "The bounce limit is a percentage, 0 to 100.")
    pace = _pace(d)
    if pace:
        fields = _settings(pace, mb)
        cur.execute("update email_mailboxes set " + ", ".join("%s = %%s" % k for k in fields) + ", updated_at = now() where id = %s",
                    (*fields.values(), mb["id"]))
    start = max(_parse_time(d.get("start_at")) or now, now)
    blocked = suppressed(cur, tenant_id, [clean_email((p or {}).get("email")) for p in people if isinstance(p, dict)])
    rows, skipped, seen = [], [], set()
    for p in people:
        p = p if isinstance(p, dict) else {}
        email = clean_email(p.get("email"))
        if not email:
            skipped.append({"email": str(p.get("email") or ""), "reason": "not an e-mail address"})
        elif email in seen:
            skipped.append({"email": email, "reason": "listed twice"})
        elif email in blocked:
            skipped.append({"email": email, "reason": "never mail again (%s)" % blocked[email]})
        else:
            seen.add(email)
            rows.append((email, " ".join(str(p.get("name") or "").split())[:120], _version_of(p, versions)))
    if not rows:
        raise EmailError("nobody", "Nobody left to send to: %s." % "; ".join("%s (%s)" % (s["email"], s["reason"]) for s in skipped[:3]))
    cur.execute("insert into email_blasts (tenant_id, mailbox_id, subject, body, list_name, copy_to_sent, start_at, total, days, start_hour,"
                " end_hour, timezone, bounce_pause_percent, one_click_unsubscribe, stop_on_auto_reply)"
                " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning id",
                (tenant_id, mb["id"], subject, body, str(d.get("list_name") or "")[:200], bool(d.get("copy_to_sent", True)), start, len(rows),
                 schedule["days"], schedule["start_hour"], schedule["end_hour"], schedule["timezone"], bounce_limit,
                 bool(d.get("one_click_unsubscribe", True)), bool(d.get("stop_on_auto_reply", True))))
    blast_id = cur.fetchone()[0]
    for name, mime, data in files:
        cur.execute("insert into email_blast_files (tenant_id, blast_id, name, mime, data) values (%s, %s, %s, %s, %s)",
                    (tenant_id, blast_id, name, mime, data))
    for email, name, v in rows:
        steps = (_steps_for(versions[v]["subject"], versions[v]["body"], followups, name, v) if versions
                 else _steps_for(subject, body, followups, name))
        cur.execute("insert into email_enrolments (tenant_id, mailbox_id, blast_id, to_email, to_name, steps, next_due_at, started_at, unsub_token)"
                    " values (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (tenant_id, mb["id"], blast_id, email, name, json.dumps(steps), start, start, secrets.token_urlsafe(18)))
    return {"blast": get_blast(cur, tenant_id, blast_id), "skipped": skipped}


_BLAST_COLS = ("id", "mailbox_id", "subject", "body", "list_name", "copy_to_sent", "state", "start_at", "total", "created_at", "finished_at",
               "days", "start_hour", "end_hour", "timezone", "bounce_pause_percent", "one_click_unsubscribe", "stop_on_auto_reply",
               "paused_reason")


def _blast_view(cur, row: tuple) -> dict:
    b = dict(zip(_BLAST_COLS, row))
    b["days"] = list(b["days"] or ())
    cur.execute("select count(*) filter (where e.state = 'active' and e.next_step = 0),"
                " count(*) filter (where e.state = 'active' and e.next_step > 0),"
                " count(*) filter (where e.stop_reason = 'bounced'),"
                " count(*) filter (where e.stop_reason = 'failed'),"
                " count(*) filter (where e.stop_reason = 'stopped_by_you' and e.next_step = 0),"
                " count(*) filter (where e.reply_snippet is not null),"
                " count(*) filter (where e.stop_reason = 'said_stop'),"
                " count(*) filter (where e.stop_reason = 'auto_replied'),"
                " max(jsonb_array_length(e.steps)),"
                " count(distinct e.steps->0->>'version')"
                " from email_enrolments e where e.blast_id = %s", (b["id"],))
    (b["waiting"], b["in_followups"], b["bounced"], b["failed"], b["cancelled"], b["replied"], b["unsubscribed"], b["auto_replied"],
     steps, versions) = cur.fetchone()
    b["versions"] = max(1, versions or 0)
    b["followups"] = max(0, (steps or 1) - 1)
    cur.execute("select count(*) filter (where s.step = 0 and s.state in ('sent', 'unknown')),"
                " count(*) filter (where s.step > 0 and s.state in ('sent', 'unknown'))"
                " from email_sends s join email_enrolments e on e.id = s.enrolment_id where e.blast_id = %s", (b["id"],))
    b["sent"], b["followups_sent"] = cur.fetchone()
    cur.execute("select name from email_blast_files where blast_id = %s order by id", (b["id"],))
    b["files"] = [r[0] for r in cur.fetchall()]
    cur.execute("select address from email_mailboxes where id = %s", (b["mailbox_id"],))
    row = cur.fetchone()
    b["sender"] = row[0] if row else ""
    return b


def get_blast(cur, tenant_id, blast_id) -> dict:
    if not _is_uuid(blast_id):
        raise EmailError("unknown_blast", "There is no such send.")
    cur.execute("select " + ", ".join(_BLAST_COLS) + " from email_blasts where tenant_id = %s and id = %s", (tenant_id, blast_id))
    row = cur.fetchone()
    if not row:
        raise EmailError("unknown_blast", "There is no such send.")
    return _blast_view(cur, row)


def list_blasts(cur, tenant_id, d: dict) -> list:
    limit = min(max(int(d.get("limit") or 50), 1), 200)
    cur.execute("select " + ", ".join(_BLAST_COLS) + " from email_blasts where tenant_id = %s order by created_at desc limit %s",
                (tenant_id, limit))
    return [_blast_view(cur, r) for r in cur.fetchall()]


def blast_people(cur, tenant_id, d: dict) -> list:
    """Who is on a send and how it went for each: waiting, sent, bounced, failed, cancelled (and a reply, if any)."""
    blast = get_blast(cur, tenant_id, d.get("blast_id"))
    cur.execute("select e.to_email, e.to_name, e.state, e.stop_reason, e.reply_snippet, e.next_step, s.at, s.error, s.state from email_enrolments e"
                " left join email_sends s on s.enrolment_id = e.id and s.step = 0 where e.blast_id = %s order by e.n", (blast["id"],))
    out = []
    for email, name, state, reason, reply, step, at, error, first in cur.fetchall():
        went = first in ("sent", "unknown")
        if reason == "bounced":
            status = "bounced"
        elif reason == "failed" and not went:
            status = "failed"
        elif reason == "stopped_by_you" and not went:
            status = "cancelled"
        elif reply:
            status = "replied"
        elif reason == "said_stop":
            status = "unsubscribed"
        elif state == "active":
            status = "following up" if step > 0 else "waiting"
        else:
            status = "sent"
        out.append({"email": email, "name": name, "status": status, "at": at, "error": error or "", "reply": reply or "",
                    "touches": step})
    return out


def set_blast_state(cur, tenant_id, d: dict, state: str, now: Optional[datetime] = None) -> dict:
    """Pause, resume or stop a send. Stopping cancels everyone still waiting; it cannot be resumed."""
    now = now or utcnow()
    blast = get_blast(cur, tenant_id, d.get("blast_id"))
    allowed = {"paused": ("sending",), "sending": ("paused",), "stopped": ("sending", "paused")}[state]
    if blast["state"] not in allowed:
        raise EmailError("wrong_state", "This send is %s." % blast["state"])
    if state == "stopped":
        cur.execute("update email_enrolments set state = 'stopped', stop_reason = 'stopped_by_you', finished_at = %s, next_due_at = null,"
                    " updated_at = %s where blast_id = %s and state = 'active'", (now, now, blast["id"]))
    cur.execute("update email_blasts set state = %s, updated_at = %s, finished_at = case when %s = 'stopped' then %s else finished_at end,"
                " paused_reason = case when %s = 'sending' then null else paused_reason end where id = %s",
                (state, now, state, now, state, blast["id"]))
    return get_blast(cur, tenant_id, blast["id"])


def blast_open(b: dict, now: datetime) -> bool:
    """Whether a send's own days and hours allow a mail now."""
    local = now.astimezone(ZoneInfo(b["timezone"]))
    return local.weekday() in (b["days"] or ALL_DAYS) and b["start_hour"] <= local.hour < b["end_hour"]


def check_bounces(cur, enrolment_id, now: datetime) -> bool:
    """Pause a send whose bounces passed its limit (once BOUNCE_MIN_SAMPLE have been tried). True when it paused it."""
    cur.execute("select b.id, b.bounce_pause_percent, b.state from email_blasts b join email_enrolments e on e.blast_id = b.id where e.id = %s",
                (enrolment_id,))
    row = cur.fetchone()
    if not row or not row[1] or row[2] != "sending":
        return False
    blast_id, limit, _state = row
    cur.execute("select count(*) filter (where s.state in ('sent', 'unknown') or e.stop_reason = 'bounced'),"
                " count(*) filter (where e.stop_reason = 'bounced')"
                " from email_enrolments e left join email_sends s on s.enrolment_id = e.id and s.step = 0 where e.blast_id = %s", (blast_id,))
    tried, bounced = cur.fetchone()
    if tried < BOUNCE_MIN_SAMPLE or bounced * 100 <= limit * tried:
        return False
    cur.execute("update email_blasts set state = 'paused', paused_reason = %s, updated_at = %s where id = %s",
                ("%s of %s bounced (over %s%%): check the list before resuming" % (bounced, tried, limit), now, blast_id))
    return True


def _close_blast(cur, enrolment_id, now: datetime) -> None:
    """A send whose last person has been dealt with is done."""
    cur.execute("update email_blasts b set state = 'done', finished_at = %s, updated_at = %s"
                " where b.id = (select blast_id from email_enrolments where id = %s) and b.state in ('sending', 'paused')"
                " and not exists (select 1 from email_enrolments e where e.blast_id = b.id and e.state = 'active')",
                (now, now, enrolment_id))


def _event(cur, tenant_id, enrolment_id, kind: str, to_email: str, *, step=None, subject: str = "", detail: str = "") -> None:
    cur.execute("insert into email_events (tenant_id, enrolment_id, kind, to_email, step, subject, detail) values (%s, %s, %s, %s, %s, %s, %s)",
                (tenant_id, enrolment_id, kind, to_email, step, subject[:300], detail[:500]))


def _finish(cur, tenant_id, enrolment_id, state: str, reason: Optional[str], now: datetime) -> None:
    cur.execute("update email_enrolments set state = %s, stop_reason = %s, finished_at = %s, next_due_at = null, updated_at = %s"
                " where id = %s and tenant_id = %s", (state, reason, now, now, enrolment_id, tenant_id))
    _close_blast(cur, enrolment_id, now)


def suppress(cur, tenant_id, email: str, reason: str) -> None:
    cur.execute("insert into email_suppressions (tenant_id, email, reason) values (%s, %s, %s) on conflict do nothing",
                (tenant_id, clean_email(email) or email.lower(), reason))


# ── sending ──────────────────────────────────────────────────────────────────

@dataclass
class Job:
    tenant_id: object
    mailbox: dict
    password: str
    enrolment_id: object
    to_email: str
    to_name: str
    step: int
    steps: list
    thread_id: Optional[str]
    message: EmailMessage
    subject: str
    copy_to_sent: bool = False
    files: list = field(default_factory=list)


def compose(mb: dict, to_email: str, to_name: str, step: int, steps: list, thread_id: Optional[str], message_id: str,
            files: list = (), unsubscribe: str = "", transactional: bool = False) -> EmailMessage:
    """One mail as plain text, with its attachments. A later touch of a sequence answers touch 1.

    `transactional` (a payment reminder): no unsubscribe header -- a customer cannot opt out of being told an invoice is due -- and the
    attachments go with whichever mail they are given to, not only the first."""
    s = steps[step]
    subject = s["subject"] or ("Re: " + steps[0]["subject"] if step else "")
    body = s["body"].rstrip()
    if mb.get("footer"):
        body += "\n\n" + mb["footer"]
    msg = EmailMessage()
    msg["From"] = formataddr((mb.get("from_name") or "", mb["address"]))
    msg["To"] = formataddr((to_name or "", to_email))
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = message_id
    if transactional:
        pass
    elif unsubscribe:                                     # RFC 8058 one-click: Gmail and Outlook show an Unsubscribe button
        msg["List-Unsubscribe"] = "<%s>, <mailto:%s?subject=STOP>" % (unsubscribe, mb["address"])
        msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    else:
        msg["List-Unsubscribe"] = "<mailto:%s?subject=STOP>" % mb["address"]
    if step and thread_id:
        msg["In-Reply-To"] = thread_id
        msg["References"] = thread_id
    msg.set_content(body + "\n")
    for name, mime, data in (files if (transactional or not step) else ()):   # a send's attachments go with the first mail only
        maintype, _, subtype = mime.partition("/")
        msg.add_attachment(bytes(data), maintype=maintype, subtype=subtype or "octet-stream", filename=name)
    return msg


def reap(cur, now: datetime) -> int:
    """A mail left "sending" by a crash may have gone: it becomes "unknown" and the list moves on — never sent twice."""
    cur.execute("update email_sends set state = 'unknown' where state = 'sending' and at < %s"
                " returning tenant_id, enrolment_id, step, subject, message_id", (now - REAP_AFTER,))
    rows = cur.fetchall()
    for tenant_id, enrolment_id, step, subject, message_id in rows:
        cur.execute("select to_email, next_step, steps, started_at, thread_id from email_enrolments where id = %s and state = 'active' for update",
                    (enrolment_id,))
        e = cur.fetchone()
        if e and e[1] == step:
            _advance(cur, tenant_id, enrolment_id, e[0], step, e[2], e[3] if step else now, e[4] or message_id, now)
        _event(cur, tenant_id, enrolment_id, "sent", e[0] if e else "", step=step, subject=subject, detail="unconfirmed: the server stopped mid-send")
    return len(rows)


def step_time(s: dict) -> Optional[datetime]:
    """A rung's fixed time (payment ladders), or None for an outreach step counted in days."""
    raw = s.get("at")
    if not raw:
        return None
    t = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def on_channel(s: dict, channel: str = "email") -> bool:
    """Whether a rung goes out on this channel. A rung goes by e-mail unless it says "email": false, and on WhatsApp only when it says
    "wa": true (payment ladders, phase 3). "skip" stops it on both."""
    if s.get("skip"):
        return False
    return bool(s.get("wa")) if channel == "wa" else s.get("email", True) is not False


def ladder_next(steps: list, after: int, now: datetime, channel: str = "email") -> tuple:
    """(index, due) of the next rung of a fixed-date ladder after `after`, or (None, None) when none is left. Rungs marked "skip" never go.
    When several are already past (the invoice was handed over late, or a promise to pay held them back), only the LATEST of them goes,
    now -- never a string of overdue reminders one after another. `channel` = "wa" walks the WhatsApp rungs instead of the e-mail ones."""
    left = [i for i in range(after + 1, len(steps)) if on_channel(steps[i], channel)]
    passed = [i for i in left if step_time(steps[i]) <= now]
    if passed:
        return passed[-1], now
    if left:
        return left[0], step_time(steps[left[0]])
    return None, None


def _advance(cur, tenant_id, enrolment_id, to_email: str, step: int, steps: list, started_at: datetime, thread_id: str, now: datetime) -> None:
    nxt = step + 1
    if nxt < len(steps) and step_time(steps[nxt]) is not None:          # a payment ladder: rungs on their own dates
        found, due = ladder_next(steps, step, now)
        if found is not None:
            cur.execute("update email_enrolments set next_step = %s, thread_id = %s, attempts = 0, next_due_at = %s, updated_at = %s"
                        " where id = %s", (found, thread_id, max(due, now + timedelta(minutes=1)), now, enrolment_id))
            return
        nxt = len(steps)
    if nxt >= len(steps):
        cur.execute("update email_enrolments set next_step = %s, thread_id = %s, started_at = %s, attempts = 0, state = 'done',"
                    " finished_at = %s, next_due_at = null, updated_at = %s where id = %s",
                    (nxt, thread_id, started_at, now, now, enrolment_id))
        _close_blast(cur, enrolment_id, now)
        return
    due = max(started_at + timedelta(days=steps[nxt]["after_days"]), now + timedelta(minutes=1))
    cur.execute("update email_enrolments set next_step = %s, thread_id = %s, started_at = %s, attempts = 0, next_due_at = %s, updated_at = %s"
                " where id = %s", (nxt, thread_id, started_at, due, now, enrolment_id))


_DUE = ("select e.id, e.to_email, e.to_name, e.next_step, e.steps, e.thread_id, e.started_at, e.blast_id, b.copy_to_sent, e.unsub_token,"
        " b.one_click_unsubscribe, b.days, b.start_hour, b.end_hour, b.timezone, e.kind"
        " from email_enrolments e left join email_blasts b on b.id = e.blast_id"
        " where e.mailbox_id = %s and e.state = 'active' and e.next_due_at <= %s and (b.id is null or b.state = 'sending')"
        " order by e.next_due_at, e.n limit 25 for update of e skip locked")


def claim(conn, vault, mailbox_id, now: datetime) -> Optional[Job]:
    """Take the next mail due on one mailbox, if its hours, gap and cap allow, and write it down as "sending". Commits. None = nothing now."""
    with conn.cursor() as cur:
        cur.execute("select " + ", ".join(_MAILBOX_COLS) + ", tenant_id, secret_enc from email_mailboxes where id = %s and enabled"
                    " and (paused_until is null or paused_until <= %s) for update skip locked", (mailbox_id, now))
        row = cur.fetchone()
        if not row:
            conn.rollback()
            return None
        mb = dict(zip(_MAILBOX_COLS + ("tenant_id", "secret_enc"), row))
        if not in_hours(mb, now) or (mb["next_allowed_at"] and mb["next_allowed_at"] > now) or _capped(mb, sent_today(cur, mb, now)):
            conn.rollback()
            return None
        while True:
            cur.execute(_DUE, (mailbox_id, now))
            e = next((r for r in cur.fetchall() if r[7] is None or blast_open(
                {"days": r[11], "start_hour": r[12], "end_hour": r[13], "timezone": r[14]}, now)), None)
            if not e:
                conn.commit()                                     # a stopped-for-suppression person may have been written
                return None
            enrolment_id, to_email, to_name, step, steps, thread_id, started_at, blast_id, copy_to_sent, token, one_click = e[:11]
            payment = e[15] in SCHEDULED
            if payment:                     # the mailbox may have waited (hours, a pause): if later rungs fell due meanwhile, the latest goes
                latest, _due = ladder_next(steps, step - 1, now)
                if latest is not None and latest > step:
                    step = latest
                    cur.execute("update email_enrolments set next_step = %s where id = %s", (step, enrolment_id))
            blocked = suppressed(cur, mb["tenant_id"], [to_email.lower()])
            if payment and blocked.get(to_email.lower()) != "bounced":
                blocked = {}                                       # "stop" to a mailing never stops being told an invoice is due
            if blocked:
                reason = "bounced" if blocked[to_email.lower()] == "bounced" else "said_stop"
                _finish(cur, mb["tenant_id"], enrolment_id, "stopped", reason, now)
                _event(cur, mb["tenant_id"], enrolment_id, "stopped", to_email, detail="never mail again (%s)" % blocked[to_email.lower()])
                continue
            files = []
            if blast_id:
                cur.execute("select name, mime, data from email_blast_files where blast_id = %s order by id", (blast_id,))
                files = [(n, m, bytes(d)) for n, m, d in cur.fetchall()]
            elif payment and steps[step].get("attach"):
                cur.execute("select name, mime, data from email_enrolment_files where enrolment_id = %s order by id", (enrolment_id,))
                files = [(n, m, bytes(d)) for n, m, d in cur.fetchall()]
            if payment:
                copy_to_sent = True                                # the owner sees each reminder in Outlook, as if sent by hand
            message_id = make_msgid(domain=mb["address"].partition("@")[2] or None)
            msg = compose(mb, to_email, to_name, step, steps, thread_id, message_id, files,
                          "" if payment or not one_click else unsubscribe_url(token), transactional=payment)
            cur.execute("insert into email_sends (tenant_id, enrolment_id, mailbox_id, step, message_id, subject, state, at)"
                        " values (%s, %s, %s, %s, %s, %s, 'sending', %s)"
                        " on conflict (enrolment_id, step) do update set state = 'sending', message_id = excluded.message_id, error = null, at = excluded.at"
                        " where email_sends.state = 'failed' returning id",
                        (mb["tenant_id"], enrolment_id, mailbox_id, step, message_id, msg["Subject"], now))
            if cur.fetchone() is None:                            # this mail already went (or is going): move on, never send twice
                _advance(cur, mb["tenant_id"], enrolment_id, to_email, step, steps, started_at if step else now, thread_id or message_id, now)
                continue
            gap = mb["gap_seconds"] + (random.uniform(0, mb["jitter_seconds"]) if mb["jitter_seconds"] else 0)
            cur.execute("update email_mailboxes set last_sent_at = %s, next_allowed_at = %s where id = %s",
                        (now, now + timedelta(seconds=gap), mailbox_id))
            conn.commit()
            break
    password = vault.decrypt(bytes(mb["secret_enc"]), context=_context(mailbox_id))
    return Job(mb["tenant_id"], mb, password, enrolment_id, to_email, to_name, step, steps, thread_id, msg, msg["Subject"],
               bool(copy_to_sent), files)


def classify(exc: Exception) -> str:
    """mailbox (the login or the server: pause the mailbox), slow (it said too many for now), bounce (the address does not exist),
    rejected (this mail was refused for good), or temporary (try this mail again later)."""
    if isinstance(exc, (smtplib.SMTPAuthenticationError, smtplib.SMTPSenderRefused, smtplib.SMTPNotSupportedError)):
        return "mailbox"
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        codes = [v[0] for v in (exc.recipients or {}).values() if isinstance(v, tuple)]
        return "bounce" if any(500 <= c < 600 for c in codes) else "slow" if any(c in (421, 450, 451, 452) for c in codes) else "temporary"
    if isinstance(exc, smtplib.SMTPResponseException):
        if exc.smtp_code in (421, 451, 452):
            return "slow"
        return "rejected" if 500 <= exc.smtp_code < 600 else "temporary"
    if isinstance(exc, (smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected, socket.timeout, OSError)):
        return "mailbox"
    return "temporary"


def sent_folder(lines) -> str:
    """The Sent folder's name from an IMAP LIST answer: the one flagged \\Sent, else a usual name, else ""."""
    names = []
    for raw in lines or ():
        line = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
        m = re.match(r'^\((?P<flags>[^)]*)\)\s+(?:"[^"]*"|NIL|\S+)\s+(?P<name>"(?:[^"\\]|\\.)*"|\S+)\s*$', line)
        if not m:
            continue
        name = m.group("name").strip('"')
        if "\\sent" in m.group("flags").lower():
            return name
        names.append(name)
    return next((n for n in _SENT_NAMES if n in names), "")


def copy_to_sent(mb: dict, password: str, msg: EmailMessage, imap_factory: Callable = open_imap) -> str:
    """File the sent mail in the mailbox's Sent folder, so it shows in Outlook and webmail. Best effort: "" when filed (or not needed),
    else why not — never stops the send."""
    if mb["smtp_host"] in _SMTP_FILES_SENT:
        return ""
    if not mb.get("imap_host"):
        return "no inbox server"
    try:
        m = imap_factory(mb["imap_host"], mb.get("imap_port") or 993)
    except Exception as exc:                                    # noqa: BLE001
        return _short(exc)
    try:
        m.login(mb["username"], password)
        typ, data = m.list()
        folder = sent_folder(data) if typ == "OK" else ""
        if not folder:
            return "no Sent folder found"
        quoted = '"%s"' % folder if " " in folder else folder
        typ, _ = m.append(quoted, "(\\Seen)", imaplib.Time2Internaldate(datetime.now(timezone.utc)), msg.as_bytes())
        return "" if typ == "OK" else "the inbox refused the copy"
    except Exception as exc:                                    # noqa: BLE001
        return _short(exc)
    finally:
        _quietly(m.logout)


def deliver(job: Job, smtp_factory: Callable = open_smtp, imap_factory: Optional[Callable] = None) -> str:
    """Send one mail; then the Sent copy when asked. Returns why the copy was not filed ("" when it was or was not wanted)."""
    mb = job.mailbox
    s = smtp_factory(mb["smtp_host"], mb["smtp_port"], mb["smtp_security"])
    try:
        s.login(mb["username"], job.password)
        s.send_message(job.message, from_addr=mb["address"], to_addrs=[job.to_email])
    finally:
        _quietly(s.quit)
    return copy_to_sent(mb, job.password, job.message, imap_factory or open_imap) if job.copy_to_sent else ""


def record(conn, job: Job, error: Optional[Exception], now: datetime, copy_problem: str = "") -> str:
    """Write what happened to one mail. Returns the outcome: sent, or the kind of failure."""
    t, eid = job.tenant_id, job.enrolment_id
    with conn.cursor() as cur:
        if error is None:
            cur.execute("update email_sends set state = 'sent', error = %s where enrolment_id = %s and step = %s",
                        (("sent; no copy in Sent: " + copy_problem)[:300] if copy_problem else None, eid, job.step))
            cur.execute("select started_at from email_enrolments where id = %s for update", (eid,))
            started = cur.fetchone()[0]
            _event(cur, t, eid, "sent", job.to_email, step=job.step, subject=job.subject)
            cur.execute("update email_mailboxes set last_error = null where id = %s", (job.mailbox["id"],))
            _advance(cur, t, eid, job.to_email, job.step, job.steps, now if job.step == 0 else started,
                     job.thread_id or job.message["Message-ID"], now)
            check_bounces(cur, eid, now)                        # the limit is judged on every tenth-and-later try, sent or not
            conn.commit()
            return "sent"
        kind = classify(error)
        why = _short(error)
        cur.execute("update email_sends set state = 'failed', error = %s where enrolment_id = %s and step = %s", (why, eid, job.step))
        if kind in ("mailbox", "slow"):                          # not this person's fault: the mailbox waits, the mail stays due
            pause = MAILBOX_PAUSE if kind == "mailbox" else SLOW_DOWN_PAUSE
            cur.execute("update email_mailboxes set paused_until = %s, last_error = %s where id = %s", (now + pause, why, job.mailbox["id"]))
        elif kind == "bounce":
            _finish(cur, t, eid, "stopped", "bounced", now)
            suppress(cur, t, job.to_email, "bounced")
            _event(cur, t, eid, "bounced", job.to_email, step=job.step, subject=job.subject, detail=why)
            check_bounces(cur, eid, now)
        elif kind == "rejected":
            _finish(cur, t, eid, "stopped", "failed", now)
            _event(cur, t, eid, "failed", job.to_email, step=job.step, subject=job.subject, detail=why)
        else:
            cur.execute("update email_enrolments set attempts = attempts + 1, next_due_at = %s, updated_at = %s where id = %s returning attempts",
                        (now + timedelta(minutes=15), now, eid))
            if cur.fetchone()[0] >= MAX_ATTEMPTS:
                _finish(cur, t, eid, "stopped", "failed", now)
                _event(cur, t, eid, "failed", job.to_email, step=job.step, subject=job.subject, detail=why)
        conn.commit()
        return kind


def run_due(connect: Callable, vault, *, now: Optional[datetime] = None, smtp_factory: Optional[Callable] = None,
            imap_factory: Optional[Callable] = None) -> int:
    """The worker's step: reap crashed sends, then at most one mail per mailbox that has one due. Returns how many were tried."""
    if vault is None:
        return 0
    now = now or utcnow()
    conn = connect()
    try:
        with conn.cursor() as cur:
            reap(cur, now)
            cur.execute("select distinct m.id from email_mailboxes m join email_enrolments e on e.mailbox_id = m.id"
                        " left join email_blasts b on b.id = e.blast_id"
                        " where m.enabled and (m.paused_until is null or m.paused_until <= %s) and (m.next_allowed_at is null or m.next_allowed_at <= %s)"
                        " and e.state = 'active' and e.next_due_at <= %s and (b.id is null or b.state = 'sending')", (now, now, now))
            mailboxes = [r[0] for r in cur.fetchall()]
        conn.commit()
        tried = 0
        for mailbox_id in mailboxes:
            try:
                job = claim(conn, vault, mailbox_id, now)
            except Exception:                                    # noqa: BLE001 — one broken mailbox never stops the others
                conn.rollback()
                log.exception("could not take the next e-mail of mailbox %s", mailbox_id)
                continue
            if job is None:
                continue
            tried += 1
            error, problem = None, ""
            try:
                problem = deliver(job, smtp_factory or open_smtp, imap_factory)
            except Exception as exc:                             # noqa: BLE001
                error = exc
            try:
                record(conn, job, error, now, problem)
            except Exception:                                    # noqa: BLE001 — the row stays "sending" and reap() closes it: never resent
                conn.rollback()
                log.exception("could not record an e-mail of mailbox %s", mailbox_id)
        return tried
    finally:
        conn.close()


# ── a test mail, and the unsubscribe link ────────────────────────────────────

def send_test(cur, tenant_id, vault, d: dict, *, smtp_factory: Optional[Callable] = None) -> dict:
    """One mail, now, to `to` (the owner), exactly as `as_name` will get the first mail: subject and text with {name} filled, the
    attachments. Not counted against the daily cap, not logged, no Sent copy."""
    mb = _mailbox_row(cur, tenant_id, d.get("mailbox_id"))
    to = clean_email(d.get("to"))
    if not to:
        raise EmailError("bad_address", "Say which address the test goes to.")
    subject = " ".join(str(d.get("subject") or "").split())[:300]
    body = str(d.get("body") or "").strip()[:MAX_BODY]
    if not subject or not body:
        raise EmailError("empty", "A subject and a message are needed.")
    files = _files(d.get("files"))
    name = " ".join(str(d.get("as_name") or "").split())[:120]
    cur.execute("select secret_enc from email_mailboxes where id = %s", (mb["id"],))
    password = vault.decrypt(bytes(cur.fetchone()[0]), context=_context(mb["id"]))
    steps = [{"after_days": 0, "subject": "[Test] " + fill(subject, name), "body": fill(body, name)}]
    msg = compose(mb, to, "", 0, steps, None, make_msgid(domain=mb["address"].partition("@")[2] or None), files)
    job = Job(tenant_id, mb, password, None, to, "", 0, steps, None, msg, msg["Subject"])
    try:
        deliver(job, smtp_factory or open_smtp)
    except Exception as exc:                                    # noqa: BLE001
        raise EmailError("test_failed", "The test did not go: %s" % _short(exc)) from None
    return {"sent_to": to}


def unsubscribe(cur, token: str, now: Optional[datetime] = None) -> Optional[dict]:
    """The one-click link: that person is never mailed again by this workspace and gets no more follow-ups. Returns who and from whom,
    or None for a token nobody has. Saying it twice is harmless."""
    now = now or utcnow()
    if not token or len(token) > 64:
        return None
    cur.execute("select e.id, e.tenant_id, e.to_email, e.state, e.stop_reason, m.address from email_enrolments e"
                " join email_mailboxes m on m.id = e.mailbox_id where e.unsub_token = %s", (token,))
    row = cur.fetchone()
    if not row:
        return None
    enrolment_id, tenant_id, email, state, reason, sender = row
    suppress(cur, tenant_id, email, "unsubscribed")
    if reason != "said_stop":
        if state == "active":
            _finish(cur, tenant_id, enrolment_id, "stopped", "said_stop", now)
        else:
            cur.execute("update email_enrolments set stop_reason = 'said_stop', updated_at = %s where id = %s", (now, enrolment_id))
        _event(cur, tenant_id, enrolment_id, "said_stop", email, detail="unsubscribe link")
    return {"email": email, "sender": sender}
