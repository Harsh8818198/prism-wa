"""Payment reminders on WhatsApp, with a UPI QR (Email inquiry automation, phase 3, 1-Dec-2026).

A payment ladder (email_pay.py) is one schedule per unpaid invoice. A rung that says "wa": true also goes to the customer's WhatsApp, on the
same date as its e-mail, as ONE approved template from the workspace's own number:

    prism_payment_due   header: a picture of the UPI QR for this invoice (amount and note filled in)
                        body:   "Hello {{1}}, invoice {{2}} for Rs. {{3}} was due on {{4}} and is still open. ..."
                        buttons: Pay by UPI (this ladder's pay page), Already paid, Call me

The QR is plain UPI (upi://pay?pa=...&am=...): no gateway, no fee, and so no word from anybody when the money arrives. The server therefore
never decides an invoice is paid. "Already paid", "Call me" or any message from that number after a WhatsApp reminder stops the ladder (both
channels) and keeps what they said; the desktop puts it on "Call today" and only the owner marks it paid or resumes it -- the same rule as an
e-mail reply.

    run_due      the worker: every ladder whose WhatsApp rung is due gets it (only the latest of several overdue ones, never one twice)
    on_message   the ingest worker: a button or a message from a customer who was sent a reminder
    page / qr    the public pay page /pay/<token> and its QR picture (app.py mounts them; the token names one ladder and nothing else)
    status/setup whether WhatsApp reminders can go, and submitting the template to Meta for this workspace

Never twice: a rung is written down in email_wa_sends (unique per ladder and rung) in the same transaction that queues it, and the outbox
refuses a second message with the same key; the outbox's own at-most-once rule covers the send itself.
"""
from __future__ import annotations

import html
import io
import json
import logging
import re
import secrets
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import quote

from prism_wa import contacts, send, templates
from prism_wa import email_out as EO
from prism_wa.jobs import utcnow

log = logging.getLogger("prism_wa.ladder_wa")

TEMPLATE, LANGUAGE = "prism_payment_due", "en"
BODY = ("Hello {{1}}, invoice {{2}} for Rs. {{3}} was due on {{4}} and is still open. You can pay by UPI: scan the QR code above or tap "
        "Pay by UPI. If you have already paid, tap Already paid and we will check.")
SAMPLE = ["Rameshbhai", "INV-2026-114", "48,000", "12 Nov 2026"]
BUTTONS = ("Pay by UPI", "Already paid", "Call me")
RETRY_AFTER = timedelta(hours=1)        # no number connected yet, the template still in review: try again later, keep the note
MAX_PAISE = 10 ** 11                    # Rs. 100 crore: anything above is a typing mistake
_VPA = re.compile(r"^[A-Za-z0-9.\-_]{2,256}@[A-Za-z][A-Za-z0-9.\-]{1,63}$")
_BUTTON = re.compile(r"^pay:([0-9a-f-]{36}):(paid|call)$")
_SAID = {"paid": "Tapped \"Already paid\" on WhatsApp", "call": "Tapped \"Call me\" on WhatsApp"}


# ── what the desktop sends ──────────────────────────────────────────────────

def clean_phone(raw) -> Optional[str]:
    """Digits with the country code (India assumed for a bare 10-digit number), or None."""
    return contacts.normalise_phone(raw) if raw else None


def _text(raw, limit: int) -> str:
    return " ".join(str(raw or "").split())[:limit]


def clean_upi(raw) -> Optional[dict]:
    """{vpa, name, amount_paise, note, invoice, due} or None when no UPI ID was given. A UPI ID that is not one is refused, so a typing
    mistake never reaches a customer as a QR that pays nobody."""
    if not isinstance(raw, dict) or not str(raw.get("vpa") or "").strip():
        return None
    vpa = str(raw["vpa"]).strip()
    if not _VPA.match(vpa):
        raise EO.EmailError("bad_upi", "%s is not a UPI ID (it looks like name@bank)." % vpa)
    try:
        paise = int(round(float(str(raw.get("amount") or 0).replace(",", "")) * 100))
    except ValueError:
        paise = 0
    if not 0 < paise < MAX_PAISE:
        raise EO.EmailError("bad_amount", "The amount to ask for must be more than zero.")
    return {"vpa": vpa, "name": _text(raw.get("name"), 60), "amount_paise": paise, "note": _text(raw.get("note"), 50),
            "invoice": _text(raw.get("invoice"), 40), "due": _text(raw.get("due"), 30)}


