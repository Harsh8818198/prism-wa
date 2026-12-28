"""Cash on delivery: cancel an order the customer never answered (docs/WHATSAPP_COMPETITOR_GAP.md G5).

The COD confirmation template (template_library `cod_confirm_request`) asks the customer to tap Confirm, Cancel or Pay online. Those taps start the flows that mark the order. This module adds the
missing case, SILENCE: when the confirmation template is sent, a `cod_orders` row starts waiting; after the owner's number of hours, if the customer has sent nothing at all since, the order is
cancelled by silence: the contact gets CODStatus = cancelled and the tag `cod-auto-cancelled`, the store's cancel address (if the owner set one) is told, and the chat says so in a line.
Any message from the customer, even an unrelated one, ends the waiting ('replied'): a person is better placed than a timer to read it. Off until the owner switches it on.

    on_template_sent()  called by send.py for every template queued (cheap: a workspace without COD switched on costs one lookup)
    run_due()           the worker's sweep
"""
from __future__ import annotations

import ipaddress
import json
import logging
import socket
import urllib.request
from datetime import datetime, timedelta
from typing import Callable, Optional
from urllib.parse import urlsplit

from prism_wa import ai_profile, contacts, plans
from prism_wa.jobs import utcnow

log = logging.getLogger("prism_wa.cod")

DEFAULTS = {"enabled": False, "cancel_after_h": 24, "cancel_url": "", "template_name": "cod_confirm_request"}
ATTRIBUTE = "CODStatus"
TAG = "cod-auto-cancelled"


class CodError(Exception):
    def __init__(self, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.reason = reason


def get(cur, tenant_id) -> dict:
    cur.execute("select enabled, cancel_after_h, cancel_url, template_name from cod_settings where tenant_id = %s", (tenant_id,))
    row = cur.fetchone()
    return dict(zip(("enabled", "cancel_after_h", "cancel_url", "template_name"), row)) if row else dict(DEFAULTS)


def save(cur, tenant_id, patch: dict) -> dict:
    plans.require(cur, tenant_id, "commerce", "Cash on delivery")
    new = {**get(cur, tenant_id)}
    for k in patch:
        if k not in DEFAULTS:
            raise CodError("unknown_setting", "there is no COD setting called %s" % k)
    new.update(patch)
    if not isinstance(new["enabled"], bool):
        raise CodError("bad_enabled", "enabled is true or false")
    try:
        new["cancel_after_h"] = int(new["cancel_after_h"])
    except (TypeError, ValueError):
        raise CodError("bad_hours", "the hours of silence are a whole number") from None
    if not 1 <= new["cancel_after_h"] <= 168:
        raise CodError("bad_hours", "cancel after 1 to 168 hours (a week) of silence")
    url = str(new["cancel_url"] or "").strip()
    if url:
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.netloc or "." not in parts.netloc or len(url) > 500:
            raise CodError("bad_url", "the store's cancel address must be a full web address starting with https://")
    new["cancel_url"] = url
    name = str(new["template_name"] or "").strip()
    if not name or len(name) > 80:
        raise CodError("bad_template", "say which template is your COD confirmation")
    new["template_name"] = name
    cur.execute("insert into cod_settings (tenant_id, enabled, cancel_after_h, cancel_url, template_name, updated_at) values (%s, %s, %s, %s, %s, now())"
                " on conflict (tenant_id) do update set enabled = excluded.enabled, cancel_after_h = excluded.cancel_after_h, cancel_url = excluded.cancel_url,"
                " template_name = excluded.template_name, updated_at = now()", (tenant_id, new["enabled"], new["cancel_after_h"], url, name))
    return new


def recent(cur, tenant_id, limit: int = 30) -> list:
    cur.execute("select o.id, o.contact_id, c.name, c.phone, o.sent_at, o.state, o.resolved_at from cod_orders o join contacts c on c.id = o.contact_id"
                " where o.tenant_id = %s order by o.sent_at desc limit %s", (tenant_id, max(1, min(int(limit), 100))))
    return [dict(zip(("id", "contact_id", "contact_name", "contact_phone", "sent_at", "state", "resolved_at"), r)) for r in cur.fetchall()]


def on_template_sent(cur, tenant_id, contact_id, payload: dict, now: Optional[datetime] = None) -> None:
    """A template was queued for a contact. If it is the COD confirmation and the workspace has auto-cancel on, start waiting. Never raises."""
    name = ((payload or {}).get("template") or {}).get("name")
    if not name:
        return
    try:
        cur.execute("savepoint cod_note")
        cur.execute("select 1 from cod_settings where tenant_id = %s and enabled and template_name = %s", (tenant_id, name))
        if cur.fetchone():
            cur.execute("insert into cod_orders (tenant_id, contact_id, template_name, sent_at) values (%s, %s, %s, %s)", (tenant_id, contact_id, name, now or utcnow()))
        cur.execute("release savepoint cod_note")
    except Exception:                                                                 # noqa: BLE001
        cur.execute("rollback to savepoint cod_note")
        log.info("could not note a COD confirmation")


def _safe_post(url: str, body: dict) -> int:
    """POST JSON to the store's cancel address: https only, never to this machine's own network, short timeout. -> the HTTP status."""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise CodError("bad_url", "not an https address")
    for info in socket.getaddrinfo(parts.hostname, parts.port or 443, proto=socket.IPPROTO_TCP):
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise CodError("bad_url", "that address points inside a private network")
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "User-Agent": "prism-wa/1.0"}, method="POST")
    with urllib.request.urlopen(req, timeout=8) as resp:                              # noqa: S310  (https only, checked above)
        return resp.status


