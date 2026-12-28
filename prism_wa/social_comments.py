"""Comment to DM: someone comments on a post, reel or ad of an Instagram account or a Facebook Page, and Prism answers them privately, and in public if asked.

This is what Instagram sellers use most ("comment PRICE and we send you the price"). Meta's rules, read 28-Dec-2026:
  * A "private reply" is ONE message to the person who commented, sent through the Page (`POST /<PAGE_ID>/messages` with `recipient.comment_id`), within 7 days of the
    comment (for a live video, only while it is live). It needs Advanced Access and the Human Agent feature. When the person answers, the normal 24-hour chat begins and
    the flows, the AI agent and the team's Inbox take over (social_events.py).
  * A public answer is `POST /<COMMENT_ID>/replies` on Instagram (instagram_manage_comments) and `POST /<COMMENT_ID>/comments` on a Facebook Page (pages_manage_engagement).
  * The comment arrives as an `instagram` webhook with field `comments` (or `live_comments`), or a `page` webhook with field `feed` (item comment, verb add).

A rule says which comments (every one, or ones containing certain words and none of some others), what to send privately, what to say in public (one of up to five
sentences, chosen at random so the account does not post the same line fifty times), and at most how many an hour. A comment is handled once (the log is unique per comment);
a person gets one private message per post unless the rule says otherwise; the account's own comments and replies to other comments are ignored.
"""
from __future__ import annotations

import logging
import random
import re
from typing import Optional

from prism_wa import plans, social
from prism_wa.events import Event, _dict, _list, _str, _when
from prism_wa.graph import GraphError
from prism_wa.jobs import utcnow

log = logging.getLogger("prism_wa.social_comments")

KIND = "social_comment"
FEATURE = "flows"                                        # comes with the chatbot add-on, like the flows it feeds
MAX_RULES = 30
MAX_KEYWORDS = 30
MAX_REPLIES = 5
LABEL = {"instagram": "Instagram", "messenger": "Facebook"}