def amount_text(paise: int) -> str:
    """Rs. amounts the Indian way: 1,20,000 or 48,000.50."""
    rupees, rest = divmod(int(paise), 100)
    digits = str(rupees)
    head, tail = digits[:-3], digits[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    out = ",".join(groups + [tail]) if groups else tail
    return out + (".%02d" % rest if rest else "")


def upi_uri(upi: dict) -> str:
    """The UPI deep link every UPI app reads, from a QR or a tap (NPCI's upi://pay)."""
    parts = [("pa", upi["vpa"]), ("pn", upi.get("name") or upi["vpa"]), ("am", "%d.%02d" % divmod(upi["amount_paise"], 100)), ("cu", "INR")]
    if upi.get("note"):
        parts.append(("tn", upi["note"]))
    return "upi://pay?" + "&".join("%s=%s" % (k, quote(str(v), safe="@.-_")) for k, v in parts)


def qr_png(text: str, scale: int = 8) -> bytes:
    import segno                                            # only the pages and the set-up draw a QR
    out = io.BytesIO()
    segno.make(text, error="m").save(out, kind="png", scale=scale, border=4)
    return out.getvalue()


def new_token() -> str:
    return secrets.token_urlsafe(16)


def pay_url(token: Optional[str], upi: Optional[dict] = None) -> str:
    """The ladder's pay page. The address is this server's own, or the one written down at sync (upi["base"]): in the split
    deployment (render.yaml) the gateway knows its address and the worker, which sends the WhatsApp rungs, does not."""
    base = EO.public_url() or str((upi or {}).get("base") or "")
    return "%s/pay/%s" % (base, token) if (base and token) else ""


def fill_pay_link(steps: list, url: str, upi: Optional[dict]) -> list:
    """"{pay_link}" in a rung's text becomes the pay page; without one, the UPI ID; without that, the line goes."""
    out = []
    for s in steps:
        s = dict(s)
        body = s.get("body") or ""
        if "{pay_link}" in body:
            if url or upi:
                body = body.replace("{pay_link}", url or ("UPI ID " + upi["vpa"]))
            else:
                body = "\n".join(line for line in body.split("\n") if "{pay_link}" not in line)
            s["body"] = body
        out.append(s)
    return out


# ── what the desktop reads back ──────────────────────────────────────────────

def view(cur, enrolment_id, steps: list, to_phone: Optional[str], wa_due, wa_note: Optional[str]) -> dict:
    cur.execute("select s.step, s.at, coalesce(m.status, 'queued'), coalesce(m.error ->> 'title', m.error ->> 'message')"
                " from email_wa_sends s left join outbox o on o.id = s.outbox_id"
                " left join messages m on m.id = o.message_id where s.enrolment_id = %s order by s.step", (enrolment_id,))
    sent = [{"step": step, "key": steps[step].get("key") if step < len(steps) else "", "at": at, "state": state, "error": error or ""}
            for step, at, state, error in cur.fetchall()]
    last = sent[-1]["step"] if sent else -1
    left = [i for i in range(last + 1, len(steps)) if EO.on_channel(steps[i], "wa")]
    nxt = {"at": wa_due, "key": steps[left[0]].get("key") if left else ""} if wa_due else None
    return {"to_phone": to_phone or "", "sent": sent, "next": nxt, "note": wa_note or ""}


# ── sending ─────────────────────────────────────────────────────────────────

def _param(text: str) -> str:
    """A template value: Meta refuses new lines, tabs and runs of spaces in one."""
    return _text(text, 200) or "-"


def components(enrolment_id, to_name: str, upi: dict, token: str) -> list:
    page = pay_url(token, upi)
    return [
        {"type": "header", "parameters": [{"type": "image", "image": {"link": page + ".png"}}]},
        {"type": "body", "parameters": [{"type": "text", "text": _param(v)} for v in
                                        (to_name or "Sir/Madam", upi.get("invoice") or upi.get("note") or "-", amount_text(upi["amount_paise"]),
                                         upi.get("due") or "-")]},
        {"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": token}]},
        {"type": "button", "sub_type": "quick_reply", "index": "1", "parameters": [{"type": "payload", "payload": "pay:%s:paid" % enrolment_id}]},
        {"type": "button", "sub_type": "quick_reply", "index": "2", "parameters": [{"type": "payload", "payload": "pay:%s:call" % enrolment_id}]},
    ]


