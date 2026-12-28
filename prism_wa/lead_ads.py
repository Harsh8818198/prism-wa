"""Lead ads (Meta "Lead Ads" / leadgen webhook, read 28-Dec-2026): a person fills in a Facebook or Instagram lead form and the lead lands in Prism.

Meta tells this service (webhook field `leadgen` on the Page: a leadgen id, form id, ad id) and then the lead itself is READ with the Page's token (`GET /<leadgen_id>?fields=field_data,...`;
needs the `leads_retrieval` permission). The answers are kept in `lead_ad_leads`. The app hands new ones to Leads & Outreach by intent (it is the app, not this service, that knows what a
Leads contact is), then marks them imported. Nothing is sent to the person: a form answer is not consent to be messaged on WhatsApp.

    parse_change()   a webhook change -> an Event, for a `leadgen` field only
    on_lead()        the job: read the lead from Meta and keep it
    list_leads() / mark()   what the app reads and settles
NOT RUN AGAINST META LIVE: tested against a fake Graph server. The Page must be subscribed to `leadgen` (social.choose tries it) and the app approved for `leads_retrieval`.
"""
from __future__ import annotations

import logging
import re
from typing import Optional

from psycopg2.extras import Json

from prism_wa.events import Event, _dict, _str, _when
from prism_wa.graph import GraphError

log = logging.getLogger("prism_wa.lead_ads")

KIND = "lead_ad"
STATES = ("new", "imported", "dismissed")
FIELD_KEYS = {"full_name": "name", "name": "name", "email": "email", "phone_number": "phone", "phone": "phone", "company_name": "company", "company": "company",
              "job_title": "title", "city": "city"}


class LeadAdError(Exception):
    def __init__(self, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.reason = reason


def parse_change(obj: str, account: str, change: dict, entry_time) -> Optional[Event]:
    change = _dict(change)
    value = _dict(change.get("value"))
    if obj != "page" or _str(change.get("field")) != "leadgen":
        return None
    lead_id = _str(value.get("leadgen_id"))
    if not (account and re.match(r"^[0-9]{5,30}$", lead_id)):
        return None
    return Event(kind=KIND, dedupe_key="leadgen:%s" % lead_id, waba_id="", phone_number_id="", occurred_at=_when(value.get("created_time")) or _when(entry_time),
                 raw={"object": obj, "entry_id": account, "change": {"field": "leadgen", "value": value}}, wamid=lead_id, msg_type="lead", text="", channel="messenger", account_id=account)


def _answers(field_data) -> tuple:
    """(the standard fields, every answer by question key) from Meta's field_data: [{"name": "email", "values": ["a@b.in"]}, ...]."""
    standard, every = {}, {}
    for item in field_data or []:
        item = _dict(item)
        key = re.sub(r"[^a-z0-9_]+", "_", _str(item.get("name")).lower()).strip("_")[:60]
        vals = [str(v).strip() for v in (item.get("values") or []) if str(v).strip()]
        if not (key and vals):
            continue
        every[key] = ", ".join(vals)[:500]
        slot = FIELD_KEYS.get(key)
        if slot and slot not in standard:
            standard[slot] = vals[0][:200]
    if "name" not in standard:
        first, last = every.get("first_name", ""), every.get("last_name", "")
        standard["name"] = (first + " " + last).strip()[:200]
    return standard, every


def on_lead(cur, tenant_id, event: dict) -> None:
    from prism_wa import social
    from prism_wa.ingest import Skip
    c = event["canonical"]
    lead_id, page = c.get("wamid"), c.get("account_id")
    if not (lead_id and page):
        raise Skip("a lead event with no id")
    cur.execute("select 1 from lead_ad_leads where tenant_id = %s and leadgen_id = %s", (tenant_id, lead_id))
    if cur.fetchone():
        return                                                                       # a redelivery
    acct = social._account_for(cur, tenant_id, "messenger", page)
    graph, _vault = social._need_tools()
    if acct is None:
        raise Skip("a lead for a Page that is not connected")
    value = ((event.get("raw") or {}).get("change") or {}).get("value") or {}
    try:
        got = graph._call("GET", lead_id, token=social._page_token(acct, "messenger"),
                          query={"fields": "created_time,ad_id,ad_name,adset_name,campaign_name,form_id,field_data"})
    except GraphError as exc:
        raise LeadAdError("meta_refused", "Meta would not give the lead (does the app have leads_retrieval?): %s" % (exc.details or exc.message)) from exc
    standard, every = _answers(got.get("field_data"))
    when = _when(got.get("created_time")) or event["occurred_at"] or event["received_at"]
    cur.execute("insert into lead_ad_leads (tenant_id, leadgen_id, page_id, form_id, ad_id, ad_name, campaign_name, name, email, phone, company, title, city, fields, created_at)"
                " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) on conflict (tenant_id, leadgen_id) do nothing",
                (tenant_id, lead_id, page, _str(got.get("form_id")) or _str(value.get("form_id")), _str(got.get("ad_id")) or _str(value.get("ad_id")), _str(got.get("ad_name"))[:200],
                 _str(got.get("campaign_name"))[:200], standard.get("name", ""), standard.get("email", ""), standard.get("phone", ""), standard.get("company", ""),
                 standard.get("title", ""), standard.get("city", ""), Json(every), when))


def list_leads(cur, tenant_id, state: str = "new", limit: int = 100) -> list:
    if state not in STATES + ("all",):
        raise LeadAdError("bad_state", "state is new, imported, dismissed or all")
    cur.execute("select id, leadgen_id, form_id, ad_id, ad_name, campaign_name, name, email, phone, company, title, city, fields, created_at, state from lead_ad_leads"
                " where tenant_id = %s" + ("" if state == "all" else " and state = %s") + " order by created_at desc limit %s",
                (tenant_id, limit) if state == "all" else (tenant_id, state, limit))
    cols = ("id", "leadgen_id", "form_id", "ad_id", "ad_name", "campaign_name", "name", "email", "phone", "company", "title", "city", "fields", "created_at", "state")
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def mark(cur, tenant_id, ids: list, state: str) -> int:
    if state not in STATES:
        raise LeadAdError("bad_state", "state is new, imported or dismissed")
    if not isinstance(ids, list) or not ids or len(ids) > 500:
        raise LeadAdError("bad_ids", "send 1 to 500 lead ids")
    cur.execute("update lead_ad_leads set state = %s where tenant_id = %s and id = any(%s::uuid[])", (state, tenant_id, [str(i) for i in ids]))
    return cur.rowcount
