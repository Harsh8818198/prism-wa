"""The AI voice agent on WhatsApp calls — what is stored and decided here; the sound is in voice/ and the process that carries calls is voice_worker.py.

An opt-in add-on (plans.ADDONS["voice_agent"]): nothing answers a call unless the workspace bought it AND switched it on. When it is on, an inbound call that nobody has
picked up is taken by the voice worker: it answers WhatsApp's offer, greets, and holds the conversation with the same published AI agent that answers the chats (same
knowledge, same hand-over rules), speaking in the caller's language. Minutes are counted from `calls.ai_seconds` against the add-on's allowance (and the owner's own cap).

    mode 'first'   the AI agent picks up as soon as the call rings
    mode 'backup'  a person gets `answer_after_s` seconds first; the AI agent takes what is still ringing

When it ends, the transcript and a two-line summary go on the call, a line goes in the chat, and a hand-over (the AI asked for a person, or the sound never connected) puts the
chat in front of a person like any other request for one. Every minute costs money (speech and language services), so a call is capped in length, a month in minutes, and an
action that CHANGES something (an order, a booking) is never run from a call: a customer's voice is too easy to mishear. Nothing here has run against a live call.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Callable, Optional

from prism_wa import ai_agent, calls, inbox, plans
from prism_wa.jobs import utcnow
from prism_wa.voice.providers import LANGUAGES, VOICES

log = logging.getLogger("prism_wa.voice_agent")

FEATURE = "voice_agent"
HEARTBEAT_KEY = "voice_worker_heartbeat"
STALE_AFTER_SECONDS = 120
CLAIM_WINDOW = 40                      # seconds: WhatsApp gives 30 to 60 to answer, so a call older than this is left to ring out
MODES = ("first", "backup")
DEFAULTS = {"enabled": False, "agent_id": None, "mode": "first", "answer_after_s": 15, "language": "en-IN", "voice": "priya", "greeting": "", "handoff_text": "",
            "max_call_s": 300, "monthly_minutes_cap": None}
VOICE_RULES = ("\n\nThis is a live PHONE CALL, spoken aloud. Answer in one or two short sentences, in plain speech: no lists, no markdown, no links or e-mail addresses read out, "
               "and numbers in words a person would say. If the customer needs a link, a price list or a document, say you will send it on WhatsApp after the call. "
               "If you are not sure you heard them right, ask them to repeat.")


class VoiceError(Exception):
    def __init__(self, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.reason = reason


# ── settings ─────────────────────────────────────────────────────────────────

def get(cur, tenant_id) -> dict:
    cur.execute("select enabled, agent_id, mode, answer_after_s, language, voice, greeting, handoff_text, max_call_s, monthly_minutes_cap from voice_agent_settings where tenant_id = %s", (tenant_id,))
    row = cur.fetchone()
    out = dict(DEFAULTS)
    if row:
        out.update(dict(zip(("enabled", "agent_id", "mode", "answer_after_s", "language", "voice", "greeting", "handoff_text", "max_call_s", "monthly_minutes_cap"), row)))
    return out


def save(cur, tenant_id, patch: dict) -> dict:
    plans.require(cur, tenant_id, FEATURE, "The AI voice agent")
    new = {**get(cur, tenant_id)}
    for key in patch:
        if key not in DEFAULTS:
            raise VoiceError("unknown_setting", "there is no voice agent setting called %s" % key)
    new.update({k: patch[k] for k in patch})
    if not isinstance(new["enabled"], bool):
        raise VoiceError("bad_enabled", "enabled is true or false")
    if new["mode"] not in MODES:
        raise VoiceError("bad_mode", "mode is first or backup")
    if new["language"] not in LANGUAGES:
        raise VoiceError("bad_language", "the greeting language is one of: %s" % ", ".join(LANGUAGES))
    if new["voice"] not in VOICES:
        raise VoiceError("bad_voice", "the voice is one of: %s" % ", ".join(VOICES))
    for key, lo, hi in (("answer_after_s", 0, 25), ("max_call_s", 30, 900)):
        try:
            new[key] = int(new[key])
        except (TypeError, ValueError):
            raise VoiceError("bad_" + key, "%s is a whole number" % key) from None
        if not lo <= new[key] <= hi:
            raise VoiceError("bad_" + key, "%s is between %d and %d" % (key, lo, hi))
    cap = new["monthly_minutes_cap"]
    if cap in ("", None):
        new["monthly_minutes_cap"] = None
    else:
        try:
            new["monthly_minutes_cap"] = int(cap)
        except (TypeError, ValueError):
            raise VoiceError("bad_cap", "the monthly minutes ceiling is a whole number") from None
        if new["monthly_minutes_cap"] < 0:
            raise VoiceError("bad_cap", "the monthly minutes ceiling cannot be negative")
    for key, limit in (("greeting", 400), ("handoff_text", 300)):
        new[key] = str(new[key] or "").strip()
        if len(new[key]) > limit:
            raise VoiceError("too_long", "%s is at most %d characters" % (key, limit))
    if new["agent_id"]:
        cur.execute("select 1 from ai_agents where id = %s and tenant_id = %s", (new["agent_id"], tenant_id))
        if cur.fetchone() is None:
            raise VoiceError("unknown_agent", "that AI agent is not in this workspace")
    else:
        new["agent_id"] = None
    if new["enabled"] and agent_for(cur, tenant_id, new["agent_id"]) is None:
        raise VoiceError("no_agent", "Publish an AI agent first: the voice agent speaks from its knowledge and rules.")
    cur.execute("insert into voice_agent_settings (tenant_id, enabled, agent_id, mode, answer_after_s, language, voice, greeting, handoff_text, max_call_s, monthly_minutes_cap, updated_at)"
                " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now()) on conflict (tenant_id) do update set enabled = excluded.enabled, agent_id = excluded.agent_id,"
                " mode = excluded.mode, answer_after_s = excluded.answer_after_s, language = excluded.language, voice = excluded.voice, greeting = excluded.greeting,"
                " handoff_text = excluded.handoff_text, max_call_s = excluded.max_call_s, monthly_minutes_cap = excluded.monthly_minutes_cap, updated_at = now()",
                (tenant_id, new["enabled"], new["agent_id"], new["mode"], new["answer_after_s"], new["language"], new["voice"], new["greeting"], new["handoff_text"],
                 new["max_call_s"], new["monthly_minutes_cap"]))
    return new


def agent_for(cur, tenant_id, agent_id=None) -> Optional[dict]:
    """The published AI agent that speaks on calls (the one chosen, else the default), with its live copy applied; None when there is none to speak."""
    cols = ", ".join(ai_agent.AGENT_COLS)
    if agent_id:
        cur.execute("select %s from ai_agents where tenant_id = %%s and enabled and id = %%s" % cols, (tenant_id, agent_id))
    else:
        cur.execute("select %s from ai_agents where tenant_id = %%s and enabled and is_default limit 1" % cols, (tenant_id,))
    found = cur.fetchone()
    if found is None:
        return None
    agent = dict(zip(ai_agent.AGENT_COLS, found))
    if agent["live"] is None:
        return None
    agent.update({**ai_agent.EMPTY_CONFIG, **agent["live"]})
    return agent


def default_greeting(agent: dict) -> str:
    business = ((agent.get("profile") or {}).get("business_name") or "").strip()
    return "Hello, thank you for calling%s. How can I help you?" % ((" " + business) if business else "")


# ── minutes ──────────────────────────────────────────────────────────────────

def allowance(cur, tenant_id) -> int:
    """The minutes a month the add-on includes (0 for a workspace that has not bought it). A tier never adds any: see plans.ADDONS."""
    return plans.ADDONS[FEATURE]["limits"]["voice_minutes"] if FEATURE in plans.addons_of(plans.plan_of(cur, tenant_id)) else 0


def usage(cur, tenant_id, *, now: Optional[datetime] = None, settings: Optional[dict] = None) -> dict:
    now = now or utcnow()
    cur.execute("select coalesce(sum(ai_seconds), 0), count(*) from calls where tenant_id = %s and answered_by = 'ai' and started_at >= date_trunc('month', %s::timestamptz)", (tenant_id, now))
    seconds, count = cur.fetchone()
    settings = settings or get(cur, tenant_id)
    included = allowance(cur, tenant_id)
    cap = settings.get("monthly_minutes_cap")
    ceiling = included if cap is None else min(included, cap)
    used = round(int(seconds) / 60.0, 1)
    return {"seconds": int(seconds), "minutes": used, "calls": int(count), "allowance": included, "cap": cap, "ceiling": ceiling,
            "left": None if ceiling is None else max(0.0, round(ceiling - used, 1)), "month": now.strftime("%Y-%m")}


# ── picking up a call ────────────────────────────────────────────────────────

def claim(cur, *, now: Optional[datetime] = None) -> Optional[dict]:
    """Take one ringing inbound call for the AI agent, atomically, or None. Skips a workspace that has run out of minutes or has no published agent to speak."""
    now = now or utcnow()
    cur.execute("select k.id, k.tenant_id, k.conversation_id, k.number_id, k.wa_call_id, k.offer_sdp, k.started_at, s.agent_id, s.mode, s.answer_after_s, s.language, s.voice,"
                " s.greeting, s.handoff_text, s.max_call_s, s.monthly_minutes_cap from calls k join voice_agent_settings s on s.tenant_id = k.tenant_id and s.enabled"
                " where k.direction = 'inbound' and k.status = 'ringing' and k.offer_sdp is not null and k.started_at > %s::timestamptz - %s * interval '1 second'"
                " and k.started_at <= %s::timestamptz - (case when s.mode = 'first' then 0 else s.answer_after_s end) * interval '1 second'"
                " order by k.started_at for update of k skip locked limit 10", (now, CLAIM_WINDOW, now))
    cols = ("id", "tenant_id", "conversation_id", "number_id", "wa_call_id", "offer_sdp", "started_at", "agent_id", "mode", "answer_after_s", "language", "voice", "greeting",
            "handoff_text", "max_call_s", "monthly_minutes_cap")
    for row in cur.fetchall():
        call = dict(zip(cols, row))
        t = call["tenant_id"]
        if not plans.allows(cur, t, FEATURE):
            continue
        left = usage(cur, t, now=now, settings={"monthly_minutes_cap": call["monthly_minutes_cap"]})["left"]
        if left is not None and left <= 0:
            continue
        agent = agent_for(cur, t, call["agent_id"])
        if agent is None:
            continue
        cur.execute("update calls set status = 'answered', answered_at = %s, answered_by = 'ai', offer_sdp = null where id = %s and status = 'ringing' returning id", (now, call["id"]))
        if cur.fetchone() is None:
            continue
        call["agent"] = agent
        call["max_call_s"] = int(min(call["max_call_s"], (left * 60) if left is not None else call["max_call_s"]))
        call["greeting"] = call["greeting"] or default_greeting(agent)
        cur.execute("select v.contact_id from conversations v where v.id = %s", (call["conversation_id"],))
        call["contact_id"] = cur.fetchone()[0]
        return call
    return None


def release(cur, call: dict, why: str) -> None:
    """The AI could not take a call after claiming it (WhatsApp refused the answer): it is over, so say so instead of leaving it 'answered'."""
    cur.execute("update calls set status = 'failed', ended_at = now(), error = %s where id = %s and status = 'answered'", (why[:300], call["id"]))
    try:
        inbox.request_human(cur, call["tenant_id"], call["conversation_id"], "missed call")
    except Exception:                                                                 # noqa: BLE001
        log.info("could not mark a chat as needing a person after a call the voice agent could not take")


def meta_action(connect: Callable, call: dict, body: dict) -> dict:
    """One call to Meta's Calls API for this call (accept with our answer, or terminate)."""
    conn = connect()
    try:
        with conn.cursor() as cur:
            number = calls._number(cur, call["tenant_id"], call["number_id"])
            out = calls._meta_call(cur, call["tenant_id"], number, {"call_id": call["wa_call_id"], **body})
        conn.commit()
        return out
    finally:
        conn.close()