_DUE = ("select id, tenant_id, to_phone, to_name, steps, wa_step, upi, pay_token, to_email from email_enrolments"
        " where wa_due_at <= %s and to_phone is not null and reply_snippet is null"
        " and (state in ('active', 'done') or (state = 'stopped' and stop_reason = 'bounced'))"
        " order by wa_due_at limit %s for update skip locked")


def run_due(cur, now: Optional[datetime] = None, limit: int = 50) -> int:
    """Queue every WhatsApp rung that is due. Returns how many were queued. A bounced e-mail address does not stop WhatsApp."""
    now = now or utcnow()
    cur.execute(_DUE, (now, limit))
    queued = 0
    for eid, tenant_id, phone, name, steps, wa_step, upi, token, email in cur.fetchall():
        upi = upi if isinstance(upi, dict) else json.loads(upi or "null")
        found, due = EO.ladder_next(steps, wa_step, now, "wa")
        if found is None or not (upi and token):
            cur.execute("update email_enrolments set wa_due_at = null where id = %s", (eid,))
            continue
        if due > now:
            cur.execute("update email_enrolments set wa_due_at = %s where id = %s", (due, eid))
            continue
        if not pay_url(token, upi):
            _hold(cur, eid, now, "This server's public address (PUBLIC_URL) is not set, so the QR cannot be shown.")
            continue
        cur.execute("savepoint wa_rung")
        try:
            cur.execute("select contact_id from wa_resolve_contact(%s, %s, %s, %s, %s, %s, %s)",
                        (tenant_id, phone, None, None, None, name or None, "payment_reminder"))
            contact_id = cur.fetchone()[0]
            outbox_id = send.enqueue_template(cur, tenant_id, contact_id=contact_id, name=TEMPLATE, language=LANGUAGE,
                                              components=components(eid, name, upi, token), idem_key="payladder:%s:%s" % (eid, found),
                                              sender="system", now=now)
        except send.SendRefused as why:
            cur.execute("rollback to savepoint wa_rung")
            if why.reason == "opted_out":                   # the customer blocked business messages: WhatsApp stops, e-mail goes on
                cur.execute("update email_enrolments set wa_due_at = null, wa_note = %s where id = %s",
                            ("The customer has opted out of WhatsApp messages from you.", eid))
            else:
                _hold(cur, eid, now, _why(why))
            continue
        cur.execute("release savepoint wa_rung")
        cur.execute("insert into email_wa_sends (tenant_id, enrolment_id, step, outbox_id, at) values (%s, %s, %s, %s, %s)"
                    " on conflict (enrolment_id, step) do nothing", (tenant_id, eid, found, outbox_id, now))
        _later, nxt = EO.ladder_next(steps, found, now + timedelta(seconds=1), "wa")
        cur.execute("update email_enrolments set wa_step = %s, wa_note = null, wa_due_at = %s, updated_at = %s where id = %s",
                    (found, max(nxt, now + timedelta(minutes=1)) if nxt else None, now, eid))
        EO._event(cur, tenant_id, eid, "sent", email or phone, step=found, subject="WhatsApp: %s" % TEMPLATE)
        queued += 1
    return queued


def _why(refused: send.SendRefused) -> str:
    if refused.reason == "no_number":
        return "Connect your WhatsApp number in Prism to send WhatsApp reminders. (%s)" % refused
    if refused.reason == "template_not_approved":
        return "Meta has not approved the payment reminder message yet. (%s)" % refused
    return str(refused)


def _hold(cur, eid, now: datetime, note: str) -> None:
    cur.execute("update email_enrolments set wa_due_at = %s, wa_note = %s where id = %s", (now + RETRY_AFTER, note[:300], eid))


