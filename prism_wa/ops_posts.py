"""Routes for scheduled Instagram posts (social_posts.py):  posts/list  posts/schedule  posts/cancel"""
from __future__ import annotations

from datetime import datetime, timezone

from prism_wa import inbox, social_posts
from prism_wa.ops_common import jsonable, need


def _when(text) -> datetime:
    try:
        at = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        raise social_posts.PostError("bad_time", "choose a date and time") from None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def list_(cur, t, d):
    return {"posts": jsonable(social_posts.list_posts(cur, t, d.get("state") or "", max(1, min(int(d.get("limit") or 100), 300))))}


def schedule(cur, t, d):
    need(d, "account_id", "kind", "asset_id", "at")
    agent = inbox._agent(cur, t, d["by_agent_id"]) if d.get("by_agent_id") else {}
    return {"post": jsonable(social_posts.schedule(cur, t, agent, account_id=d["account_id"], kind=d["kind"], asset_id=d["asset_id"], caption=str(d.get("caption") or ""), at=_when(d["at"])))}


def cancel(cur, t, d):
    need(d, "post_id")
    return {"post": jsonable(social_posts.cancel(cur, t, d["post_id"]))}


OPS = {"/internal/posts/list": list_, "/internal/posts/schedule": schedule, "/internal/posts/cancel": cancel}
