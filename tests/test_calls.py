"""WhatsApp calling (docs/WHATSAPP_COMPETITOR_GAP.md G2): a customer rings, a person answers; a person rings back; Meta's transcript and a summary.

Against a fake Meta (the documented request and webhook shapes, read 27-Dec-2026). Nothing here has run against Meta itself."""
import json
import os
import time
from datetime import datetime, timedelta, timezone

import helpers as H
import payloads as P
import psycopg2
import pytest

from prism_wa import ai_agent, calls, events, inbox, ops, plans
from prism_wa.graph import Graph
from prism_wa.ingest import JOB_HANDLERS
from prism_wa.store import ingest
from prism_wa.vault import Vault

CALL = "wacid.ABGGFjFVU2AfAgo6V-Hc5eCgK5Gh"
OFFER = "v=0\r\no=- 1 2 IN IP4 127.0.0.1\r\ns=customer\r\n"
ANSWER = "v=0\r\no=- 3 4 IN IP4 127.0.0.1\r\ns=agent\r\n"
CUSTOMER = "919800000001"


def _webhook(calls_value=None, statuses=None, *, ts=None):
    value = {"messaging_product": "whatsapp", "metadata": {"display_phone_number": "919876543210", "phone_number_id": P.PNID},
             "contacts": [{"profile": {"name": "Asha Patel"}, "wa_id": CUSTOMER}]}
    if calls_value is not None:
        value["calls"] = calls_value
    if statuses is not None:
        value["statuses"] = statuses
    return {"object": "whatsapp_business_account", "entry": [{"id": P.WABA, "changes": [{"field": "calls", "value": value}]}]}


def connect_in(call_id=CALL, ts=None):
    return _webhook([{"id": call_id, "to": "919876543210", "from": CUSTOMER, "event": "connect", "timestamp": str(ts or int(time.time())), "direction": "USER_INITIATED",
                      "session": {"sdp_type": "offer", "sdp": OFFER}}])


def terminate(call_id=CALL, *, ts=None, direction="USER_INITIATED", status="COMPLETED", duration=125, errors=None):
    w = _webhook([{"id": call_id, "to": "919876543210", "from": CUSTOMER, "event": "terminate", "timestamp": str(ts or int(time.time())), "direction": direction,
                   "status": status, "start_time": "1", "end_time": "2", "duration": duration}])
    if errors:
        w["entry"][0]["changes"][0]["value"]["errors"] = errors
    return w


class FakeMeta:
    def __init__(self):
        self.calls, self.fail = [], {}
        self.transcript = {"metadata": {}, "transcript": {"segments": [{"speaker": "Agent", "text": "Hello, how can I help?"}, {"speaker": "Customer", "text": "Is my order ready?"}]}}

    def __call__(self, method, url, body, headers):
        path = url.split("/v", 1)[1].split("/", 1)[1].split("?")[0] if "/v" in url else url
        data = json.loads(body) if body else None
        self.calls.append((method, path, headers.get("Authorization", ""), data))
        if path in self.fail:
            code, msg = self.fail[path]
            return 400, json.dumps({"error": {"message": msg, "code": code}}).encode()
        if path.endswith("/calls") and method == "POST":
            if data.get("action") == "connect":
                return 200, json.dumps({"messaging_product": "whatsapp", "calls": [{"id": "wacid.OUT1"}]}).encode()
            return 200, json.dumps({"messaging_product": "whatsapp", "success": True}).encode()
        if path.endswith("/settings"):
            if method == "GET":
                return 200, json.dumps({"calling": {"status": "DISABLED", "call_icon_visibility": "DEFAULT"}}).encode()
            return 200, json.dumps({"success": True}).encode()
        if path == "MEDIA1":
            return 200, json.dumps({"id": "MEDIA1", "url": "https://lookaside.example/doc"}).encode()
        if url == "https://lookaside.example/doc":
            return 200, json.dumps(self.transcript).encode()
        return 404, b"{}"

    def posts(self, action):
        return [c for c in self.calls if c[0] == "POST" and c[1].endswith("/calls") and c[3].get("action") == action]


