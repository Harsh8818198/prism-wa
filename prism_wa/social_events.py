"""Instagram and Messenger messages arriving (docs/WHATSAPP_COMPETITOR_GAP.md G1, G8).

Meta sends them to the same webhook address as WhatsApp, with a different `object`:

    "page"       a Facebook Page's Messenger chat      entry.id = the Page id,              messaging[].sender.id = the person's Page-scoped id
    "instagram"  an Instagram professional account     entry.id = the Instagram account id, messaging[].sender.id = the person's Instagram-scoped id

`normalise` turns those into the same `Event` the rest of the service stores and queues (kind "social_message"); `on_message` is the job that turns a
stored one into a contact, a conversation and a message in the shared Inbox. Flows, the AI agent and the
welcome / out-of-hours messages answer these chats as they answer WhatsApp ones (send.py hands their messages to social.deliver), inside 24 hours; a person can take over
and may reply for 7 days with Meta's Human Agent tag. A tap on a quick reply or a button arrives as a "button_reply" with its payload. Reactions and read receipts are ignored.
"""
from __future__ import annotations

import logging
from typing import Any

from psycopg2.extras import Json

from prism_wa import inbox, webhooks_out
from prism_wa.events import Event, _dict, _list, _str, _when

log = logging.getLogger("prism_wa.social_events")

OBJECTS = {"page": "messenger", "instagram": "instagram"}
KIND = "social_message"
LABEL = {"messenger": "Messenger", "instagram": "Instagram"}


def _ad_referral(ref: dict) -> dict:
    """Which ad a chat came from, when it came from one (a click-to-Instagram-Direct or click-to-Messenger ad): {"ad_id", "ref", "ad_title"}, else {}."""
    if _str(ref.get("source")) != "ADS" or not _str(ref.get("ad_id")):
        return {}
    ctx = _dict(ref.get("ads_context_data"))
    return {"source": "ADS", "ad_id": _str(ref.get("ad_id")), "ref": _str(ref.get("ref"))[:200], "ad_title": _str(ctx.get("ad_title"))[:200]}


def normalise(payload: Any) -> list:
    """A webhook payload -> [Event] for an Instagram or Messenger delivery; [] for anything else. Never raises."""
    payload = _dict(payload)
    channel = OBJECTS.get(payload.get("object"))
    if not channel:
        return []
    events = []
    for entry in _list(payload.get("entry")):
        entry = _dict(entry)
        account = _str(entry.get("id"))
        from prism_wa import social_comments                                     # a comment on a post is a change, not a message
        for change in _list(entry.get("changes")):
            ev = social_comments.parse_change(_str(payload.get("object")), account, change, entry.get("time"))
            if ev is not None:
                events.append(ev)
            from prism_wa import lead_ads                                              # a lead form filled in is a change too
            lead = lead_ads.parse_change(_str(payload.get("object")), account, change, entry.get("time"))
            if lead is not None:
                events.append(lead)
        for item in _list(entry.get("messaging")):
            item = _dict(item)
            message = _dict(item.get("message"))
            postback = _dict(item.get("postback"))                          # a tap on a button, an ice breaker or a menu entry
            mid = _str(message.get("mid")) or _str(postback.get("mid"))
            if not (account and mid):
                continue                                                    # reads, reactions, deliveries: nothing for the Inbox
            echo = bool(message.get("is_echo"))
            sender = _str(_dict(item.get("sender")).get("id"))
            recipient = _str(_dict(item.get("recipient")).get("id"))
            customer = recipient if echo else sender                        # an echo is the business talking: the customer is the other side
            if not customer or customer == account:
                continue
            words = _str(message.get("text")) or _str(postback.get("title"))
            referral = _ad_referral(_dict(message.get("referral")) or _dict(postback.get("referral")) or _dict(item.get("referral")))
            payload_id = _str(postback.get("payload")) or _str(_dict(message.get("quick_reply")).get("payload"))
            kinds, links = [], []
            for att in _list(message.get("attachments")):
                att = _dict(att)
                kinds.append(_str(att.get("type")) or "file")
                url = _str(_dict(att.get("payload")).get("url"))
                if url:
                    links.append(url)
            msg_type = "text" if words and not kinds else (kinds[0] if kinds else "text")
            if payload_id and not kinds:
                msg_type = "button_reply"                                   # a flow's buttons are answered by quick replies and postbacks
            shown = words or ("[%s]%s" % (kinds[0], (" " + links[0]) if links else "") if kinds else "")
            if not shown:
                continue                                                    # a message with no words and no attachment (a like, a sticker we cannot show)
            when = _when(item.get("timestamp")) or _when(entry.get("time"))
            events.append(Event(kind=KIND, dedupe_key="social:%s:%s" % (channel, mid), waba_id="", phone_number_id="", occurred_at=when,
                                raw={"object": payload.get("object"), "entry_id": account, "messaging": item}, wamid=mid, msg_type=msg_type, text=shown, payload_id=payload_id,
                                channel=channel, account_id=account, sender_id=customer, echo=echo,
                                reply_to=_str(_dict(message.get("reply_to")).get("mid")), referral=referral))
    return events


# ── the job ──────────────────────────────────────────────────────────────────