class Brain:
    """The AI agent answering one call. `reply(text, history)` is what voice.session calls (on a thread); it is the chat agent with a phone voice."""

    def __init__(self, connect: Callable, call: dict, *, llm=None):
        self.connect, self.call, self.llm = connect, call, llm
        self._agent = {**call["agent"], "instructions": (call["agent"].get("instructions") or "") + VOICE_RULES}

    def reply(self, text: str, history: list) -> dict:
        t, conv = self.call["tenant_id"], self.call["conversation_id"]
        conn = self.connect()
        try:
            with conn.cursor() as cur:
                contact = ai_agent._contact(cur, self.call["contact_id"])
                out = ai_agent.respond(cur, t, self._agent, text, history, llm=self.llm, contact=contact, conversation_id=conv, allow_changes=False)
                ai_agent.record_usage(cur, t, self._agent["id"], conv, "aux", out.get("tokens") or {})
            conn.commit()
        finally:
            conn.close()
        return {"reply": out["reply"], "handoff": bool(out["handoff"]), "reason": out.get("reason") or ""}


def summarise(llm, transcript: list) -> str:
    """Two short sentences about the call, or '' when no model is set up or it fails (the transcript is kept either way)."""
    if llm is None or not transcript:
        return ""
    text = "\n".join("%s: %s" % ("Customer" if t["who"] == "customer" else "Assistant", t["text"]) for t in transcript)[:6000]
    try:
        raw, _tokens = llm.chat([{"role": "system", "content": "Summarise this phone call between a customer and a business's AI assistant in two short plain sentences, in English: "
                                  "what the customer wanted, and what was agreed or is still open. No preamble."}, {"role": "user", "content": text}], max_tokens=150)
    except Exception:                                                                 # noqa: BLE001
        log.info("could not summarise a call")
        return ""
    return re.sub(r"\s+", " ", raw or "").strip()[:400]