class FakeLLM:
    def chat(self, messages, **kw):
        return "- Asked if the order is ready", {"tokens_in": 5, "tokens_out": 5}


# ── the rules (no database) ──────────────────────────────────────────────────

def test_a_connect_webhook_is_read_with_the_offer_and_the_customer():
    [e] = events.normalise(connect_in())
    assert (e.kind, e.wa_id, e.profile_name) == ("call", CUSTOMER, "Asha Patel")
    assert e.call["event"] == "connect" and e.call["direction"] == "USER_INITIATED" and e.call["sdp"] == OFFER and e.call["sdp_type"] == "offer"
    assert e.dedupe_key.startswith("call:" + CALL + ":connect")


def test_terminate_status_recording_and_transcript_webhooks_are_read():
    [t] = events.normalise(terminate(errors=[{"code": 131, "message": "x"}]))
    assert t.call["status"] == "COMPLETED" and t.call["duration"] == 125 and t.call["errors"][0]["code"] == 131
    [s] = events.normalise(_webhook(statuses=[{"id": "wacid.OUT1", "type": "call", "status": "RINGING", "recipient_id": CUSTOMER, "timestamp": "5"}]))
    assert s.call["event"] == "status" and s.call["status"] == "RINGING" and s.wa_id == CUSTOMER
    [r] = events.normalise(_webhook([{"id": CALL, "from": CUSTOMER, "event": "call_recording_available", "timestamp": "9", "call_recording": {"type": "audio", "audio": {"id": "REC1"}}}]))
    assert r.call["recording_id"] == "REC1"
    [x] = events.normalise(_webhook([{"id": CALL, "from": CUSTOMER, "event": "call_transcription_available", "timestamp": "9", "call_transcript": {"document": {"id": "MEDIA1"}}}]))
    assert x.call["transcript_id"] == "MEDIA1"
    assert events.normalise(_webhook([{"event": "connect"}])) == [] and events.normalise(_webhook(statuses=[{"type": "message", "id": "x"}])) == []


def test_a_permission_reply_shows_in_the_chat_in_words():
    body = {"from": CUSTOMER, "id": "wamid.R", "timestamp": "1", "type": "interactive", "interactive": {"type": "call_permission_reply", "call_permission_reply": {"response": "accept"}}}
    value = {"messaging_product": "whatsapp", "metadata": {"phone_number_id": P.PNID}, "contacts": [{"wa_id": CUSTOMER}], "messages": [body]}
    [e] = events.normalise({"object": "whatsapp_business_account", "entry": [{"id": P.WABA, "changes": [{"field": "messages", "value": value}]}]})
    assert e.text == "Allowed calls from you"


def test_the_readiness_check_says_what_would_stop_calling():
    ok = calls.readiness({"messaging_tier": "TIER_10K", "coexistence": False, "display": "+91 98765 43210"})
    assert ok["problems"] == [] and ok["outbound_blocked"] is False
    bad = calls.readiness({"messaging_tier": "TIER_250", "coexistence": True, "display": "+1 415 555 0100"})
    assert len(bad["problems"]) == 2 and bad["outbound_blocked"] is True
    assert calls.readiness({"messaging_tier": None, "coexistence": False, "display": "+234 801 000 0000"})["outbound_blocked"] is True


def test_hours_are_checked_and_a_transcript_is_read_loosely():
    good = calls._check_hours({"status": "ENABLED", "weekly_operating_hours": [{"day_of_week": "monday", "open_time": "0900", "close_time": "1800"}]})
    assert good["weekly_operating_hours"][0]["day_of_week"] == "MONDAY"
    for bad in ({"weekly_operating_hours": [{"day_of_week": "Funday", "open_time": "0900", "close_time": "1800"}]},
                {"weekly_operating_hours": [{"day_of_week": "MONDAY", "open_time": "1800", "close_time": "0900"}]},
                {"weekly_operating_hours": [{"day_of_week": "MONDAY", "open_time": "9am", "close_time": "1800"}]}):
        with pytest.raises(calls.CallError):
            calls._check_hours(bad)
    assert calls.transcript_text({"transcript": {"segments": [{"speaker": "A", "text": "hi"}]}}) == "A: hi"
    assert calls.transcript_text(b"not json") == "" and calls.transcript_text({"transcript": {"text": "just words"}}) == "just words" and calls.transcript_text({}) == ""
    assert calls.length_words(125) == "2 min 05 s" and calls.length_words(9) == "9 s"