class CommentError(Exception):
    def __init__(self, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.reason = reason


# ── reading Meta's comment webhooks ──────────────────────────────────────────

def parse_change(obj: str, account: str, change: dict, entry_time) -> Optional[Event]:
    """One `changes` item of a webhook entry -> an Event for a new top-level comment, else None."""
    change = _dict(change)
    field, value = _str(change.get("field")), _dict(change.get("value"))
    if obj == "instagram" and field in ("comments", "live_comments"):
        channel, who = "instagram", _dict(value.get("from"))
        comment_id, text = _str(value.get("id")), _str(value.get("text"))
        post = _str(_dict(value.get("media")).get("id"))
        name, parent = _str(who.get("username")), _str(value.get("parent_id"))
        sender = _str(who.get("id"))
        if parent:
            return None                                                  # an answer under someone's comment
    elif obj == "page" and field == "feed" and _str(value.get("item")) == "comment" and _str(value.get("verb")) == "add":
        channel, who = "messenger", _dict(value.get("from"))
        comment_id, text = _str(value.get("comment_id")), _str(value.get("message"))
        post, parent = _str(value.get("post_id")), _str(value.get("parent_id"))
        name, sender = _str(who.get("name")), _str(who.get("id"))
        if parent and parent != post:
            return None                                                  # an answer under someone's comment
    else:
        return None
    if not (comment_id and account) or sender == account:
        return None                                                      # the account's own comments are not customers
    return Event(kind=KIND, dedupe_key="comment:%s:%s" % (channel, comment_id), waba_id="", phone_number_id="", occurred_at=_when(value.get("created_time")) or _when(entry_time),
                 raw={"object": obj, "entry_id": account, "change": {"field": field, "value": value}}, wamid=comment_id, msg_type="comment", text=text, reply_to=post,
                 profile_name=name, username=name if channel == "instagram" else "", channel=channel, account_id=account, sender_id=sender)


# ── the rules ────────────────────────────────────────────────────────────────

def _words(values, what: str, limit: int = MAX_KEYWORDS) -> list:
    out = []
    for v in values or []:
        t = " ".join(str(v).split())[:60].lower()
        if t and t not in out:
            out.append(t)
    if len(out) > limit:
        raise CommentError("too_many", "%s: up to %d" % (what, limit))
    return out


def check_rule(d: dict) -> dict:
    """Clean and check a rule the app sent. Raises CommentError in words."""
    name = " ".join(str(d.get("name") or "").split())
    if not 1 <= len(name) <= 80:
        raise CommentError("bad_name", "give the rule a name of up to 80 characters")
    channel = d.get("channel")
    if channel not in social.KINDS:
        raise CommentError("bad_channel", "choose Instagram or Facebook")
    mode = d.get("match_mode") or "keywords"
    if mode not in ("any", "keywords"):
        raise CommentError("bad_mode", "a rule answers every comment, or comments with certain words")
    keywords = _words(d.get("keywords"), "words to look for")
    if mode == "keywords" and not keywords:
        raise CommentError("no_words", "write the words a comment must contain, or choose every comment")
    dm = (d.get("dm_text") or "").strip()
    replies = [" ".join(str(r).split()) for r in (d.get("reply_texts") or []) if str(r).strip()]
    if len(replies) > MAX_REPLIES or any(len(r) > 300 for r in replies):
        raise CommentError("bad_replies", "up to %d public answers, each up to 300 characters" % MAX_REPLIES)
    if not dm and not replies:
        raise CommentError("nothing_to_send", "write the private message, a public answer, or both")
    if len(dm) > 1000:
        raise CommentError("bad_dm", "the private message is up to 1,000 characters")
    try:
        per_hour = 100 if d.get("max_per_hour") is None else int(d["max_per_hour"])
    except (TypeError, ValueError):
        per_hour = 0
    if not 1 <= per_hour <= 750:
        raise CommentError("bad_limit", "between 1 and 750 an hour (Meta allows 750 private replies an hour)")
    return {"name": name, "channel": channel, "match_mode": mode, "keywords": keywords, "exclude_words": _words(d.get("exclude_words"), "words to leave out"), "dm_text": dm,
            "reply_texts": replies, "once_per_post": d.get("once_per_post") is not False, "max_per_hour": per_hour, "enabled": d.get("enabled") is not False,
            "account_id": d.get("account_id") or None}


def matches(rule: dict, text: str) -> bool:
    low = (text or "").lower()
    if any(w and w in low for w in rule.get("exclude_words") or []):
        return False
    if rule.get("match_mode") == "any":
        return True
    return any(w and w in low for w in rule.get("keywords") or [])


COLS = ("id", "name", "enabled", "channel", "account_id", "match_mode", "keywords", "exclude_words", "dm_text", "reply_texts", "once_per_post", "max_per_hour", "created_at")


def list_rules(cur, tenant_id) -> list:
    cur.execute("select " + ", ".join(COLS) + " from comment_rules where tenant_id = %s order by created_at", (tenant_id,))
    return [dict(zip(COLS, r)) for r in cur.fetchall()]


def save_rule(cur, tenant_id, d: dict, rule_id=None) -> dict:
    plans.require(cur, tenant_id, FEATURE, "Comment to DM")
    rule = check_rule(d)
    if rule["account_id"]:
        cur.execute("select kind from social_accounts where id = %s and tenant_id = %s", (rule["account_id"], tenant_id))
        row = cur.fetchone()
        if row is None or row[0] != rule["channel"]:
            raise CommentError("bad_account", "that account is not connected here, or is not a %s account" % LABEL[rule["channel"]])
    if rule_id:
        cur.execute("update comment_rules set name = %s, enabled = %s, channel = %s, account_id = %s, match_mode = %s, keywords = %s, exclude_words = %s, dm_text = %s,"
                    " reply_texts = %s, once_per_post = %s, max_per_hour = %s, updated_at = now() where id = %s and tenant_id = %s returning id",
                    (rule["name"], rule["enabled"], rule["channel"], rule["account_id"], rule["match_mode"], rule["keywords"], rule["exclude_words"], rule["dm_text"],
                     rule["reply_texts"], rule["once_per_post"], rule["max_per_hour"], rule_id, tenant_id))
        if cur.fetchone() is None:
            raise CommentError("unknown_rule", "that rule is not in this workspace")
        new_id = rule_id
    else:
        cur.execute("select count(*) from comment_rules where tenant_id = %s", (tenant_id,))
        if cur.fetchone()[0] >= MAX_RULES:
            raise CommentError("too_many", "up to %d rules" % MAX_RULES)
        cur.execute("insert into comment_rules (tenant_id, name, enabled, channel, account_id, match_mode, keywords, exclude_words, dm_text, reply_texts, once_per_post, max_per_hour)"
                    " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning id",
                    (tenant_id, rule["name"], rule["enabled"], rule["channel"], rule["account_id"], rule["match_mode"], rule["keywords"], rule["exclude_words"], rule["dm_text"],
                     rule["reply_texts"], rule["once_per_post"], rule["max_per_hour"]))
        new_id = cur.fetchone()[0]
    return next(r for r in list_rules(cur, tenant_id) if str(r["id"]) == str(new_id))


def delete_rule(cur, tenant_id, rule_id) -> None:
    cur.execute("delete from comment_rules where id = %s and tenant_id = %s returning id", (rule_id, tenant_id))
    if cur.fetchone() is None:
        raise CommentError("unknown_rule", "that rule is not in this workspace")


def set_enabled(cur, tenant_id, rule_id, enabled: bool) -> None:
    cur.execute("update comment_rules set enabled = %s, updated_at = now() where id = %s and tenant_id = %s returning id", (bool(enabled), rule_id, tenant_id))
    if cur.fetchone() is None:
        raise CommentError("unknown_rule", "that rule is not in this workspace")


def log_rows(cur, tenant_id, limit: int = 50) -> list:
    cur.execute("select l.at, l.channel, l.commenter_name, l.text, l.status, l.reason, r.name from comment_log l left join comment_rules r on r.id = l.rule_id"
                " where l.tenant_id = %s order by l.at desc limit %s", (tenant_id, min(int(limit or 50), 200)))
    return [dict(zip(("at", "channel", "commenter", "text", "status", "reason", "rule"), r)) for r in cur.fetchall()]


# ── doing it ─────────────────────────────────────────────────────────────────

def _fill(text: str, name: str) -> str:
    first = (name or "").split(" ")[0] if name else ""
    return re.sub(r"\{\{\s*(first_name|name|username)\s*\}\}", lambda m: first or name or "there", text)


def _record(cur, tenant_id, rule_id, c: dict, status: str, reason: str = "") -> None:
    cur.execute("insert into comment_log (tenant_id, rule_id, channel, account_ext, comment_id, post_id, commenter_id, commenter_name, text, status, reason)"
                " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) on conflict (tenant_id, comment_id) do nothing",
                (tenant_id, rule_id, c["channel"], c["account_id"], c["wamid"], c.get("reply_to") or "", c.get("sender_id") or "", (c.get("profile_name") or "")[:120],
                 (c.get("text") or "")[:500], status, reason[:300]))


def _account(cur, tenant_id, channel: str, external_id: str) -> Optional[dict]:
    cur.execute("select id, page_id, token_enc, external_id from social_accounts where tenant_id = %s and kind = %s and external_id = %s", (tenant_id, channel, external_id))
    row = cur.fetchone()
    return dict(zip(("id", "page_id", "token_enc", "external_id"), row)) if row else None


def on_comment(cur, tenant_id, event: dict) -> None:
    """The ingest job for a comment: find the first enabled rule that fits, and do what it says once."""
    c = event["canonical"]
    cur.execute("select 1 from comment_log where tenant_id = %s and comment_id = %s", (tenant_id, c["wamid"]))
    if cur.fetchone():
        return
    if not plans.has(plans.plan_of(cur, tenant_id), FEATURE):
        return
    acct = _account(cur, tenant_id, c["channel"], c["account_id"])
    if acct is None:
        return
    rule = next((r for r in list_rules(cur, tenant_id) if r["enabled"] and r["channel"] == c["channel"] and (r["account_id"] is None or r["account_id"] == acct["id"])
                 and matches(r, c.get("text") or "")), None)
    if rule is None:
        return                                                         # most comments are nobody's business: not even logged
    if rule["once_per_post"] and rule["dm_text"] and c.get("sender_id"):
        cur.execute("select 1 from comment_log where tenant_id = %s and channel = %s and commenter_id = %s and post_id = %s and status = 'sent'",
                    (tenant_id, c["channel"], c["sender_id"], c.get("reply_to") or ""))
        if cur.fetchone():
            _record(cur, tenant_id, rule["id"], c, "skipped", "this person already got a message for this post")
            return
    cur.execute("select count(*) from comment_log where tenant_id = %s and rule_id = %s and status in ('sent', 'replied') and at > now() - interval '1 hour'", (tenant_id, rule["id"]))
    if cur.fetchone()[0] >= rule["max_per_hour"]:
        _record(cur, tenant_id, rule["id"], c, "skipped", "the hourly limit of this rule was reached")
        return
    name = c.get("profile_name") or c.get("username") or ""
    notes, dm_ok, public_ok = [], False, False
    if rule["dm_text"]:
        try:
            social.private_reply(cur, tenant_id, c["channel"], acct, c["wamid"], _fill(rule["dm_text"], name))
            dm_ok = True
        except social.SocialError as exc:
            notes.append("private message: %s" % exc)
    if rule["reply_texts"]:
        try:
            social.public_reply(cur, tenant_id, acct, c["channel"], c["wamid"], _fill(random.choice(rule["reply_texts"]), name))
            public_ok = True
        except social.SocialError as exc:
            notes.append("public answer: %s" % exc)
    _record(cur, tenant_id, rule["id"], c, "sent" if dm_ok else "replied" if public_ok else "failed", "; ".join(notes))
