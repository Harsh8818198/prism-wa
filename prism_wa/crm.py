"""HubSpot: people who start a chat with the business become HubSpot contacts (docs/WHATSAPP_COMPETITOR_GAP.md G11).

The owner pastes a HubSpot PRIVATE APP token (HubSpot, Settings, Integrations, Private apps; scopes `crm.objects.contacts.read` and `.write`). From then on, every contact created AFTER that
moment is sent to HubSpot by the worker's sweep (`run_due`): looked up by e-mail, then by phone, and created when HubSpot does not know them (`POST /crm/v3/objects/contacts`) or updated when it does
(`PATCH`). Contacts that were there before are not sent: that is a decision for the owner, not a surprise. The token is kept encrypted and never shown again. Zoho and Salesforce need an app
registered under the vendor's name first, so they are not here. NOT RUN AGAINST HUBSPOT: tested against a fake HubSpot (`transport` is injectable).
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import Callable, Optional

from prism_wa import plans
from prism_wa.jobs import utcnow
from prism_wa.llm import urllib_transport
from prism_wa.vault import Vault

log = logging.getLogger("prism_wa.crm")

PROVIDERS = ("hubspot",)
API = "https://api.hubapi.com"
TOKEN = re.compile(r"^[A-Za-z0-9._\-]{20,300}$")
FEATURE = "integrations"
PER_PASS = 20


class CrmError(Exception):
    def __init__(self, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.reason = reason


class HubSpot:
    def __init__(self, token: str, *, transport: Callable = urllib_transport):
        self.token, self.transport = token, transport

    def _call(self, method: str, path: str, body: Optional[dict] = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        status, raw = self.transport(method, API + path, data, {"Authorization": "Bearer " + self.token, "Content-Type": "application/json", "Accept": "application/json", "User-Agent": "prism-wa/1.0"})
        try:
            out = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            out = {}
        if status >= 400:
            if status in (401, 403):
                raise CrmError("token_refused", "HubSpot did not accept the token (%s). Make a new private app token with the contacts read and write scopes." % status)
            raise CrmError("hubspot_error", "HubSpot said %s: %s" % (status, str(out.get("message") or "")[:200]))
        return out

    def check(self) -> None:
        self._call("GET", "/crm/v3/objects/contacts?limit=1")

    def find(self, prop: str, value: str) -> Optional[str]:
        got = self._call("POST", "/crm/v3/objects/contacts/search", {"filterGroups": [{"filters": [{"propertyName": prop, "operator": "EQ", "value": value}]}], "limit": 1, "properties": [prop]})
        return (got.get("results") or [{}])[0].get("id") if got.get("results") else None

    def upsert(self, properties: dict, email: str, phone: str) -> str:
        existing = (self.find("email", email) if email else None) or (self.find("phone", phone) if phone else None)
        if existing:
            self._call("PATCH", "/crm/v3/objects/contacts/%s" % existing, {"properties": properties})
            return str(existing)
        return str(self._call("POST", "/crm/v3/objects/contacts", {"properties": properties})["id"])


def _context(tenant_id, provider: str) -> str:
    return "crm:%s:%s" % (provider, tenant_id)


def get(cur, tenant_id) -> dict:
    cur.execute("select provider, enabled, since, last_error, last_ok_at from crm_connections where tenant_id = %s", (tenant_id,))
    rows = [dict(zip(("provider", "enabled", "since", "last_error", "last_ok_at"), r)) for r in cur.fetchall()]
    cur.execute("select count(*) from crm_links where tenant_id = %s", (tenant_id,))
    sent = cur.fetchone()[0]
    return {"connections": rows, "sent": sent, "providers": list(PROVIDERS)}


def connect(cur, tenant_id, vault: Vault, provider: str, token: str, *, transport: Callable = urllib_transport) -> dict:
    plans.require(cur, tenant_id, FEATURE, "Connecting a CRM")
    if provider not in PROVIDERS:
        raise CrmError("bad_provider", "supported CRMs: %s" % ", ".join(PROVIDERS))
    token = (token or "").strip()
    if not TOKEN.match(token):
        raise CrmError("bad_token", "paste the whole private app token from HubSpot")
    HubSpot(token, transport=transport).check()                                       # refuses here, in words, rather than failing later
    blob, ver = vault.encrypt(token, context=_context(tenant_id, provider))
    cur.execute("insert into crm_connections (tenant_id, provider, token_enc, token_ver, enabled, since, last_error) values (%s, %s, %s, %s, true, now(), null)"
                " on conflict (tenant_id, provider) do update set token_enc = excluded.token_enc, token_ver = excluded.token_ver, enabled = true, last_error = null", (tenant_id, provider, blob, ver))
    return get(cur, tenant_id)


def set_enabled(cur, tenant_id, provider: str, enabled: bool) -> dict:
    cur.execute("update crm_connections set enabled = %s, last_error = case when %s then null else last_error end where tenant_id = %s and provider = %s returning 1",
                (bool(enabled), bool(enabled), tenant_id, provider))
    if cur.fetchone() is None:
        raise CrmError("not_connected", "that CRM is not connected")
    return get(cur, tenant_id)


def disconnect(cur, tenant_id, provider: str) -> dict:
    cur.execute("delete from crm_connections where tenant_id = %s and provider = %s", (tenant_id, provider))
    cur.execute("delete from crm_links where tenant_id = %s and provider = %s", (tenant_id, provider))
    return get(cur, tenant_id)


def _properties(name: str, email: str, phone: str, company: str) -> dict:
    parts = (name or "").strip().split(" ", 1)
    props = {"firstname": parts[0] if parts and parts[0] else "", "lastname": parts[1] if len(parts) > 1 else "", "email": email or "", "phone": ("+" + phone.lstrip("+")) if phone else "",
             "company": company or "", "hs_lead_status": "NEW", "lifecyclestage": "lead"}
    return {k: v for k, v in props.items() if v}


def run_due(connect_db: Callable, vault: Vault, *, now: Optional[datetime] = None, transport: Callable = urllib_transport, limit: int = PER_PASS) -> int:
    """Send the contacts created since each connection was made. -> how many were sent. One workspace's failure never stops the others."""
    now = now or utcnow()
    conn = connect_db()
    sent = 0
    try:
        with conn.cursor() as cur:
            cur.execute("select tenant_id, provider, token_enc from crm_connections where enabled")
            for tenant_id, provider, blob in cur.fetchall():
                cur.execute("savepoint crm_sync")
                try:
                    hub = HubSpot(vault.decrypt(bytes(blob), context=_context(tenant_id, provider)), transport=transport)
                    cur.execute("select c.id, c.name, c.email, c.phone, c.company from contacts c join crm_connections k on k.tenant_id = c.tenant_id and k.provider = %s"
                                " where c.tenant_id = %s and c.created_at >= k.since and not exists (select 1 from crm_links l where l.contact_id = c.id and l.provider = %s)"
                                " and (coalesce(c.email, '') <> '' or coalesce(c.phone, '') <> '') order by c.created_at limit %s", (provider, tenant_id, provider, limit))
                    for cid, name, email, phone, company in cur.fetchall():
                        ext = hub.upsert(_properties(name, email, phone, company), email or "", ("+" + re.sub(r"\D", "", phone)) if phone else "")
                        cur.execute("insert into crm_links (tenant_id, provider, contact_id, external_id, synced_at) values (%s, %s, %s, %s, %s) on conflict do nothing", (tenant_id, provider, cid, ext, now))
                        sent += 1
                    cur.execute("update crm_connections set last_error = null, last_ok_at = %s where tenant_id = %s and provider = %s", (now, tenant_id, provider))
                    cur.execute("release savepoint crm_sync")
                except Exception as exc:                                              # noqa: BLE001
                    cur.execute("rollback to savepoint crm_sync")
                    why = str(exc)[:300] if isinstance(exc, CrmError) else "could not reach HubSpot"
                    cur.execute("update crm_connections set last_error = %s where tenant_id = %s and provider = %s", (why, tenant_id, provider))
                    log.info("crm sync failed for a workspace: %s", why)
        conn.commit()
        return sent
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