# ── against a real database ──────────────────────────────────────────────────

@pytest.fixture
def world(migrated, monkeypatch):
    vault = Vault({1: os.urandom(32)})
    tid, nid = H.onboard(migrated)
    migrated.q("insert into tenant_settings (tenant_id, settings) values (%s, '{\"plan\": \"pro\"}')", (tid,))
    blob, ver = vault.encrypt("T" * 40, context=P.WABA)
    migrated.q("update wabas set token_enc = %s, key_ver = %s", (psycopg2.Binary(blob), ver))
    migrated.q("update phone_numbers set display = '+91 98765 43210', messaging_tier = 'TIER_10K'")
    meta = FakeMeta()
    calls.configure(graph=Graph(meta), vault=vault)
    monkeypatch.setattr(ai_agent, "LLM_CLIENT", None)

    class W:
        db, tid_, meta_ = migrated, tid, meta

        @staticmethod
        def conn():
            return psycopg2.connect(migrated.dsn)

        @classmethod
        def do(cls, fn, *a, **kw):
            conn = cls.conn()
            try:
                with conn.cursor() as cur:
                    out = fn(cur, tid, *a, **kw)
                conn.commit()
                return out
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

        @classmethod
        def agent(cls, name="Owner", role="owner"):
            a = cls.do(inbox.ensure_agent, "seat-" + name.lower(), name)
            if role != a["role"]:
                migrated.q("update agents set role = %s where id = %s", (role, a["id"]))
            return cls.do(inbox._agent, a["id"])

        @classmethod
        def hear(cls, payload):
            conn = cls.conn()
            try:
                ingest(conn, events.normalise(payload))
            finally:
                conn.close()
            H.work(migrated, JOB_HANDLERS)

        @classmethod
        def ring(cls):
            cls.hear(connect_in())
            return migrated.one("select id from calls where wa_call_id = %s", (CALL,))

        @classmethod
        def status(cls):
            return migrated.one("select status from calls order by started_at desc limit 1")
    return W


def test_a_customer_ringing_makes_a_call_a_chat_line_and_a_72_hour_permission(world):
    cid = world.ring()
    row = world.db.q("select direction, status, offer_sdp from calls")[0]
    assert (row["direction"], row["status"], row["offer_sdp"]) == ("inbound", "ringing", OFFER)
    assert world.db.one("select text from messages where msg_type = 'call'") == "Incoming WhatsApp call"
    ringing = world.do(calls.incoming)
    assert [r["id"] for r in ringing] == [cid] and ringing[0]["contact_name"] == "Asha Patel" and ringing[0]["offer_sdp"] == OFFER
    conv = world.db.one("select conversation_id from calls")
    perm = world.do(calls.permission, conv)
    assert perm["allowed"] is True and perm["state"] == "granted"
    world.hear(connect_in())                                                    # a redelivery changes nothing
    assert world.db.one("select count(*) from calls") == 1


def test_a_call_that_rang_more_than_a_minute_ago_is_no_longer_offered(world):
    world.ring()
    world.db.q("update calls set started_at = now() - interval '2 minutes'")
    assert world.do(calls.incoming) == []