# ── the customer answers ────────────────────────────────────────────────────

def on_message(cur, tenant_id, canonical: dict, when: datetime) -> bool:
    """A reminder's button, or any message from a number we sent a reminder to: stop that customer's ladders and keep what they said."""
    m = _BUTTON.match(str(canonical.get("payload_id") or "")) if canonical.get("msg_type") == "button" else None
    if m:
        cur.execute("select id, state, to_email from email_enrolments where id = %s and tenant_id = %s and kind = 'payment' for update",
                    (m.group(1), tenant_id))
        rows, said = cur.fetchall(), _SAID[m.group(2)]
    else:
        phone = "".join(ch for ch in str(canonical.get("wa_id") or "") if ch.isdigit())
        if not phone:
            return False
        cur.execute("select id, state, to_email from email_enrolments where tenant_id = %s and kind = 'payment' and to_phone = %s"
                    " and wa_step >= 0 and reply_snippet is null and state in ('active', 'done') for update", (tenant_id, phone))
        rows = cur.fetchall()
        said = "On WhatsApp: " + (_text(canonical.get("text"), 280) or "[%s]" % (canonical.get("msg_type") or "message"))
    for eid, state, email in rows:
        cur.execute("update email_enrolments set reply_snippet = %s, wa_due_at = null, updated_at = %s where id = %s", (said, when, eid))
        if state == "active":
            EO._finish(cur, tenant_id, eid, "stopped", "replied", when)
        EO._event(cur, tenant_id, eid, "replied", email or "", detail=said)
    return bool(rows)


# ── the pay page ─────────────────────────────────────────────────────────────

def lookup(cur, token: str) -> Optional[dict]:
    cur.execute("select upi from email_enrolments where pay_token = %s", (token[:64],))
    row = cur.fetchone()
    if not row or not row[0]:
        return None
    return row[0] if isinstance(row[0], dict) else json.loads(row[0])