def _contact(cur, tenant_id, channel: str, scoped_id: str, when, source: str = "") -> tuple:
    """-> (contact_id, created). A person is known by the id the channel gave them."""
    cur.execute("select contact_id from contact_identities where tenant_id = %s and kind = %s and value = %s", (tenant_id, channel, scoped_id))
    row = cur.fetchone()
    if row:
        cur.execute("update contact_identities set last_seen = greatest(last_seen, %s) where tenant_id = %s and kind = %s and value = %s",
                    (when, tenant_id, channel, scoped_id))
        return row[0], False
    cur.execute("insert into contacts (tenant_id, name, source_first_seen, last_seen) values (%s, %s, %s, %s) returning id",
                (tenant_id, "%s user" % LABEL[channel], source or channel, when))
    contact_id = cur.fetchone()[0]
    cur.execute("insert into contact_identities (tenant_id, contact_id, kind, value) values (%s, %s, %s, %s)", (tenant_id, contact_id, channel, scoped_id))
    return contact_id, True


def on_message(cur, tenant_id, event: dict) -> None:
    from prism_wa import social
    from prism_wa.ingest import Skip                       # imported here: ingest registers this module's handlers when it loads
    c = event["canonical"]
    channel, account, scoped = c.get("channel"), c.get("account_id"), c.get("sender_id")
    if channel not in OBJECTS.values() or not (account and scoped):
        raise Skip("a social message without an account or a sender")
    when = event["occurred_at"] or event["received_at"]
    ad = c.get("referral") or {}
    contact_id, created = _contact(cur, tenant_id, channel, scoped, when, (channel + "_ad") if ad.get("ad_id") else "")        # a person who came from an ad is counted as one
    if created:
        social.name_the_contact(cur, tenant_id, contact_id, channel, account, scoped)           # a name and a handle, when Meta will say (never blocks the message)
    echo = bool(c.get("echo"))
    cur.execute(
        "insert into conversations (tenant_id, contact_id, channel, last_active_at, last_inbound_at, external_thread_id)"
        " values (%s, %s, %s, %s, %s, %s)"
        " on conflict (contact_id, channel) do update set"
        "   last_active_at  = greatest(conversations.last_active_at, excluded.last_active_at),"
        "   last_inbound_at = case when %s then conversations.last_inbound_at else greatest(conversations.last_inbound_at, excluded.last_inbound_at) end,"
        "   external_thread_id = excluded.external_thread_id"
        " returning id", (tenant_id, contact_id, channel, when, None if echo else when, account, echo))
    conversation_id = cur.fetchone()[0]
    mid = c.get("wamid")
    cur.execute(
        "insert into messages (tenant_id, conversation_id, direction, sender, text, channel, wamid, msg_type, reply_to, raw_payload, message_hash, created_at)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
        " on conflict (tenant_id, wamid) where wamid is not null do nothing returning id",
        (tenant_id, conversation_id, "out" if echo else "in", "agent" if echo else "customer", c.get("text") or "[%s]" % (c.get("msg_type") or "message"), channel, mid,
         c.get("msg_type") or "text", c.get("reply_to") or None, Json(event["raw"]), mid, when))
    stored = cur.fetchone()
    if stored is None:
        return                                                  # a redelivery, or the echo of a message this service sent itself
    cur.execute("update conversations set message_count = message_count + 1, substantive_count = substantive_count + %s where id = %s",
                (1 if c.get("msg_type") == "text" else 0, conversation_id))
    if echo:
        return                                                  # the business typed it in its own app: it is in the chat now, and nothing else happens
    webhooks_out.emit(cur, tenant_id, "message.received", lambda: {
        "message_id": str(stored[0]), "conversation_id": str(conversation_id), "contact_id": str(contact_id), "wamid": mid, "type": c.get("msg_type"),
        "text": (c.get("text") or "")[:1000], "channel": channel, "received_at": when.isoformat()})
    cur.execute("update contacts set last_seen = greatest(last_seen, %s), first_msg_tag = coalesce(first_msg_tag, %s) where id = %s",
                (when, ("ad:%s" % ad["ad_id"]) if ad.get("ad_id") else None, contact_id))
    inbox.on_customer_message(cur, tenant_id, conversation_id, when)               # a closed chat reopens, unassigned, for a person to pick up
    # A flow answers first, then an AI agent; the welcome / out-of-hours message is only for chats a bot did not take. They send through send.py, which knows
    # these chats (social.deliver), so they work here exactly as on WhatsApp, inside 24 hours. Pictures, files and templates are not available on these channels.
    from prism_wa import ingest as _ingest, social_ice_breakers
    ready = social_ice_breakers.answer_for(cur, tenant_id, channel, account, c.get("payload_id") or "")
    if ready and _ice_breaker_reply(cur, tenant_id, contact_id, conversation_id, ready, when, mid or ""):
        return                                                                    # a tapped ice breaker with a ready answer: sent, and no bot answers over it
    if not _ingest._bots_answer(cur, tenant_id, contact_id, conversation_id, c, when):
        inbox.maybe_auto_reply(cur, tenant_id, contact_id, conversation_id, when, wamid=mid or "")


def _ice_breaker_reply(cur, tenant_id, contact_id, conversation_id, text: str, when, mid: str) -> bool:
    """Send the ready answer of a tapped ice breaker, unless a person has the chat. -> True when it was sent."""
    from prism_wa import send
    cur.execute("select status, bot_paused from conversations where id = %s", (conversation_id,))
    row = cur.fetchone()
    if row and (row[0] in inbox.OWNED or row[0] == "requesting" or row[1]):
        return False
    try:
        send.enqueue_text(cur, tenant_id, contact_id=contact_id, text=text, sender="autoreply", now=when, idem_key="ice:%s" % mid)
    except send.SendRefused:
        return False
    return True


EVENT_HANDLERS = {KIND: on_message}