def test_answering_sends_the_agents_session_to_meta_and_takes_the_chat(world):
    cid = world.ring()
    agent = world.agent()
    assert world.do(calls.accept, agent, cid, ANSWER) == {"status": "answered"}
    [(method, path, auth, body)] = world.meta_.posts("accept")
    assert path == P.PNID + "/calls" and auth == "Bearer " + "T" * 40
    assert body == {"messaging_product": "whatsapp", "call_id": CALL, "action": "accept", "session": {"sdp_type": "answer", "sdp": ANSWER}}
    assert world.status() == "answered" and world.db.one("select offer_sdp from calls") is None
    assert world.db.one("select status from conversations") in ("intervened", "human_takeover")
    with pytest.raises(calls.CallError) as why:
        world.do(calls.accept, agent, cid, ANSWER)                              # someone else answered it, or this one twice
    assert why.value.reason == "not_ringing"


def test_a_bad_session_or_meta_refusing_leaves_the_call_ringing(world):
    cid = world.ring()
    agent = world.agent()
    with pytest.raises(calls.CallError) as why:
        world.do(calls.accept, agent, cid, "nonsense")
    assert why.value.reason == "bad_sdp" and world.meta_.posts("accept") == []
    world.meta_.fail[P.PNID + "/calls"] = (131009, "Parameter value is not valid")
    with pytest.raises(calls.CallError) as why:
        world.do(calls.accept, agent, cid, ANSWER)
    assert why.value.reason == "meta_refused" and world.status() == "ringing"
    assert world.db.one("select agent_id from calls") is None


def test_rejecting_and_hanging_up_tell_meta(world):
    cid = world.ring()
    agent = world.agent()
    assert world.do(calls.reject, agent, cid)["status"] == "rejected"
    assert len(world.meta_.posts("reject")) == 1 and world.status() == "rejected"
    world.hear(connect_in("wacid.TWO"))
    two = world.db.one("select id from calls where wa_call_id = 'wacid.TWO'")
    world.do(calls.accept, agent, two, ANSWER)
    assert world.do(calls.hangup, agent, two)["status"] == "ending" and len(world.meta_.posts("terminate")) == 1


def test_a_call_that_ends_after_it_was_answered_is_completed_with_its_length(world):
    cid = world.ring()
    world.do(calls.accept, world.agent(), cid, ANSWER)
    world.hear(terminate(duration=125))
    r = world.db.q("select status, duration_s from calls")[0]
    assert (r["status"], r["duration_s"]) == ("completed", 125)
    assert world.db.one("select text from messages where wamid = %s", ("call:%s:end" % CALL,)) == "Call ended · 2 min 05 s"


def test_a_call_nobody_answered_is_missed_and_the_chat_asks_for_a_person(world):
    world.ring()
    world.hear(terminate(status="COMPLETED", duration=0))
    assert world.status() == "missed"
    assert world.db.one("select text from messages where wamid = %s", ("call:%s:end" % CALL,)) == "Missed call"
    assert world.db.one("select status from conversations") == "requesting"
    assert world.do(calls.incoming) == []


def test_asking_permission_needs_the_24_hour_window_and_queues_whatsapps_own_message(world):
    world.ring()
    conv = world.db.one("select id from conversations")
    agent = world.agent()
    with pytest.raises(calls.CallError) as why:
        world.do(calls.ask_permission, agent, conv)
    assert why.value.reason == "window_closed"
    world.db.q("update conversations set last_inbound_at = now()")
    world.db.q("delete from call_permissions")
    assert world.do(calls.ask_permission, agent, conv)["state"] == "requested"
    msg = world.db.q("select kind, payload from outbox")[0]
    assert msg["kind"] == "interactive" and msg["payload"]["interactive"]["type"] == "call_permission_request"
    assert world.do(calls.permission, conv)["state"] == "requested"
    body = {"from": CUSTOMER, "id": "wamid.R1", "timestamp": str(int(time.time())), "type": "interactive",
            "interactive": {"type": "call_permission_reply", "call_permission_reply": {"response": "accept", "is_permanent": True}}}
    world.db.q("update calls set status = 'missed'")
    H.deliver(world.db, P.inbound(body))
    H.work(world.db, JOB_HANDLERS)
    perm = world.do(calls.permission, conv)
    assert perm["allowed"] is True and perm["permanent"] is True