def transcript_text(transcript: list) -> str:
    return "\n".join("%s: %s%s" % ("Customer" if t["who"] == "customer" else "AI agent", t["text"], " (cut off)" if t.get("interrupted") else "") for t in transcript)


def finish(cur, call: dict, result: dict, summary: str = "", *, now: Optional[datetime] = None) -> None:
    """Write what happened. The call's own status and length come from WhatsApp's `terminate` message (calls.on_call_event); this adds the AI's part."""
    now = now or utcnow()
    t, conv = call["tenant_id"], call["conversation_id"]
    seconds = int(result.get("seconds") or 0)
    error = None if result.get("connected") else "the voice agent could not set up the sound"
    cur.execute("update calls set ai_seconds = %s, transcript = %s, summary = %s, error = coalesce(error, %s) where id = %s",
                (seconds, transcript_text(result.get("transcript") or []) or None, summary or None, error, call["id"]))
    if not result.get("connected"):
        cur.execute("update calls set status = 'failed', ended_at = coalesce(ended_at, %s) where id = %s and status = 'answered'", (now, call["id"]))
        calls._say(cur, t, conv, call["wa_call_id"], "ai", "The AI voice agent could not connect the call", direction="in", when=now)
        inbox.request_human(cur, t, conv, "missed call", now=now)
        return
    line = "AI voice agent took this call · %s" % calls.length_words(seconds) + ((" · " + summary) if summary else "")
    calls._say(cur, t, conv, call["wa_call_id"], "ai", line, direction="in", when=now)
    if result.get("handoff"):
        inbox.request_human(cur, t, conv, "voice agent: %s" % (result.get("reason") or "needs a person")[:120], now=now)


