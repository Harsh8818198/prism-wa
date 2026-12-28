"""The persistent menu on Instagram and Messenger (Meta docs "The persistent menu", read 28-Dec-2026): a short list always reachable beside the message box of a chat.

Each entry is either a LINK (opens a web address) or a REPLY (a tap sends us a `postback`, and the owner's ready answer is sent at once). Meta suggests five entries at most; a title is at most
30 characters. Instagram does not offer `composer_input_disabled`, so it is only sent for Messenger. The menu does not update live in chats that are already open: a person sees the new one
when they refresh their inbox. Same call as the ice breakers (`POST me/messenger_profile`, Instagram with `platform=instagram`). NOT RUN AGAINST META LIVE."""
from __future__ import annotations

import re
import uuid
from typing import Optional
from urllib.parse import urlsplit

from psycopg2.extras import Json

from prism_wa import social_ice_breakers as ice
from prism_wa.jobs import utcnow

MAX_ITEMS = 5
MAX_TITLE = 30
MAX_REPLY = 1000
PREFIX = "pm:"
ID = re.compile(r"^[0-9a-f]{8}$")


def get(cur, tenant_id, account_id) -> dict:
    cur.execute("select kind, persistent_menu, persistent_menu_synced_at from social_accounts where id = %s and tenant_id = %s", (account_id, tenant_id))
    row = cur.fetchone()
    if row is None:
        raise ice.IceBreakerError("unknown_account", "that Instagram or Facebook account is not connected to this workspace")
    return {"account_id": str(account_id), "channel": row[0], "items": list(row[1] or []), "synced_at": row[2], "max_items": MAX_ITEMS, "max_title": MAX_TITLE}


def clean(items) -> list:
    if not isinstance(items, list):
        raise ice.IceBreakerError("bad_items", "send a list of menu entries")
    out, seen = [], set()
    for it in items:
        if not isinstance(it, dict):
            continue
        title = re.sub(r"\s+", " ", str(it.get("title") or "")).strip()
        if not title:
            continue
        if len(title) > MAX_TITLE:
            raise ice.IceBreakerError("too_long", "a menu title is at most %d characters: \"%s…\"" % (MAX_TITLE, title[:20]))
        if title.lower() in seen:
            raise ice.IceBreakerError("duplicate", "two menu entries are the same: \"%s\"" % title)
        seen.add(title.lower())
        kind = it.get("kind") or ("link" if it.get("url") else "reply")
        item = {"id": str(it.get("id")) if ID.match(str(it.get("id") or "")) else uuid.uuid4().hex[:8], "title": title, "kind": kind}
        if kind == "link":
            url = str(it.get("url") or "").strip()
            parts = urlsplit(url)
            if parts.scheme != "https" or not parts.netloc or "." not in parts.netloc or len(url) > 500:
                raise ice.IceBreakerError("bad_link", "a link must be a full web address starting with https://: \"%s\"" % title)
            item["url"] = url
        elif kind == "reply":
            reply = str(it.get("reply") or "").strip()
            if not reply:
                raise ice.IceBreakerError("reply_required", "write the answer people get when they tap \"%s\"" % title)
            if len(reply) > MAX_REPLY:
                raise ice.IceBreakerError("too_long", "a ready answer is at most %d characters" % MAX_REPLY)
            item["reply"] = reply
        else:
            raise ice.IceBreakerError("bad_kind", "a menu entry is a link or a reply")
        out.append(item)
    if len(out) > MAX_ITEMS:
        raise ice.IceBreakerError("too_many", "Meta suggests at most %d menu entries" % MAX_ITEMS)
    return out


def _body(kind: str, items: list) -> dict:
    ctas = [({"type": "web_url", "title": i["title"], "url": i["url"]} if i["kind"] == "link" else {"type": "postback", "title": i["title"], "payload": PREFIX + i["id"]}) for i in items]
    menu = {"locale": "default", "call_to_actions": ctas}
    if kind == "messenger":
        menu["composer_input_disabled"] = False
    return {"persistent_menu": [menu]}


def save(cur, tenant_id, account_id, items) -> dict:
    a = ice._account(cur, tenant_id, account_id)
    items = clean(items)
    if not items:
        return clear(cur, tenant_id, account_id)
    ice._profile(a, _body(a["kind"], items))
    cur.execute("update social_accounts set persistent_menu = %s, persistent_menu_synced_at = %s where id = %s", (Json(items), utcnow(), account_id))
    return get(cur, tenant_id, account_id)


def clear(cur, tenant_id, account_id) -> dict:
    a = ice._account(cur, tenant_id, account_id)
    cur.execute("select persistent_menu from social_accounts where id = %s", (account_id,))
    if cur.fetchone()[0]:
        ice._profile(a, {"fields": ["persistent_menu"]}, method="DELETE")
    cur.execute("update social_accounts set persistent_menu = '[]'::jsonb, persistent_menu_synced_at = null where id = %s", (account_id,))
    return get(cur, tenant_id, account_id)


def answer_for(cur, tenant_id, channel: str, account_external_id: str, payload: str) -> Optional[str]:
    """The ready answer for a tapped menu entry, or None."""
    if not (payload or "").startswith(PREFIX):
        return None
    cur.execute("select persistent_menu from social_accounts where tenant_id = %s and kind = %s and external_id = %s", (tenant_id, channel, account_external_id))
    row = cur.fetchone()
    for it in (row[0] if row else None) or []:
        if PREFIX + it.get("id", "") == payload and it.get("kind") == "reply":
            return (it.get("reply") or "").strip() or None
    return None
