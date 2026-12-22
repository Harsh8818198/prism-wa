"""What every workspace has been doing, for the people who run Prism (the licence console's WhatsApp page).

It answers "is this customer using it, and is anything broken?" with counts, the audit lines, Meta's reason when a send failed, what
Meta last said about their number (quality, daily limit) and which of their templates Meta turned down or paused. It never returns the
words of a message, a contact's name or a contact's phone number. Read only, and only the licence server can ask (the internal token):
no customer route leads here. (Asking Meta about a number afresh is the existing /internal/numbers/refresh.)
`/internal/admin/email-counts` is the same for the e-mail this server sent for one workspace: how many, never to whom.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Callable, Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from prism_wa import campaign_book, number_info
from prism_wa.jobs import utcnow
from prism_wa.ops_common import refuse

MAX_DAYS = 90
MAX_LINES = 300
MAX_TEMPLATE_PROBLEMS = 20

# templates.status -> the group it is counted in. A DRAFT was never sent to Meta, so it is not counted.
_TEMPLATE_GROUPS = {"APPROVED": "approved", "PENDING": "pending", "IN_APPEAL": "pending", "REJECTED": "rejected", "PAUSED": "paused",
                    "DISABLED": "paused"}

# messages.status -> how a group of them reads. An old outbound row with no status was sent.
_SENT_WORDS = {"sent": "sent", "delivered": "delivered", "read": "read", "failed": "failed", "queued": "waiting to be sent",
               "unknown": "may or may not have been sent"}


def _epoch(value: Optional[datetime]) -> Optional[int]:
    return int(value.timestamp()) if value else None


def workspaces(cur, since: datetime) -> list:
    """One row per workspace: its numbers and their health, its templates, what moved since `since`, when it was last used, and why
    sends failed."""
    cur.execute("select id, name from tenants order by created_at")
    found = {str(tid): {"tenant_id": str(tid), "name": name, "numbers": [], "sent": 0, "delivered": 0,
                        "failed": 0, "waiting": 0, "received": 0, "last_sent_at": None, "last_received_at": None, "last_action_at": None,
                        "problems": [], "templates": {"approved": 0, "pending": 0, "rejected": 0, "paused": 0}, "template_problems": []}
             for tid, name in cur.fetchall()}

    cur.execute("select tenant_id, display, status, quality, messaging_tier, limits_checked_at from phone_numbers order by created_at")
    for tid, display, status, quality, tier, checked in cur.fetchall():
        if str(tid) in found:
            found[str(tid)]["numbers"].append({"display": display or "", "status": status or "", "quality": quality or "",
                                               "daily_limit": number_info.TIER_LIMITS.get(tier), "unlimited": tier == "TIER_UNLIMITED",
                                               "checked_at": _epoch(checked)})

    cur.execute("select tenant_id, status, count(*) from templates group by tenant_id, status")
    for tid, status, count in cur.fetchall():
        group = _TEMPLATE_GROUPS.get(status)
        if str(tid) in found and group:
            found[str(tid)]["templates"][group] += count

    cur.execute("select tenant_id, name, language, status, reject_reason from templates"
                " where status in ('REJECTED', 'PAUSED', 'DISABLED') order by updated_at desc, name")
    for tid, name, language, status, reason in cur.fetchall():
        if str(tid) in found and len(found[str(tid)]["template_problems"]) < MAX_TEMPLATE_PROBLEMS:
            found[str(tid)]["template_problems"].append({"name": name, "language": language, "status": status, "reason": reason or ""})

    cur.execute(
        "select tenant_id,"
        "  count(*) filter (where created_at >= %(since)s and direction = 'out' and coalesce(status, 'sent') in ('sent', 'delivered', 'read')),"
        "  count(*) filter (where created_at >= %(since)s and direction = 'out' and status in ('delivered', 'read')),"
        "  count(*) filter (where created_at >= %(since)s and direction = 'out' and status = 'failed'),"
        "  count(*) filter (where created_at >= %(since)s and direction = 'out' and status = 'queued'),"
        "  count(*) filter (where created_at >= %(since)s and direction = 'in'),"
        "  max(created_at) filter (where direction = 'out'),"
        "  max(created_at) filter (where direction = 'in')"
        " from messages where tenant_id is not null group by tenant_id", {"since": since})
    for tid, sent, delivered, failed, waiting, received, last_out, last_in in cur.fetchall():
        if str(tid) in found:
            found[str(tid)].update(sent=sent, delivered=delivered, failed=failed, waiting=waiting, received=received,
                                   last_sent_at=_epoch(last_out), last_received_at=_epoch(last_in))

    cur.execute("select tenant_id, max(at) from wa_audit_log group by tenant_id")
    for tid, at in cur.fetchall():
        if str(tid) in found:
            found[str(tid)]["last_action_at"] = _epoch(at)

    cur.execute(
        "select tenant_id, error->>'code', max(coalesce(error->>'message', error->>'title', '')), count(*), max(created_at)"
        " from messages where tenant_id is not null and direction = 'out' and status = 'failed' and created_at >= %s"
        " group by tenant_id, error->>'code' order by count(*) desc, max(created_at) desc", (since,))
    for tid, code, message, count, last in cur.fetchall():
        if str(tid) in found:
            why = campaign_book.explain(code, message)
            found[str(tid)]["problems"].append({**why, "count": count, "last_at": _epoch(last)})
    return list(found.values())


def timeline(cur, tenant_id: str, since: datetime) -> list:
    """Newest first: what people did, and the messages that moved, counted by the hour."""
    cur.execute("select at, actor_label, summary from wa_audit_log where tenant_id = %s and at >= %s order by at desc limit %s",
                (tenant_id, since, MAX_LINES))
    lines = [{"at": _epoch(at), "kind": "action", "text": summary or "", "who": who or ""} for at, who, summary in cur.fetchall()]

    cur.execute(
        "select max(created_at), direction, coalesce(status, 'sent') as state, error->>'code',"
        "       max(coalesce(error->>'message', error->>'title', '')), count(*)"
        " from messages where tenant_id = %s and created_at >= %s"
        " group by date_trunc('hour', created_at), direction, coalesce(status, 'sent'), error->>'code'"
        " order by 1 desc limit %s", (tenant_id, since, MAX_LINES))
    for at, direction, state, code, message, count in cur.fetchall():
        noun = "message" if count == 1 else "messages"
        if direction == "in":
            kind, text = "received", "%d %s received" % (count, noun)
        else:
            kind = "failed" if state == "failed" else "sent"
            text = "%d %s %s" % (count, noun, _SENT_WORDS.get(state, state))
            if state == "failed":
                text += ": " + campaign_book.explain(code, message)["reason"]
        lines.append({"at": _epoch(at), "kind": kind, "text": text, "who": ""})
    lines.sort(key=lambda line: line["at"] or 0, reverse=True)
    return lines[:MAX_LINES]


def email_counts(cur, tenant_id: str, since: datetime) -> dict:
    """What Prism's server sent for one workspace since `since`: outreach, payment and deadline reminders together. Counts only.
    Replies, bounces and stop requests are counted by person, so one chatty person is one reply."""
    cur.execute("select count(*) filter (where state in ('sent', 'unknown')), count(*) filter (where state = 'failed'),"
                " max(at) filter (where state in ('sent', 'unknown')) from email_sends where tenant_id = %s and at >= %s",
                (tenant_id, since))
    sent, failed, last = cur.fetchone()
    cur.execute("select kind, count(distinct lower(to_email)) from email_events"
                " where tenant_id = %s and at >= %s and kind in ('replied', 'bounced', 'said_stop') group by kind", (tenant_id, since))
    people = dict(cur.fetchall())
    return {"sent": sent, "failed": failed, "replied": people.get("replied", 0), "bounced": people.get("bounced", 0),
            "said_stop": people.get("said_stop", 0), "last_sent_at": _epoch(last)}


def report(cur, *, days: int, tenant_id: str = "", now: Optional[datetime] = None) -> dict:
    since = (now or utcnow()) - timedelta(days=days)
    out = {"days": days, "workspaces": workspaces(cur, since)}
    if tenant_id:
        out["timeline"] = timeline(cur, tenant_id, since)
    return out


def mount(app: FastAPI, *, authorised: Callable, connect: Callable) -> None:

    def read_only(ask: Callable) -> dict:
        conn = connect()
        try:
            with conn.cursor() as cur:
                cur.execute("set transaction read only")
                return ask(cur)
        finally:
            conn.rollback()
            conn.close()

    async def asked(request: Request) -> tuple:
        """(days, tenant_id, None), or (0, "", the answer to send back instead)."""
        if not authorised(request):
            return 0, "", await refuse(request)
        try:
            data = await request.json()
        except ValueError:
            data = None
        data = data if isinstance(data, dict) else {}
        try:
            days = max(1, min(int(data.get("days") or 7), MAX_DAYS))
            tenant_id = str(uuid.UUID(str(data["tenant_id"]))) if data.get("tenant_id") else ""
        except (TypeError, ValueError):
            return 0, "", JSONResponse({"ok": False, "error": "bad_request",
                                        "message": "days must be a number and tenant_id a workspace id"}, status_code=400)
        return days, tenant_id, None

    @app.post("/internal/admin/activity")
    async def admin_activity(request: Request):
        days, tenant_id, no = await asked(request)
        if no is not None:
            return no
        return {"ok": True, **await run_in_threadpool(read_only, lambda cur: report(cur, days=days, tenant_id=tenant_id))}

    @app.post("/internal/admin/email-counts")
    async def admin_email_counts(request: Request):
        days, tenant_id, no = await asked(request)
        if no is not None:
            return no
        if not tenant_id:
            return JSONResponse({"ok": False, "error": "bad_request", "message": "tenant_id is required"}, status_code=400)
        since = utcnow() - timedelta(days=days)
        return {"ok": True, "days": days, **await run_in_threadpool(read_only, lambda cur: email_counts(cur, tenant_id, since))}
