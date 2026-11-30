"""Payment reminders sent from the server (Email inquiry automation, 30-Nov-2026).

The desktop keeps the invoices (its Payments view: Tally's outstanding plus invoices added by hand) and decides what is owed. This file
keeps one reminder LADDER per unpaid invoice and sends it from the customer's own mailbox with Prism closed, on the Email Outreach engine
(email_out.py: same mailbox, pace, daily cap, Sent-folder copy, crash safety; email_in.py: replies).

    sync      the desktop sends every invoice that changed: its key, the customer's address, and the whole ladder -- each rung's fixed
              time, subject, text, whether the statement goes with it, and "skip" for a rung that must not go (switched off, or already
              sent by hand). An invoice that is paid, paused or removed comes as active = false and its ladder stops. Keyed by invoice, so
              a sync replaces a ladder, never doubles it
    list      every ladder's state for the desktop: sent rungs, what is next and when, and a reply

The same keyed schedules carry Email Outreach's deadline reminders (kind = 'reminder', 30-Nov-2026): one reminder per person
the day after their deadline, from a list the owner keeps in Email Outreach. Only the key prefix, the kind and the door differ
(/v1/outreach for the Email Outreach licence, /v1/payments for the Inquiry licence); sending, replies and "never twice" are shared.

The server never decides an invoice is paid. A reply from the customer stops all of their ladders (email_in._payment_reply) and the
desktop puts them on "Call today"; only the owner resumes one (resume = true). A rung already sent is never sent again: the ladder only
moves forward past the last rung that went, and the latest of several overdue rungs goes alone (email_out.ladder_next).
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Optional

from prism_wa import email_out as EO

MAX_INVOICES = 500                  # one sync
MAX_RUNGS = 8
MAX_FILE_BYTES = 2 * 1024 * 1024    # the statement of one invoice
CUSTOMER_STOPS = ("replied", "said_stop", "bounced")    # the customer's doing: a sync alone never undoes these
_KEY_MAX = 200
KINDS = {"payment": ("pay:", "payment reminders"), "reminder": ("rem:", "deadline reminders")}


def _rungs(raw) -> list:
    if not isinstance(raw, list) or not raw:
        raise EO.EmailError("bad_ladder", "A reminder ladder needs at least one rung.")
    if len(raw) > MAX_RUNGS:
        raise EO.EmailError("bad_ladder", "At most %s reminders per invoice." % MAX_RUNGS)
    out, last = [], None
    for i, r in enumerate(raw):
        r = r if isinstance(r, dict) else {}
        try:
            at = EO._parse_time(r.get("at"))
        except EO.EmailError:
            at = None
        if at is None:
            raise EO.EmailError("bad_ladder", "Reminder %s has no date and time." % (i + 1))
        if last is not None and at < last:
            raise EO.EmailError("bad_ladder", "The reminders must be in date order.")
        last = at
        subject = " ".join(str(r.get("subject") or "").split())[:300]
        body = str(r.get("body") or "").strip()[:EO.MAX_BODY]
        if not subject or not body:
            raise EO.EmailError("bad_ladder", "Reminder %s needs a subject and a text." % (i + 1))
        out.append({"at": at.isoformat(), "subject": subject, "body": body, "attach": bool(r.get("attach")),
                    "skip": bool(r.get("skip")), "key": str(r.get("key") or i)[:40]})
    return out


def _view(cur, tenant_id, row: tuple) -> dict:
    eid, key, to_email, state, reason, reply, step, due, steps, updated = row
    cur.execute("select step, subject, state, at from email_sends where enrolment_id = %s order by step", (eid,))
    sent = [{"step": s, "subject": subj, "state": st, "at": at, "key": (steps[s].get("key") if s < len(steps) else "")}
            for s, subj, st, at in cur.fetchall()]
    nxt = None
    if state == "active" and step < len(steps):
        nxt = {"step": step, "key": steps[step].get("key"), "at": due, "subject": steps[step].get("subject")}
    return {"key": _bare(key), "to_email": to_email, "state": state, "stop_reason": reason, "reply": reply or "", "sent": sent, "next": nxt,
            "updated_at": updated}


_COLS = "id, ext_key, to_email, state, stop_reason, reply_snippet, next_step, next_due_at, steps, updated_at"


def _bare(key: str) -> str:
    for prefix, _name in KINDS.values():
        if key.startswith(prefix):
            return key[len(prefix):]
    return key


def _row(cur, tenant_id, key: str):
    cur.execute("select " + _COLS + " from email_enrolments where tenant_id = %s and ext_key = %s for update", (tenant_id, key))
    return cur.fetchone()


def _key(raw, kind: str = "payment") -> str:
    key = " ".join(str(raw or "").split())[:_KEY_MAX]
    if not key:
        raise EO.EmailError("bad_invoice", "An item has no key.")
    return KINDS[kind][0] + key


def _sent_upto(cur, enrolment_id) -> int:
    """The last rung that went (or may have: 'sending' / 'unknown'), -1 when none."""
    cur.execute("select coalesce(max(step), -1) from email_sends where enrolment_id = %s and state <> 'failed'", (enrolment_id,))
    return cur.fetchone()[0]


def _files(cur, tenant_id, enrolment_id, raw) -> None:
    if raw is None:
        return                                     # not sent this time: keep what is there
    files = EO._files(raw)
    if sum(len(d) for _n, _m, d in files) > MAX_FILE_BYTES:
        raise EO.EmailError("files_too_big", "The statement is over 2 MB.")
    cur.execute("delete from email_enrolment_files where enrolment_id = %s", (enrolment_id,))
    for name, mime, data in files:
        cur.execute("insert into email_enrolment_files (tenant_id, enrolment_id, name, mime, data) values (%s, %s, %s, %s, %s)",
                    (tenant_id, enrolment_id, name, mime, data))


def sync_one(cur, tenant_id, mb: dict, inv: dict, now: datetime, kind: str = "payment") -> dict:
    key = _key(inv.get("key"), kind)
    row = _row(cur, tenant_id, key)
    if not inv.get("active", True):
        if row and row[3] == "active":
            reason = " ".join(str(inv.get("reason") or "stopped_by_you").split())[:40]
            EO._finish(cur, tenant_id, row[0], "stopped", reason, now)
            EO._event(cur, tenant_id, row[0], "stopped", row[2], detail="payment reminders: %s" % reason)
        return _view(cur, tenant_id, _row(cur, tenant_id, key)) if row else {"key": _bare(key), "state": "none"}
    email = EO.clean_email(inv.get("to_email"))
    if not email:
        raise EO.EmailError("bad_address", "%s is not an e-mail address." % (inv.get("to_email") or "The customer's address"))
    steps = _rungs(inv.get("rungs"))
    name = " ".join(str(inv.get("to_name") or "").split())[:120]
    if row is None:
        cur.execute("insert into email_enrolments (tenant_id, mailbox_id, kind, ext_key, sequence_name, to_email, to_name, company, steps,"
                    " next_step, next_due_at, state, started_at) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, 0, null, 'active', %s) returning id",
                    (tenant_id, mb["id"], kind, key, KINDS[kind][1], email, name, str(inv.get("company") or "")[:200], json.dumps(steps),
                     now))
        eid, state, reason = cur.fetchone()[0], "active", None
    else:
        eid, state, reason = row[0], row[3], row[4]
        held = state == "stopped" and reason in CUSTOMER_STOPS and not inv.get("resume")
        cur.execute("update email_enrolments set mailbox_id = %s, to_email = %s, to_name = %s, steps = %s, updated_at = %s"
                    + ("" if held else ", state = 'active', stop_reason = null, finished_at = null, attempts = 0")
                    + (", reply_snippet = null" if inv.get("resume") else "") + " where id = %s",
                    (mb["id"], email, name, json.dumps(steps), now, eid))
        if held:
            _files(cur, tenant_id, eid, inv.get("files"))
            return _view(cur, tenant_id, _row(cur, tenant_id, key))
    _files(cur, tenant_id, eid, inv.get("files"))
    found, due = EO.ladder_next(steps, _sent_upto(cur, eid), now)
    if found is None:
        cur.execute("update email_enrolments set state = 'done', next_due_at = null, finished_at = %s, updated_at = %s where id = %s",
                    (now, now, eid))
    else:
        cur.execute("update email_enrolments set next_step = %s, next_due_at = %s, updated_at = %s where id = %s", (found, due, now, eid))
    return _view(cur, tenant_id, _row(cur, tenant_id, key))


def sync(cur, tenant_id, d: dict, now: Optional[datetime] = None, kind: str = "payment") -> dict:
    """{mailbox_id, invoices: [{key, to_email, to_name, company, rungs, active, reason, resume, files}]} -> {"ladders": [...], "refused":
    [{"key", "reason"}]}. One bad invoice is refused by itself; the rest still sync."""
    now = now or EO.utcnow()
    invoices = d.get("invoices")
    if not isinstance(invoices, list):
        raise EO.EmailError("bad_invoice", "No invoices given.")
    if len(invoices) > MAX_INVOICES:
        raise EO.EmailError("too_many", "At most %s invoices in one sync." % MAX_INVOICES)
    active = [i for i in invoices if isinstance(i, dict) and i.get("active", True)]
    mb = EO._mailbox_row(cur, tenant_id, d.get("mailbox_id")) if active else None
    out, refused = [], []
    for inv in invoices:
        inv = inv if isinstance(inv, dict) else {}
        cur.execute("savepoint pay_one")
        try:
            out.append(sync_one(cur, tenant_id, mb or {"id": None}, inv, now, kind))
            cur.execute("release savepoint pay_one")
        except EO.EmailError as exc:
            cur.execute("rollback to savepoint pay_one")
            refused.append({"key": str(inv.get("key") or ""), "reason": str(exc)})
    return {"ladders": out, "refused": refused}


def list_ladders(cur, tenant_id, d: dict, kind: str = "payment") -> list:
    """Every ladder of this kind in the workspace (or the given keys), newest change first."""
    keys = d.get("keys")
    if isinstance(keys, list) and keys:
        cur.execute("select " + _COLS + " from email_enrolments where tenant_id = %s and kind = %s and ext_key = any(%s)"
                    " order by updated_at desc", (tenant_id, kind, [_key(k, kind) for k in keys[:MAX_INVOICES]]))
    else:
        cur.execute("select " + _COLS + " from email_enrolments where tenant_id = %s and kind = %s order by updated_at desc limit %s",
                    (tenant_id, kind, MAX_INVOICES * 4))
    return [_view(cur, tenant_id, row) for row in cur.fetchall()]