def test_ringing_a_customer_back_needs_permission_then_sends_the_offer_and_keeps_the_answer(world):
    world.ring()
    conv = world.db.one("select id from conversations")
    agent = world.agent()
    world.db.q("update calls set status = 'missed'")
    world.db.q("update call_permissions set state = 'declined'")
    with pytest.raises(calls.CallError) as why:
        world.do(calls.start, agent, conv, OFFER)
    assert why.value.reason == "no_permission" and world.meta_.posts("connect") == []
    world.db.q("update call_permissions set state = 'granted', permanent = true")
    out = world.do(calls.start, agent, conv, OFFER)
    [(m, path, auth, body)] = world.meta_.posts("connect")
    assert body["to"] == CUSTOMER and body["session"] == {"sdp_type": "offer", "sdp": OFFER}
    row = world.db.q("select direction, status, wa_call_id, agent_id from calls where id = %s", (out["id"],))[0]
    assert (row["direction"], row["status"], row["wa_call_id"]) == ("outbound", "ringing", "wacid.OUT1")
    with pytest.raises(calls.CallError) as why:
        world.do(calls.start, agent, conv, OFFER)                               # one call at a time with a customer
    assert why.value.reason == "busy"
    answer = _webhook([{"id": "wacid.OUT1", "to": CUSTOMER, "from": "919876543210", "event": "connect", "timestamp": str(int(time.time())), "direction": "BUSINESS_INITIATED",
                        "session": {"sdp_type": "answer", "sdp": ANSWER}}])
    world.hear(answer)
    assert world.do(calls.get, out["id"])["answer_sdp"] == ANSWER
    world.hear(_webhook(statuses=[{"id": "wacid.OUT1", "type": "call", "status": "ACCEPTED", "recipient_id": CUSTOMER, "timestamp": "5"}]))
    assert world.db.one("select status from calls where id = %s", (out["id"],)) == "answered"
    world.hear(terminate("wacid.OUT1", direction="BUSINESS_INITIATED", duration=60))
    assert world.db.one("select status from calls where id = %s", (out["id"],)) == "completed"


def test_a_customer_who_declines_the_ring_is_recorded(world):
    world.ring()
    conv = world.db.one("select id from conversations")
    world.db.q("update calls set status = 'missed'")
    world.db.q("update call_permissions set state = 'granted', permanent = true")
    out = world.do(calls.start, world.agent(), conv, OFFER)
    world.hear(_webhook(statuses=[{"id": "wacid.OUT1", "type": "call", "status": "REJECTED", "recipient_id": CUSTOMER, "timestamp": "6"}]))
    assert world.db.one("select status from calls where id = %s", (out["id"],)) == "rejected"
    assert "declined" in world.db.one("select text from messages where wamid = %s", ("call:wacid.OUT1:end",))


def test_a_number_from_a_country_without_business_calls_is_refused_in_words(world):
    world.ring()
    conv = world.db.one("select id from conversations")
    world.db.q("update calls set status = 'missed'")
    world.db.q("update phone_numbers set display = '+1 415 555 0100'")
    with pytest.raises(calls.CallError) as why:
        world.do(calls.start, world.agent(), conv, OFFER)
    assert why.value.reason == "country" and world.meta_.posts("connect") == []


def test_calling_is_part_of_the_pro_plan_not_the_free_one(world):
    world.db.q("update tenant_settings set settings = '{\"plan\": \"free\"}'")
    cid = world.ring()
    with pytest.raises(plans.PlanLimit):
        world.do(calls.accept, world.agent(), cid, ANSWER)


def test_the_history_lists_calls_with_who_took_them(world):
    cid = world.ring()
    world.do(calls.accept, world.agent("Meera", "owner"), cid, ANSWER)
    world.hear(terminate(duration=61))
    [row] = world.do(calls.history)
    assert (row["status"], row["agent_name"], row["contact_name"], row["duration_s"]) == ("completed", "Meera", "Asha Patel", 61)
    conv = world.db.one("select id from conversations")
    assert len(world.do(calls.history, conv)) == 1 and world.do(calls.history, "00000000-0000-0000-0000-000000000000") == []