# ── the worker's heartbeat, and what the screen can say about it ─────────────

def beat(connect: Callable, *, now: Optional[datetime] = None) -> None:
    stamp = (now or utcnow()).isoformat()
    try:
        conn = connect()
        try:
            with conn.cursor() as cur:
                cur.execute("insert into wa_platform_config (key, value) values (%s, %s) on conflict (key) do update set value = excluded.value, updated_at = now()", (HEARTBEAT_KEY, stamp))
            conn.commit()
        finally:
            conn.close()
    except Exception:                                                                 # noqa: BLE001
        pass


def worker_status(cur, *, now: Optional[datetime] = None) -> str:
    """'running', 'stale' or 'never': is a voice worker alive somewhere. The screen says so before the owner switches the agent on."""
    cur.execute("select value from wa_platform_config where key = %s", (HEARTBEAT_KEY,))
    row = cur.fetchone()
    if not row:
        return "never"
    try:
        seen = datetime.fromisoformat(str(row[0]))
    except ValueError:
        return "stale"
    return "running" if ((now or utcnow()) - seen) <= timedelta(seconds=STALE_AFTER_SECONDS) else "stale"


def recent(cur, tenant_id, limit: int = 20) -> list:
    cur.execute("select k.id, k.conversation_id, k.started_at, k.ai_seconds, k.status, k.summary, k.transcript, c.name, c.phone from calls k join conversations v on v.id = k.conversation_id"
                " join contacts c on c.id = v.contact_id where k.tenant_id = %s and k.answered_by = 'ai' order by k.started_at desc limit %s", (tenant_id, max(1, min(int(limit), 100))))
    return [dict(zip(("id", "conversation_id", "started_at", "seconds", "status", "summary", "transcript", "contact_name", "contact_phone"), r)) for r in cur.fetchall()]