_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pay by UPI</title><style>body{{font-family:system-ui,sans-serif;max-width:26rem;margin:2rem auto;padding:0 1rem;color:#222;text-align:center}}
.amt{{font-size:2rem;margin:.2rem 0}} img{{width:16rem;max-width:90%;image-rendering:pixelated}} .muted{{color:#666;font-size:.9rem}}
a.btn{{display:inline-block;margin:1rem 0;padding:.7rem 1.4rem;border-radius:.5rem;background:#222;color:#fff;text-decoration:none}}
code{{background:#f2f2f2;padding:.15rem .4rem;border-radius:.3rem}}</style></head><body>{body}</body></html>"""


def page_html(upi: Optional[dict], token: str) -> str:
    if upi is None:
        return _PAGE.format(body="<p>This payment link is not in use any more. Please ask the sender for a new one.</p>")
    e = html.escape
    who = e(upi.get("name") or upi["vpa"])
    lines = ["<p class=\"muted\">Pay %s</p>" % who, "<p class=\"amt\">Rs. %s</p>" % amount_text(upi["amount_paise"])]
    if upi.get("invoice"):
        lines.append("<p class=\"muted\">Invoice %s%s</p>" % (e(upi["invoice"]), (" · due " + e(upi["due"])) if upi.get("due") else ""))
    lines += ["<img src=\"%s.png\" alt=\"UPI QR code\">" % e(token),
              "<p class=\"muted\">Scan with any UPI app: Google Pay, PhonePe, Paytm or your bank's app.</p>",
              "<a class=\"btn\" href=\"%s\">Open in a UPI app</a>" % e(upi_uri(upi)),
              "<p class=\"muted\">Or pay to the UPI ID <code>%s</code></p>" % e(upi["vpa"]),
              "<p class=\"muted\">Check the name your UPI app shows before you pay.</p>"]
    return _PAGE.format(body="\n".join(lines))


def mount(app, *, connect) -> None:
    from fastapi.concurrency import run_in_threadpool
    from fastapi.responses import HTMLResponse, Response

    def _find(token: str):
        conn = connect()
        try:
            with conn.cursor() as cur:
                return lookup(cur, token)
        finally:
            conn.close()

    headers = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer"}

    @app.get("/pay/{token}")
    async def pay_page(token: str):
        name, png = (token[:-4], True) if token.endswith(".png") else (token, False)
        upi = await run_in_threadpool(_find, name)
        if png:
            if upi is None:
                return Response(status_code=404, headers=headers)
            return Response(qr_png(upi_uri(upi)), media_type="image/png", headers=headers)
        return HTMLResponse(page_html(upi, name), status_code=200 if upi else 404, headers=headers)


# ── setting it up ───────────────────────────────────────────────────────────

def template_components(base: str, handle: str) -> list:
    return [{"type": "HEADER", "format": "IMAGE", "example": {"header_handle": [handle]}},
            {"type": "BODY", "text": BODY, "example": {"body_text": [SAMPLE]}},
            {"type": "BUTTONS", "buttons": [{"type": "URL", "text": BUTTONS[0], "url": base + "/pay/{{1}}", "example": [base + "/pay/sample"]},
                                            {"type": "QUICK_REPLY", "text": BUTTONS[1]}, {"type": "QUICK_REPLY", "text": BUTTONS[2]}]}]


def status(cur, tenant_id) -> dict:
    """Can WhatsApp reminders go from this workspace? {number, template, public_url, ready, note}."""
    cur.execute("select count(*) from phone_numbers where tenant_id = %s", (tenant_id,))
    numbers = cur.fetchone()[0]
    cur.execute("select status, reject_reason from templates where tenant_id = %s and name = %s and language = %s order by created_at desc limit 1",
                (tenant_id, TEMPLATE, LANGUAGE))
    row = cur.fetchone()
    tpl = row[0] if row else ""
    note = ""
    if not numbers:
        note = "Connect your WhatsApp number in Prism first."
    elif numbers > 1:
        note = "This workspace has several WhatsApp numbers; reminders need exactly one."
    elif not tpl:
        note = "Submit the payment reminder message to Meta."
    elif tpl in ("REJECTED", "DRAFT"):
        note = "Meta did not accept the payment reminder message%s." % ((": " + str(row[1])) if row and row[1] else "")
    elif tpl != "APPROVED":
        note = "Meta is reviewing the payment reminder message (usually minutes, sometimes a day)."
    if not EO.public_url():
        note = note or "This server's public address (PUBLIC_URL) is not set."
    return {"numbers": numbers, "template": tpl, "public_url": bool(EO.public_url()), "ready": numbers == 1 and tpl == "APPROVED"
            and bool(EO.public_url()), "note": note}


def setup(conn, *, graph, vault, app_id: str, tenant_id, now: Optional[datetime] = None) -> dict:
    """Submit prism_payment_due to Meta for this workspace (once; again only after a rejection). Returns status()."""
    with conn.cursor() as cur:
        now_status = status(cur, tenant_id)
        cur.execute("select id from wabas where tenant_id = %s order by created_at limit 2", (tenant_id,))
        wabas = cur.fetchall()
    if now_status["template"] in ("APPROVED", "PENDING", "IN_APPEAL"):
        return now_status
    base = EO.public_url()
    if not base:
        raise LookupError("this server's public address (PUBLIC_URL) is not set")
    if len(wabas) != 1:
        raise LookupError("connect exactly one WhatsApp Business Account first" if not wabas else "this workspace has several WhatsApp accounts")
    if vault is None or not app_id:
        raise LookupError("template submission is not set up on this server (token key or WA_APP_ID missing)")
    with conn.cursor() as cur:
        _meta, token = templates._waba_token(cur, vault, tenant_id, wabas[0][0])   # noqa: SLF001
    sample = qr_png(upi_uri({"vpa": "sample@upi", "name": "Sample", "amount_paise": 4800000, "note": "INV-2026-114"}))
    handle = graph.resumable_upload(token, app_id, "upi_qr.png", "image/png", sample)
    templates.create_template(conn, graph=graph, vault=vault, tenant_id=tenant_id, waba_row_id=wabas[0][0], name=TEMPLATE, language=LANGUAGE,
                              category="UTILITY", components=template_components(base, handle), now=now)
    with conn.cursor() as cur:
        return status(cur, tenant_id)
