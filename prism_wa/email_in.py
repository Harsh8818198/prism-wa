"""Reading a mailbox's inbox after a send from the server (28/29-Nov-2026): bounces, STOP and replies.

Every CHECK_EVERY, for each mailbox that sent something in the last WATCH_DAYS, the new mail in its INBOX is read (read-only: nothing is
marked read, moved or deleted) and each message is sorted:

    a bounce        from the mailer daemon / a delivery report naming an address we wrote to -> that sequence stops, the address is
                    never mailed again ("bounced")
    an auto-reply   out of office, "Automatic reply", Auto-Submitted                           -> stops that person's follow-ups when the
                                                                                                send asks for it (stop_on_auto_reply)
    a reply         answers one of our touches (In-Reply-To / References), or comes from a person we wrote to from this mailbox
                    -> the sequence stops ("replied"); when it opens with STOP / unsubscribe / remove me, the address is never mailed again
                    ("said_stop")
    anything else   left alone

Where it got to is kept per mailbox (the IMAP UIDVALIDITY and the last UID read), so each message is looked at once. The IMAP session is
a seam (`imap_factory`), so tests never touch the network.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from email import message_from_bytes, policy
from email.utils import getaddresses, parseaddr
from typing import Callable, Optional

from prism_wa import email_out as EO

log = logging.getLogger("prism_wa.email_in")

CHECK_EVERY = timedelta(minutes=5)
WATCH_DAYS = 45
MAX_PER_CHECK = 300
PEEK_BYTES = 30_000
_STOP = re.compile(r"^\s*(stop|unsubscribe|remove me|please remove|take me off|do not (contact|email)|don'?t (contact|email))\b", re.I)
_AUTO_SUBJECT = re.compile(r"^\s*(automatic reply|auto(matic)?[- ]?reply|out of (the )?office|ooo\b|away from|on leave|auto:)", re.I)
_DAEMON = ("mailer-daemon", "postmaster", "mail-daemon")
_MSGID = re.compile(r"<[^<>\s]+>")


def _text_of(msg) -> str:
    """The first plain-text part, as far as it was read."""
    part = msg.get_body(preferencelist=("plain", "html")) if hasattr(msg, "get_body") else None
    try:
        text = (part or msg).get_content() if (part or msg).get_content_maintype() == "text" else ""
    except Exception:                                           # noqa: BLE001 — a cut-off or odd part reads as no text
        payload = (part or msg).get_payload(decode=True) or b""
        text = payload.decode("utf-8", "replace") if isinstance(payload, bytes) else str(payload)
    if part is not None and part.get_content_subtype() == "html":
        text = re.sub(r"<[^>]+>", " ", text)
    return text


def _fresh_lines(text: str) -> str:
    """What the person wrote, without the quoted mail under it."""
    out = []
    for line in text.splitlines():
        if line.startswith(">") or re.match(r"^\s*On .{5,200} wrote:\s*$", line) or re.match(r"^-{2,}\s*Original Message", line, re.I) \
                or re.match(r"^\s*From:\s", line):
            break
        out.append(line)
    return "\n".join(out).strip()


def _all_text(msg) -> str:
    chunks = []
    for part in msg.walk():
        if part.get_content_maintype() in ("text", "message") or part.get_content_type() == "message/delivery-status":
            try:
                payload = part.get_payload(decode=True)
            except Exception:                                   # noqa: BLE001
                payload = None
            if isinstance(payload, bytes):
                chunks.append(payload.decode("utf-8", "replace"))
            elif isinstance(part.get_payload(), str):
                chunks.append(part.get_payload())
    return "\n".join(chunks)


def classify(raw: bytes, *, our_ids: dict, by_email: dict) -> Optional[tuple]:
    """(kind, enrolment_id, email, snippet) for one message, or None when it is not about any of our sequences.

    `our_ids`: {Message-ID: enrolment_id} of the touches this mailbox sent; `by_email`: {address: enrolment_id} of the people it wrote to."""
    msg = message_from_bytes(raw, policy=policy.default)
    sender = (parseaddr(str(msg.get("From") or ""))[1] or "").lower()
    subject = str(msg.get("Subject") or "")
    is_report = msg.get_content_type() == "multipart/report" or (msg.get_content_maintype() == "multipart" and "report" in str(msg.get("Content-Type", "")))
    if sender.split("@")[0] in _DAEMON or is_report:
        failed = [a.lower() for _, a in getaddresses([str(msg.get("X-Failed-Recipients") or "")]) if a]
        text = _all_text(msg).lower()
        for email in failed + [e for e in by_email if e in text]:
            if email in by_email:
                return ("bounced", by_email[email], email, subject[:200])
        for mid in _MSGID.findall(text):                         # the report quotes our Message-ID
            if mid in our_ids:
                return ("bounced", our_ids[mid], "", subject[:200])
        return None
    auto = str(msg.get("Auto-Submitted") or "no").strip().lower()
    automatic = auto != "no" or msg.get("X-Autoreply") or msg.get("X-Autorespond") or _AUTO_SUBJECT.match(subject) \
        or str(msg.get("Precedence") or "").lower() in ("auto_reply", "bulk", "junk", "list")
    refs = _MSGID.findall(str(msg.get("In-Reply-To") or "") + " " + str(msg.get("References") or ""))
    enrolment = next((our_ids[r] for r in refs if r in our_ids), None)
    if enrolment is None and sender in by_email:
        enrolment = by_email[sender]
    if enrolment is None:
        return None
    if automatic:                                         # not a reply; it stops follow-ups only when the send asks for that
        return ("auto_replied", enrolment, sender, subject[:200])
    fresh = _fresh_lines(_text_of(msg))
    snippet = " ".join(fresh.split())[:300]
    kind = "said_stop" if _STOP.search(fresh) or re.match(r"^\s*(stop|unsubscribe)\b", subject, re.I) else "replied"
    return (kind, enrolment, sender, snippet)


def _watched(cur, mailbox_id, now: datetime) -> tuple:
    """({message_id: enrolment_id}, {address: enrolment_id}) for the sequences this mailbox is in, active or ended without a reply lately."""
    since = now - timedelta(days=WATCH_DAYS)
    cur.execute("select id, lower(to_email) from email_enrolments where mailbox_id = %s and reply_snippet is null"
                " and (state = 'active' or finished_at > %s) order by started_at", (mailbox_id, since))
    by_email = {email: eid for eid, email in cur.fetchall()}
    cur.execute("select s.message_id, s.enrolment_id from email_sends s where s.mailbox_id = %s and s.at > %s and s.state <> 'failed'",
                (mailbox_id, since))
    return dict(cur.fetchall()), by_email


def apply(cur, tenant_id, found: tuple, now: datetime) -> bool:
    """Act on one sorted message. True when something changed."""
    kind, enrolment_id, email, snippet = found
    cur.execute("select to_email, state, reply_snippet, kind from email_enrolments where id = %s and tenant_id = %s for update",
                (enrolment_id, tenant_id))
    row = cur.fetchone()
    if not row:
        return False
    to_email, state, had_reply, what = row
    if what in EO.SCHEDULED and kind in ("replied", "said_stop"):
        return _payment_reply(cur, tenant_id, to_email, snippet, now, what)
    if kind == "bounced":
        if state == "stopped":
            return False
        EO.suppress(cur, tenant_id, to_email, "bounced")
        EO._finish(cur, tenant_id, enrolment_id, "stopped", "bounced", now)        # waiting or already sent: it did not arrive
        EO._event(cur, tenant_id, enrolment_id, "bounced", to_email, detail=snippet)
        EO.check_bounces(cur, enrolment_id, now)
        return True
    if kind == "auto_replied":
        cur.execute("select coalesce(b.stop_on_auto_reply, false) from email_enrolments e left join email_blasts b on b.id = e.blast_id"
                    " where e.id = %s", (enrolment_id,))
        if state != "active" or not cur.fetchone()[0]:
            return False
        EO._finish(cur, tenant_id, enrolment_id, "stopped", "auto_replied", now)
        EO._event(cur, tenant_id, enrolment_id, "stopped", to_email, detail="out-of-office: " + snippet)
        return True
    if had_reply is not None:
        return False
    cur.execute("update email_enrolments set reply_snippet = %s, updated_at = %s where id = %s", (snippet or "(no text)", now, enrolment_id))
    if state == "active":
        EO._finish(cur, tenant_id, enrolment_id, "stopped", kind, now)
    if kind == "said_stop":
        EO.suppress(cur, tenant_id, to_email, "said stop")
    EO._event(cur, tenant_id, enrolment_id, kind, to_email, detail=snippet)
    return True


def _uids(m, criteria: str) -> list:
    typ, data = m.uid("search", None, criteria)
    if typ != "OK" or not data:
        return []
    return sorted(int(x) for x in (data[0] or b"").split() if x.isdigit())


def _fetch(m, uid: int) -> bytes:
    typ, data = m.uid("fetch", str(uid), "(BODY.PEEK[]<0.%d>)" % PEEK_BYTES)
    if typ != "OK":
        return b""
    for item in data or ():
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return b""


def _uidvalidity(m) -> Optional[int]:
    typ, data = m.response("UIDVALIDITY")
    try:
        return int((data or [b""])[0])
    except (TypeError, ValueError):
        return None


def check_mailbox(conn, vault, mailbox_id, now: datetime, imap_factory: Optional[Callable] = None) -> int:
    """Read one mailbox's new mail and act on it. Returns how many sequences changed. Commits."""
    with conn.cursor() as cur:
        cur.execute("select tenant_id, imap_host, imap_port, username, secret_enc, inbox_uidvalidity, inbox_last_uid from email_mailboxes"
                    " where id = %s for update skip locked", (mailbox_id,))
        row = cur.fetchone()
        if not row:
            conn.rollback()
            return 0
        tenant_id, host, port, username, blob, validity, last_uid = row
        cur.execute("update email_mailboxes set inbox_checked_at = %s where id = %s", (now, mailbox_id))
        conn.commit()
    password = vault.decrypt(bytes(blob), context=EO._context(mailbox_id))
    changed = 0
    try:
        m = (imap_factory or EO.open_imap)(host, port)
    except Exception as exc:                                    # noqa: BLE001
        _inbox_error(conn, mailbox_id, exc)
        return 0
    try:
        m.login(username, password)
        m.select("INBOX", readonly=True)
        current = _uidvalidity(m)
        if current is None or current != validity or last_uid is None:
            since = (now - timedelta(days=2)).strftime("%d-%b-%Y")
            uids = _uids(m, "SINCE %s" % since)
            last_uid = 0
        else:
            uids = [u for u in _uids(m, "UID %d:*" % (last_uid + 1)) if u > last_uid]
        uids = uids[:MAX_PER_CHECK]
        with conn.cursor() as cur:
            our_ids, by_email = _watched(cur, mailbox_id, now)
            for uid in uids:
                raw = _fetch(m, uid)
                found = classify(raw, our_ids=our_ids, by_email=by_email) if raw else None
                if found and apply(cur, tenant_id, found, now):
                    changed += 1
                last_uid = max(last_uid, uid)
            cur.execute("update email_mailboxes set inbox_uidvalidity = %s, inbox_last_uid = %s, inbox_error = null where id = %s",
                        (current, last_uid, mailbox_id))
        conn.commit()
    except Exception as exc:                                    # noqa: BLE001 — said on the mailbox; the next check tries again
        _inbox_error(conn, mailbox_id, exc)
    finally:
        EO._quietly(m.logout)
    return changed