def _cancel(cur, tenant_id, order: dict, settings: dict, now, post: Callable) -> str:
    """Cancel one silent order. -> a note for the record."""
    defs = contacts.attribute_defs(cur, tenant_id)
    if ATTRIBUTE not in defs:
        cur.execute("insert into attribute_defs (tenant_id, key, type) values (%s, %s, 'string') on conflict (tenant_id, key) do nothing", (tenant_id, ATTRIBUTE))
        defs = contacts.attribute_defs(cur, tenant_id)
    contacts.set_attribute(cur, tenant_id, order["contact_id"], ATTRIBUTE, "cancelled", defs)
    ai_profile.add_tag(cur, tenant_id, order["contact_id"], TAG)
    note = "No reply in %d hours: the COD order was cancelled." % settings["cancel_after_h"]
    cur.execute("select phone from contacts where id = %s", (order["contact_id"],))
    phone = (cur.fetchone() or [""])[0] or ""
    if settings["cancel_url"]:
        try:
            status = post(settings["cancel_url"], {"phone": phone, "reason": "no reply to the COD confirmation within %d hours" % settings["cancel_after_h"]})
            note += " The store was told (HTTP %s)." % status
        except Exception as exc:                                                      # noqa: BLE001
            note += " The store could not be told: %s." % str(exc)[:120]
    cur.execute("select id from conversations where tenant_id = %s and contact_id = %s order by last_active_at desc limit 1", (tenant_id, order["contact_id"]))
    conv = cur.fetchone()
    if conv:
        cur.execute("insert into messages (tenant_id, conversation_id, direction, sender, text, channel, wamid, msg_type, created_at)"
                    " values (%s, %s, 'out', 'system', %s, 'whatsapp', %s, 'note', %s) on conflict (tenant_id, wamid) where wamid is not null do nothing",
                    (tenant_id, conv[0], note, "cod:%s" % order["id"], now))
    return note


def run_due(cur, now: Optional[datetime] = None, limit: int = 50, post: Callable = _safe_post) -> int:
    """Settle every waiting order whose hours are up. -> how many were cancelled."""
    now = now or utcnow()
    cur.execute("select o.id, o.tenant_id, o.contact_id, o.sent_at, s.cancel_after_h, s.cancel_url from cod_orders o join cod_settings s on s.tenant_id = o.tenant_id and s.enabled"
                " where o.state = 'pending' and o.sent_at <= %s::timestamptz - s.cancel_after_h * interval '1 hour' order by o.sent_at limit %s for update of o skip locked", (now, limit))
    cancelled = 0
    for oid, tenant_id, contact_id, sent_at, hours, url in cur.fetchall():
        order = {"id": oid, "contact_id": contact_id}
        cur.execute("select 1 from messages m join conversations v on v.id = m.conversation_id where v.tenant_id = %s and v.contact_id = %s and m.direction = 'in' and m.created_at > %s limit 1",
                    (tenant_id, contact_id, sent_at))
        if cur.fetchone():
            cur.execute("update cod_orders set state = 'replied', resolved_at = %s where id = %s", (now, oid))
            continue
        note = _cancel(cur, tenant_id, order, {"cancel_after_h": hours, "cancel_url": url}, now, post)
        cur.execute("update cod_orders set state = 'auto_cancelled', resolved_at = %s, note = %s where id = %s", (now, note, oid))
        cancelled += 1
    return cancelled