def test_settings_are_read_from_meta_and_saved_after_checks(world):
    got = world.do(calls.settings_get)
    assert got["calling"]["status"] == "DISABLED" and got["problems"] == []
    world.do(calls.settings_save, {"status": "ENABLED", "callback_permission_status": "ENABLED",
                                   "call_hours": {"status": "ENABLED", "weekly_operating_hours": [{"day_of_week": "MONDAY", "open_time": "0900", "close_time": "1800"}]}})
    [(m, path, auth, body)] = [c for c in world.meta_.calls if c[0] == "POST" and c[1].endswith("/settings")]
    assert path == P.PNID + "/settings" and body["calling"]["status"] == "ENABLED" and body["calling"]["call_hours"]["weekly_operating_hours"][0]["open_time"] == "0900"
    for bad in ({"status": "MAYBE"}, {"call_icon_visibility": "x"}, {}):
        with pytest.raises(calls.CallError):
            world.do(calls.settings_save, bad)
    world.db.q("update phone_numbers set coexistence = true, messaging_tier = 'TIER_250'")
    assert len(world.do(calls.settings_get)["problems"]) == 2


def test_the_transcript_is_fetched_summarised_and_put_in_the_chat(world, monkeypatch):
    cid = world.ring()
    world.do(calls.accept, world.agent(), cid, ANSWER)
    monkeypatch.setattr(ai_agent, "LLM_CLIENT", FakeLLM())
    world.hear(_webhook([{"id": CALL, "from": CUSTOMER, "event": "call_transcription_available", "timestamp": str(int(time.time())), "call_transcript": {"document": {"id": "MEDIA1"}}}]))
    r = world.db.q("select transcript, summary from calls")[0]
    assert "Customer: Is my order ready?" in r["transcript"] and r["summary"] == "- Asked if the order is ready"
    assert world.db.one("select text from messages where wamid = %s", ("call:%s:summary" % CALL,)).startswith("Call summary:")
    assert world.db.one("select count(*) from ai_usage where kind = 'aux'") == 1


def test_without_a_model_the_transcript_is_kept_and_the_chat_says_it_is_ready(world):
    cid = world.ring()
    world.do(calls.accept, world.agent(), cid, ANSWER)
    world.hear(_webhook([{"id": CALL, "from": CUSTOMER, "event": "call_transcription_available", "timestamp": str(int(time.time())), "call_transcript": {"document": {"id": "MEDIA1"}}}]))
    assert world.db.one("select summary from calls") is None and world.db.one("select transcript from calls")
    assert world.db.one("select text from messages where wamid = %s", ("call:%s:summary" % CALL,)) == "Call transcript is ready"


def test_the_routes_are_registered_and_their_errors_are_spoken(world):
    from prism_wa import ops_calls
    assert set(ops_calls.OPS) <= set(ops.CURSOR_OPS) and len(ops_calls.OPS) == 11
    assert ops._answer_for(calls.CallError("not_ringing", "x"))[0] == 409 and ops._answer_for(calls.CallError("unknown_call", "x"))[0] == 404
    assert ops._answer_for(calls.CallError("bad_sdp", "x"))[0] == 400
    agent = world.agent()
    cid = world.ring()
    out = world.do(ops_calls.OPS["/internal/calls/incoming"], {})
    assert [c["id"] for c in out["calls"]] == [str(cid)]
    got = world.do(ops_calls.OPS["/internal/calls/accept"], {"call_id": str(cid), "sdp": ANSWER, "by_agent_id": str(agent["id"])})
    assert got == {"status": "answered"}
    with pytest.raises(ValueError, match="agent_id"):
        world.do(ops_calls.OPS["/internal/calls/accept"], {"call_id": str(cid), "sdp": ANSWER})
