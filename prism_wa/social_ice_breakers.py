"""Ice breakers on Instagram and Messenger (docs.developers.facebook.com, "Ice breakers", read 28-Dec-2026): up to four questions shown above the message box of a new chat.

A person taps one; Meta sends a `postback` (the question as its title, our payload) and the tapped question shows in the chat as the customer's message. What happens next is the
owner's choice, per question: a READY ANSWER that is sent at once, or nothing set, and then the chat goes to the flows and the AI agent like any message.

    save(cur, tenant, account, items)   check, send to Meta (the default locale is required), and keep what Meta accepted
    clear(cur, tenant, account)         take them off Meta and forget them
    answer_for(cur, tenant, channel, account_external_id, payload)   the ready answer for a tapped payload, or None

The Instagram call is `POST /me/messenger_profile?platform=instagram` with the Page's token (the Facebook sign-in route); Messenger's is the same without `platform`.
Needs the Page token's `pages_messaging` permission. NOT RUN AGAINST META LIVE: tested against a fake Graph server."""
from __future__ import annotations

import re
import uuid
from typing import Optional

from psycopg2.extras import Json

from prism_wa import social
from prism_wa.graph import GraphError
from prism_wa.jobs import utcnow

MAX_QUESTIONS = 4
MAX_QUESTION = 80
MAX_REPLY = 1000
PREFIX = "ib:"
ID = re.compile(r"^[0-9a-f]{8}$")


class IceBreakerError(Exception):
    def __init__(self, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.reason = reason


def _account(cur, tenant_id, account_id) -> dict:
    cur.execute("select id, kind, external_id, page_id, token_enc, ice_breakers, ice_breakers_synced_at from social_accounts where id = %s and tenant_id = %s", (account_id, tenant_id))
    row = cur.fetchone()
    if row is None:
        raise IceBreakerError("unknown_account", "that Instagram or Facebook account is not connected to this workspace")
    return dict(zip(("id", "kind", "external_id", "page_id", "token_enc", "ice_breakers", "synced_at"), row))


def get(cur, tenant_id, account_id) -> dict:
    a = _account(cur, tenant_id, account_id)
    return {"account_id": str(a["id"]), "channel": a["kind"], "items": list(a["ice_breakers"] or []), "synced_at": a["synced_at"], "max_questions": MAX_QUESTIONS,
            "max_question": MAX_QUESTION}


def clean(items) -> list:
    """The questions checked and given ids. A question that was already there keeps its id (so a tap on an old chat still finds its answer)."""
    if not isinstance(items, list):
        raise IceBreakerError("bad_items", "send a list of questions")
    out, seen = [], set()
    for it in items:
        it = it if isinstance(it, dict) else {"question": it}
        question = re.sub(r"\s+", " ", str(it.get("question") or "")).strip()
        if not question:
            continue
        if len(question) > MAX_QUESTION:
            raise IceBreakerError("too_long", "a question is at most %d characters: \"%s…\"" % (MAX_QUESTION, question[:30]))
        if question.lower() in seen:
            raise IceBreakerError("duplicate", "two questions are the same: \"%s\"" % question)
        seen.add(question.lower())
        reply = str(it.get("reply") or "").strip()
        if len(reply) > MAX_REPLY:
            raise IceBreakerError("too_long", "a ready answer is at most %d characters" % MAX_REPLY)
        ident = str(it.get("id") or "")
        out.append({"id": ident if ID.match(ident) else uuid.uuid4().hex[:8], "question": question, "reply": reply})
    if len(out) > MAX_QUESTIONS:
        raise IceBreakerError("too_many", "Instagram and Messenger show at most %d questions" % MAX_QUESTIONS)
    return out


def _profile(a: dict, body: dict, method: str = "POST") -> None:
    graph = social.GRAPH
    if graph is None:
        raise IceBreakerError("not_set_up", "Instagram and Messenger are not switched on for this server yet.")
    token = social._page_token(a, a["kind"])
    query = {"platform": "instagram"} if a["kind"] == "instagram" else None
    if a["kind"] == "instagram":
        body = {"platform": "instagram", **body}
    try:
        graph._call(method, "me/messenger_profile", token=token, body=body, query=query)
    except GraphError as exc:
        raise IceBreakerError("meta_refused", "Meta refused the questions: %s" % (exc.details or exc.message)) from exc


def save(cur, tenant_id, account_id, items) -> dict:
    a = _account(cur, tenant_id, account_id)
    items = clean(items)
    if not items:
        return clear(cur, tenant_id, account_id)
    _profile(a, {"ice_breakers": [{"call_to_actions": [{"question": i["question"], "payload": PREFIX + i["id"]} for i in items], "locale": "default"}]})
    cur.execute("update social_accounts set ice_breakers = %s, ice_breakers_synced_at = %s where id = %s", (Json(items), utcnow(), account_id))
    return get(cur, tenant_id, account_id)


def clear(cur, tenant_id, account_id) -> dict:
    a = _account(cur, tenant_id, account_id)
    if a["ice_breakers"]:
        _profile(a, {"fields": ["ice_breakers"]}, method="DELETE")
    cur.execute("update social_accounts set ice_breakers = '[]'::jsonb, ice_breakers_synced_at = null where id = %s", (account_id,))
    return get(cur, tenant_id, account_id)


def answer_for(cur, tenant_id, channel: str, account_external_id: str, payload: str) -> Optional[str]:
    """The ready answer for a tapped ice breaker, or None (no such question, or no answer was written for it)."""
    if (payload or "").startswith("pm:"):                                           # a tap on the persistent menu has its own ready answers
        from prism_wa import social_menu
        return social_menu.answer_for(cur, tenant_id, channel, account_external_id, payload)
    if not (payload or "").startswith(PREFIX):
        return None
    cur.execute("select ice_breakers from social_accounts where tenant_id = %s and kind = %s and external_id = %s", (tenant_id, channel, account_external_id))
    row = cur.fetchone()
    for it in (row[0] if row else None) or []:
        if PREFIX + it.get("id", "") == payload:
            return (it.get("reply") or "").strip() or None
    return None