def _inbox_error(conn, mailbox_id, exc) -> None:
    conn.rollback()
    with conn.cursor() as cur:
        cur.execute("update email_mailboxes set inbox_error = %s where id = %s", (EO._short(exc), mailbox_id))
    conn.commit()


def check_due(connect: Callable, vault, *, now: Optional[datetime] = None, imap_factory: Optional[Callable] = None) -> int:
    """The worker's step: every mailbox with an inbox to read, that sent in the last WATCH_DAYS and was not read in CHECK_EVERY."""
    if vault is None:
        return 0
    now = now or EO.utcnow()
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("select m.id from email_mailboxes m where m.enabled and m.imap_host <> ''"
                        " and (m.inbox_checked_at is null or m.inbox_checked_at <= %s)"
                        " and exists (select 1 from email_sends s where s.mailbox_id = m.id and s.at > %s)",
                        (now - CHECK_EVERY, now - timedelta(days=WATCH_DAYS)))
            ids = [r[0] for r in cur.fetchall()]
        conn.commit()
        changed = 0
        for mailbox_id in ids:
            try:
                changed += check_mailbox(conn, vault, mailbox_id, now, imap_factory)
            except Exception:                                    # noqa: BLE001
                conn.rollback()
                log.exception("could not read the inbox of mailbox %s", mailbox_id)
        return changed
    finally:
        conn.close()


def _payment_reply(cur, tenant_id, to_email: str, snippet: str, now: datetime, what: str = "payment") -> bool:
    """A customer answered a payment reminder ("paid yesterday", "next week", "stop"): every reminder ladder still running for that
    address stops, the reply is kept on each for the owner's Call today list, and the address is NOT suppressed -- "stop" to a reminder
    is a conversation about money, not an unsubscribe. The desktop resumes a ladder only when the owner says so. The same for a
    deadline reminder (`what` = 'reminder'): only that kind's ladders of that address are touched."""
    cur.execute("select id, state from email_enrolments where tenant_id = %s and kind = %s and lower(to_email) = lower(%s)"
                " and (state = 'active' or (reply_snippet is null and finished_at > %s)) for update",
                (tenant_id, what, to_email, now - timedelta(days=WATCH_DAYS)))
    rows = cur.fetchall()
    for eid, state in rows:
        cur.execute("update email_enrolments set reply_snippet = %s, updated_at = %s where id = %s", (snippet or "(no text)", now, eid))
        if state == "active":
            EO._finish(cur, tenant_id, eid, "stopped", "replied", now)
        EO._event(cur, tenant_id, eid, "replied", to_email, detail=snippet)
    return bool(rows)
