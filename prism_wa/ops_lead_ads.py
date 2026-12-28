"""Routes for lead ads (lead_ads.py):  lead_ads/list  lead_ads/mark"""
from __future__ import annotations

from prism_wa import lead_ads
from prism_wa.ops_common import jsonable, need


def list_(cur, t, d):
    return {"leads": jsonable(lead_ads.list_leads(cur, t, d.get("state") or "new", max(1, min(int(d.get("limit") or 100), 500))))}


def mark(cur, t, d):
    need(d, "ids", "state")
    return {"changed": lead_ads.mark(cur, t, d["ids"], d["state"])}


OPS = {"/internal/lead_ads/list": list_, "/internal/lead_ads/mark": mark}
