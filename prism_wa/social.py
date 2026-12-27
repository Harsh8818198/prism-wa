"""Instagram and Facebook Messenger as channels of the shared Inbox (docs/WHATSAPP_COMPETITOR_GAP.md G1 and G8).

    connect     sign in with Facebook (the same Meta app as the ads sign-in), pick a Page; the Page's Messenger chat and the Instagram professional
                account linked to it (if any) become connected accounts, the Page is subscribed to this app's webhook, and the Page token is kept encrypted
    status      the accounts a workspace has connected
    disconnect  forget one, and stop Meta sending its messages here
    send_text   a reply typed by a person, sent through the Page; only inside the 24 hours after the customer's last message (Meta's rule)

Arriving messages are social_events.py. Flows, the AI agent and the welcome messages stay WhatsApp-only: a person answers these chats.
Needs Meta's approval of pages_messaging and instagram_manage_messages (Advanced Access) before it works for anyone but the app's own testers; the code
is tested against a fake Graph server only.
"""
from __future__ import annotations

import json
import logging
import re
import secrets
from datetime import timedelta
from typing import Optional
from urllib.parse import urlencode

from psycopg2.extras import Json

from prism_wa import ads_connect, inbox, plans
from prism_wa.graph import Graph, GraphError
from prism_wa.jobs import utcnow
from prism_wa.vault import Vault

log = logging.getLogger("prism_wa.social")

KINDS = ("instagram", "messenger")
LABEL = {"messenger": "Messenger", "instagram": "Instagram"}
SCOPES = ("pages_show_list", "pages_messaging", "pages_manage_metadata", "pages_read_engagement", "instagram_basic", "instagram_manage_messages",
          "business_management")
SUBSCRIBE = "messages,messaging_postbacks,message_echoes"
WINDOW = timedelta(hours=24)
LIFE = ads_connect.LIFE

GRAPH: Optional[Graph] = None
VAULT: Optional[Vault] = None


def configure(*, graph: Optional[Graph] = None, vault: Optional[Vault] = None) -> None:
    global GRAPH, VAULT
    GRAPH, VAULT = graph, vault


class SocialError(Exception):
    def __init__(self, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.reason = reason


def _need_tools():
    if GRAPH is None or VAULT is None:
        raise SocialError("not_set_up", "Instagram and Messenger are not switched on for this server yet.")
    return GRAPH, VAULT


# ── accounts ────────────────────────────────────────────────────────────────

def accounts(cur, tenant_id) -> list:
    cur.execute("select id, kind, external_id, page_id, name, username, status, last_error, connected_at from social_accounts where tenant_id = %s order by kind, name",
                (tenant_id,))
    return [dict(zip(("id", "kind", "external_id", "page_id", "name", "username", "status", "last_error", "connected_at"), r)) for r in cur.fetchall()]


def _account_for(cur, tenant_id, kind: str, external_id) -> Optional[dict]:
    cur.execute("select id, page_id, token_enc, token_ver, external_id from social_accounts where tenant_id = %s and kind = %s"
                + (" and external_id = %s" if external_id else "") + " order by connected_at limit 1",
                (tenant_id, kind, external_id) if external_id else (tenant_id, kind))
    row = cur.fetchone()
    return dict(zip(("id", "page_id", "token_enc", "token_ver", "external_id"), row)) if row else None


def disconnect(cur, tenant_id, account_id) -> None:
    graph, vault = _need_tools()
    cur.execute("select kind, external_id, page_id, token_enc from social_accounts where id = %s and tenant_id = %s", (account_id, tenant_id))
    row = cur.fetchone()
    if row is None:
        raise SocialError("unknown_account", "that account is not connected to this workspace")
    kind, external_id, page_id, blob = row
    cur.execute("delete from social_accounts where id = %s", (account_id,))
    cur.execute("select count(*) from social_accounts where page_id = %s", (page_id,))
    if cur.fetchone()[0] == 0:                                                # the Page's other account (Messenger or Instagram) is gone too: stop Meta sending
        try:
            graph._call("DELETE", "%s/subscribed_apps" % page_id, token=vault.decrypt(bytes(blob), context="social:%s:%s" % (kind, external_id)))
        except Exception:                                                     # noqa: BLE001 (the token may be dead already; the account is gone from here either way)
            log.info("could not unsubscribe page %s", page_id)


# ── connecting ──────────────────────────────────────────────────────────────

def start(cur, tenant_id, *, app_id: str, redirect_uri: str) -> dict:
    plans.require(cur, tenant_id, "multi_agent", "Instagram and Messenger")
    if not app_id:
        raise SocialError("not_set_up", "Signing in with Facebook is not set up on this server yet (the Meta app id is missing).")
    if not redirect_uri.startswith("https://"):
        raise SocialError("not_set_up", "Signing in with Facebook needs a secure redirect address.")
    state = "%s.%s" % (tenant_id, secrets.token_urlsafe(24))
    cur.execute("delete from ad_connect_states where tenant_id = %s and (expires_at < now() or status in ('done', 'failed'))", (tenant_id,))
    cur.execute("insert into ad_connect_states (state, tenant_id, redirect_uri) values (%s, %s, %s)", (state, tenant_id, redirect_uri))
    return {"state": state, "url": "%s?%s" % (ads_connect.DIALOG, urlencode({"client_id": app_id, "redirect_uri": redirect_uri, "state": state,
                                                                           "scope": ",".join(SCOPES), "response_type": "code"}))}


def _state(cur, tenant_id, state: str, *, lock: bool = False) -> dict:
    cur.execute("select state, redirect_uri, status, token_enc, options, error, expires_at from ad_connect_states where state = %s and tenant_id = %s"
                + (" for update" if lock else ""), (state, tenant_id))
    row = cur.fetchone()
    if row is None:
        raise SocialError("unknown_state", "that sign-in was not started here, or it was already used")
    d = dict(zip(("state", "redirect_uri", "status", "token_enc", "options", "error", "expires_at"), row))
    if d["expires_at"] < utcnow():
        raise SocialError("expired", "that sign-in took too long. Start it again.")
    return d


def finish(cur, tenant_id, *, state: str, code: str, app_id: str, app_secret: str) -> dict:
    """Meta sent the person back with a code. Trade it for a token, list their Pages (with each Page's own token and linked Instagram account) and keep it all
    encrypted until they choose. -> {"status": "ready" | "failed"}."""
    graph, vault = _need_tools()
    st = _state(cur, tenant_id, state, lock=True)
    if st["status"] != "waiting":
        raise SocialError("wrong_state", "that sign-in was already finished")
    try:
        short = graph._call("GET", "oauth/access_token", query={"client_id": app_id, "client_secret": app_secret, "redirect_uri": st["redirect_uri"], "code": code})
        long_ = graph._call("GET", "oauth/access_token", query={"grant_type": "fb_exchange_token", "client_id": app_id, "client_secret": app_secret,
                                                                 "fb_exchange_token": short["access_token"]})
        token = long_.get("access_token") or short["access_token"]
        me = graph._call("GET", "me", token=token, query={"fields": "name"})
        pages = graph._call("GET", "me/accounts", token=token,
                            query={"fields": "id,name,access_token,instagram_business_account{id,username,name}", "limit": 50}).get("data") or []
    except (GraphError, KeyError) as exc:
        message = "Meta did not let this sign-in through: %s" % (getattr(exc, "details", "") or getattr(exc, "message", "") or exc)
        cur.execute("update ad_connect_states set status = 'failed', error = %s where state = %s", (message[:300], state))
        return {"status": "failed", "error": message}
    tokens, shown = {}, []
    for p in pages:
        if not (p.get("id") and p.get("access_token")):
            continue
        tokens[str(p["id"])] = p["access_token"]
        ig = p.get("instagram_business_account") or {}
        shown.append({"page_id": str(p["id"]), "name": p.get("name") or "",
                      "instagram": {"id": str(ig["id"]), "username": ig.get("username") or ig.get("name") or ""} if ig.get("id") else None})
    blob, ver = vault.encrypt(json.dumps(tokens), context="connect:" + state[:36])
    cur.execute("update ad_connect_states set status = 'ready', token_enc = %s, key_ver = %s, options = %s where state = %s",
                (blob, ver, Json({"user": me.get("name") or "", "pages": shown, "for": "social"}), state))
    return {"status": "ready"}


def status(cur, tenant_id, state: str) -> dict:
    st = _state(cur, tenant_id, state)
    return {"status": st["status"], "error": st["error"], "options": st["options"] if st["status"] == "ready" else None}


def choose(cur, tenant_id, *, state: str, page_id: str, messenger: bool = True, instagram: bool = True) -> list:
    """The person picked a Page. -> the accounts now connected. Subscribes the Page to this app's webhook first, so a refusal from Meta connects nothing."""
    graph, vault = _need_tools()
    st = _state(cur, tenant_id, state, lock=True)
    if st["status"] != "ready":
        raise SocialError("wrong_state", "that sign-in is not ready to choose from")
    page = next((p for p in (st["options"] or {}).get("pages") or [] if p["page_id"] == str(page_id)), None)
    if page is None:
        raise SocialError("bad_choice", "choose one of the Pages Meta showed you")
    if not (messenger or (instagram and page.get("instagram"))):
        raise SocialError("nothing_chosen", "choose Messenger, or Instagram if this Page has an Instagram account linked")
    token = json.loads(vault.decrypt(bytes(st["token_enc"]), context="connect:" + state[:36]))[page["page_id"]]
    try:
        graph._call("POST", "%s/subscribed_apps" % page["page_id"], token=token, body={"subscribed_fields": SUBSCRIBE})
    except GraphError as exc:
        raise SocialError("subscribe_failed", "Meta would not let this app receive that Page's messages: %s" % (exc.details or exc.message)) from exc
    wanted = []
    if messenger:
        wanted.append(("messenger", page["page_id"], page["name"], ""))
    if instagram and page.get("instagram"):
        wanted.append(("instagram", page["instagram"]["id"], page["name"], page["instagram"]["username"]))
    for kind, external_id, name, username in wanted:
        blob, ver = vault.encrypt(token, context="social:%s:%s" % (kind, external_id))
        cur.execute("select tenant_id from social_accounts where kind = %s and external_id = %s", (kind, external_id))
        owner = cur.fetchone()
        if owner and str(owner[0]) != str(tenant_id):
            raise SocialError("taken", "that %s account is already connected to another Prism workspace" % LABEL[kind])
        cur.execute("insert into social_accounts (tenant_id, kind, external_id, page_id, name, username, token_enc, token_ver)"
                    " values (%s, %s, %s, %s, %s, %s, %s, %s) on conflict (kind, external_id) do update set"
                    " page_id = excluded.page_id, name = excluded.name, username = excluded.username, token_enc = excluded.token_enc,"
                    " token_ver = excluded.token_ver, status = 'active', last_error = null", (tenant_id, kind, external_id, page["page_id"], name, username, blob, ver))
    cur.execute("update ad_connect_states set status = 'done', token_enc = null where state = %s", (state,))
    return accounts(cur, tenant_id)


# ── names ───────────────────────────────────────────────────────────────────

def name_the_contact(cur, tenant_id, contact_id, channel: str, account_external_id: str, scoped_id: str) -> None:
    """Give a new contact the name (and Instagram handle) Meta will tell us. Best effort: a missing permission or a dead token leaves "Instagram user"."""
    if GRAPH is None or VAULT is None:
        return
    acct = _account_for(cur, tenant_id, channel, account_external_id)
    if acct is None:
        return
    cur.execute("savepoint social_name")
    try:
        token = VAULT.decrypt(bytes(acct["token_enc"]), context="social:%s:%s" % (channel, acct["external_id"]))
        info = GRAPH._call("GET", scoped_id, token=token, query={"fields": "name,username" if channel == "instagram" else "name"})
        name = (info.get("name") or info.get("username") or "").strip()[:120]
        handle = (info.get("username") or "").strip()[:60]
        if name or handle:
            cur.execute("update contacts set name = case when %s <> '' then %s else name end, wa_username = nullif(%s, '') where id = %s",
                        (name, name, handle, contact_id))
    except Exception:                                                         # noqa: BLE001
        log.info("could not look up a %s user's name", channel)
        cur.execute("rollback to savepoint social_name")
    cur.execute("release savepoint social_name")


# ── sending ─────────────────────────────────────────────────────────────────

def send_text(cur, tenant_id, agent: dict, conversation_id, text: str, *, client_ref: str = "") -> dict:
    """A reply typed by a person into an Instagram or Messenger chat. Same answer shape as a WhatsApp reply: {"queued": ..., "message_id": ...}."""
    graph, vault = _need_tools()
    text = (text or "").strip()
    if not text:
        raise SocialError("empty", "type a message first")
    if len(text) > 1000:
        raise SocialError("too_long", "Instagram and Messenger take up to 1000 characters in one message")
    cur.execute("select v.contact_id, v.channel, v.last_inbound_at, v.external_thread_id from conversations v where v.id = %s and v.tenant_id = %s",
                (conversation_id, tenant_id))
    row = cur.fetchone()
    if row is None:
        raise SocialError("unknown_conversation", "that chat is not in this workspace")
    contact_id, channel, last_in, account_ext = row
    if channel not in KINDS:
        raise SocialError("not_social", "that chat is not an Instagram or Messenger chat")
    now = utcnow()
    key = ("ui:%s" % client_ref) if client_ref else None                        # a retry of the same reply must not send it twice
    if key:
        cur.execute("select id from messages where tenant_id = %s and conversation_id = %s and message_hash = %s", (tenant_id, conversation_id, key))
        again = cur.fetchone()
        if again:
            return {"queued": False, "sent": True, "message_id": str(again[0])}
    if last_in is None or now - last_in >= WINDOW:
        raise SocialError("window_closed", "%s only lets you reply within 24 hours of the customer's last message. This chat's 24 hours are over; "
                                           "when they write again you can reply." % LABEL[channel])
    cur.execute("select value from contact_identities where tenant_id = %s and contact_id = %s and kind = %s", (tenant_id, contact_id, channel))
    ident = cur.fetchone()
    acct = _account_for(cur, tenant_id, channel, account_ext)
    if ident is None or acct is None:
        raise SocialError("not_connected", "this %s account is not connected any more. Connect it again in Settings, Channels." % LABEL[channel])
    token = vault.decrypt(bytes(acct["token_enc"]), context="social:%s:%s" % (channel, acct["external_id"]))
    try:
        sent = graph._call("POST", "%s/messages" % acct["page_id"], token=token,
                           body={"recipient": {"id": ident[0]}, "messaging_type": "RESPONSE", "message": {"text": text}})
    except GraphError as exc:
        if exc.code == 190:                                                   # the token was revoked or expired
            cur.execute("update social_accounts set status = 'needs_attention', last_error = %s where id = %s", ("Meta says the sign-in has expired", acct["id"]))
            raise SocialError("token_expired", "Meta says this account's sign-in has expired. Connect it again in Settings, Channels.") from exc
        if exc.code == 10 or exc.subcode in (2018278, 2534022):
            raise SocialError("window_closed", "%s only lets you reply within 24 hours of the customer's last message." % LABEL[channel]) from exc
        raise SocialError("meta_refused", "%s refused the message: %s" % (LABEL[channel], exc.details or exc.message)) from exc
    mid = str(sent.get("message_id") or "") or None
    cur.execute("insert into messages (tenant_id, conversation_id, direction, sender, text, channel, wamid, msg_type, status, message_hash, created_at)"
                " values (%s, %s, 'out', 'agent', %s, %s, %s, 'text', 'sent', %s, %s) on conflict (tenant_id, wamid) where wamid is not null do nothing returning id",
                (tenant_id, conversation_id, text, channel, mid, key, now))
    stored = cur.fetchone()
    cur.execute("update conversations set last_active_at = %s, message_count = message_count + 1 where id = %s", (now, conversation_id))
    inbox.intervene(cur, tenant_id, conversation_id, agent["id"], now=now)    # replying is taking the chat, as on WhatsApp
    return {"queued": False, "sent": True, "message_id": str(stored[0]) if stored else None}
