"""The AI voice agent's database side: settings, the add-on, minutes, picking up a call, writing what happened, and the worker's handling of one call.

Against a real Postgres and a fake Meta; the sound is faked (the session class is a stand-in), because tests/test_voice_session.py covers the media."""
import asyncio
import json
import threading
from datetime import timedelta

import pytest

from test_calls import CALL, FakeMeta, OFFER, connect_in, terminate, world  # noqa: F401  (the same fake Meta and workspace as the calling tests)

from prism_wa import ai_agent, calls, inbox, ops, ops_voice, plans, voice_agent, voice_worker
from prism_wa.jobs import utcnow
from prism_wa.plans import PlanLimit

ANSWER = "v=0\r\no=- 3 4 IN IP4 127.0.0.1\r\ns=agent\r\n"


class Model:
    """A stand-in language model: the AI agent's reply as JSON, a summary otherwise."""

    def __init__(self, reply="It starts at ten rupees.", handoff=False):
        self.reply, self.handoff, self.seen = reply, handoff, []

    def chat(self, messages, **kw):
        self.seen.append(messages)
        if kw.get("json_mode"):
            return json.dumps({"reply": self.reply, "handoff": self.handoff, "reason": "asked", "unknown": False, "collected": {}}), {"tokens_in": 10, "tokens_out": 5}
        return "The customer asked about prices. Nothing is open.", {"tokens_in": 4, "tokens_out": 4}


@pytest.fixture
def v(world):
    world.db.q("update tenant_settings set settings = '{\"plan\": \"pro+ai_agent+voice_agent\"}'")
    world.model = Model()

    class V:
        w = world

        @staticmethod
        def agent(published=True, default=True):
            def make(cur, tid):
                aid = ai_agent.create(cur, tid, "Aria", instructions="Sell sweets.")
                ai_agent.set_enabled(cur, tid, aid, True)
                if default:
                    ai_agent.set_default(cur, tid, aid)
                if not published:
                    ai_agent.unpublish(cur, tid, aid)                        # switching an agent on publishes it, so a draft has to be taken down again
                return aid
            return world.do(make)

        @staticmethod
        def on(**kw):
            return world.do(voice_agent.save, {"enabled": True, **kw})

        @staticmethod
        def claim(**kw):
            return world.do(lambda cur, tid: voice_agent.claim(cur, **kw))
    return V


def _ring(world):
    world.hear(connect_in())
    return world.db.one("select id from calls where wa_call_id = %s", (CALL,))


# ── settings and the add-on ──────────────────────────────────────────────────

def test_the_voice_agent_is_off_by_default_and_the_add_on_is_not_part_of_any_plan(world):
    assert all("voice_agent" not in f for f in plans.FEATURES.values())
    assert world.do(voice_agent.allowance) == 0                                  # not bought: no minutes, whatever the tier
    assert plans.addon_with("voice_agent") == "voice_agent" and plans.ADDON_PRICES["voice_agent"] > 0
    got = world.do(voice_agent.get)
    assert got["enabled"] is False and got["mode"] == "first" and got["language"] == "en-IN"
    with pytest.raises(PlanLimit) as e:
        world.do(voice_agent.save, {"enabled": False})
    assert "AI voice agent add-on" in str(e.value)


def test_settings_are_checked_and_it_cannot_be_switched_on_without_a_published_agent(v):
    with pytest.raises(voice_agent.VoiceError) as e:
        v.on()
    assert e.value.reason == "no_agent"
    for bad in ({"mode": "never"}, {"language": "xx-XX"}, {"voice": "robot"}, {"answer_after_s": 99}, {"max_call_s": 5}, {"monthly_minutes_cap": -1}, {"nonsense": 1},
                {"greeting": "x" * 401}, {"agent_id": "00000000-0000-0000-0000-000000000000"}):
        with pytest.raises(voice_agent.VoiceError):
            v.w.do(voice_agent.save, bad)
    v.agent(published=False)
    with pytest.raises(voice_agent.VoiceError):
        v.on()                                                                   # a draft is not something to put on the phone
    v.w.do(lambda cur, tid: ai_agent.publish(cur, tid, cur.execute("select id from ai_agents") or cur.fetchone()[0]))
    saved = v.on(language="gu-IN", voice="neha", greeting="  નમસ્તે  ", monthly_minutes_cap="120", mode="backup", answer_after_s="10")
    assert saved["enabled"] and saved["greeting"] == "નમસ્તે" and saved["monthly_minutes_cap"] == 120 and saved["answer_after_s"] == 10
    assert v.w.do(voice_agent.get) == saved


# ── minutes ──────────────────────────────────────────────────────────────────

def test_minutes_are_counted_from_ai_calls_this_month_against_the_smaller_of_the_allowance_and_the_cap(v):
    v.agent()
    v.on(monthly_minutes_cap=100)
    cid = _ring(v.w)
    v.w.db.q("update calls set answered_by = 'ai', ai_seconds = 1500 where id = %s", (cid,))
    u = v.w.do(voice_agent.usage)
    assert (u["minutes"], u["calls"], u["allowance"], u["cap"], u["ceiling"], u["left"]) == (25.0, 1, 300, 100, 100, 75.0)
    v.w.db.q("update calls set started_at = now() - interval '40 days' where id = %s", (cid,))
    assert v.w.do(voice_agent.usage)["minutes"] == 0                             # last month's minutes are not this month's


# ── picking up a call ────────────────────────────────────────────────────────

def test_first_mode_takes_a_ringing_call_once_and_marks_it_answered_by_the_ai(v):
    v.agent()
    v.on(greeting="Namaste!", handoff_text="A colleague will call.")
    cid = _ring(v.w)
    call = v.claim()
    assert call["id"] == cid and call["offer_sdp"] == OFFER and call["greeting"] == "Namaste!" and call["agent"]["name"] == "Aria" and call["contact_id"]
    row = v.w.db.q("select status, answered_by, offer_sdp from calls")[0]
    assert (row["status"], row["answered_by"], row["offer_sdp"]) == ("answered", "ai", None)
    assert v.claim() is None                                                    # nobody takes it twice


def test_a_call_with_no_greeting_set_gets_one_that_names_the_business(v):
    aid = v.agent()
    v.w.do(lambda cur, tid: ai_agent.update(cur, tid, aid, profile={"business_name": "Asha Sweets"}))
    v.w.do(lambda cur, tid: ai_agent.publish(cur, tid, aid))
    v.on()
    _ring(v.w)
    assert v.claim()["greeting"] == "Hello, thank you for calling Asha Sweets. How can I help you?"


def test_backup_mode_gives_a_person_the_first_seconds_and_never_takes_a_call_a_person_has(v):
    v.agent()
    v.on(mode="backup", answer_after_s=15)
    _ring(v.w)
    assert v.claim() is None                                                    # it only just rang: a person gets the first 15 seconds
    assert v.claim(now=utcnow() + timedelta(seconds=16)) is not None
    v.w.db.q("delete from calls")
    _ring(v.w)
    v.w.db.q("update calls set status = 'answered' where wa_call_id = %s", (CALL,))
    assert v.claim(now=utcnow() + timedelta(seconds=16)) is None                # a person already took it


def _used(v, seconds, wa_id="old"):
    v.w.db.q("insert into calls (tenant_id, conversation_id, wa_call_id, direction, status, answered_by, ai_seconds) select %s, id, %s, 'inbound', 'completed', 'ai', %s"
             " from conversations limit 1", (v.w.tid_, wa_id, seconds))


def test_nothing_is_taken_when_it_is_off_not_bought_out_of_minutes_unpublished_or_too_old(v):
    v.agent()
    _ring(v.w)
    assert v.claim() is None                                                    # switched off (the default)
    v.on()
    assert v.claim(now=utcnow() + timedelta(seconds=50)) is None                # rang too long ago: WhatsApp has given up on it
    _used(v, 18000)
    assert v.claim() is None                                                    # all 300 minutes used
    v.w.db.q("delete from calls where wa_call_id = 'old'")
    v.w.db.q("update tenant_settings set settings = '{\"plan\": \"pro\"}'")
    assert v.claim() is None                                                    # the add-on is gone
    v.w.db.q("update tenant_settings set settings = '{\"plan\": \"pro+ai_agent+voice_agent\"}'")
    v.w.db.q("update ai_agents set live = null")
    assert v.claim() is None                                                    # the agent was unpublished: nothing to speak from


def test_a_call_is_capped_by_the_minutes_that_are_left(v):
    v.agent()
    v.on(max_call_s=600, monthly_minutes_cap=10)
    _ring(v.w)
    _used(v, 480)
    assert v.claim()["max_call_s"] == 120                                       # ten minutes, eight used


# ── writing what happened ────────────────────────────────────────────────────

def _call(v, **kw):
    v.agent()
    v.on(**kw)
    _ring(v.w)
    return v.claim()


RESULT = {"transcript": [{"who": "agent", "text": "Hello", "at": 0}, {"who": "customer", "text": "Price of the gift box?", "at": 3},
                         {"who": "agent", "text": "Ten rupees.", "at": 5, "interrupted": True}], "seconds": 130, "handoff": False, "reason": "", "ended_by": "hung_up",
          "language": "en-IN", "connected": True}


def test_finish_keeps_the_transcript_the_summary_and_the_minutes_and_says_so_in_the_chat(v):
    call = _call(v)
    v.w.do(lambda cur, tid: voice_agent.finish(cur, call, RESULT, "The customer asked about prices."))
    row = v.w.db.q("select ai_seconds, transcript, summary from calls")[0]
    assert row["ai_seconds"] == 130 and row["summary"] == "The customer asked about prices."
    assert row["transcript"] == "AI agent: Hello\nCustomer: Price of the gift box?\nAI agent: Ten rupees. (cut off)"
    assert v.w.db.one("select text from messages where msg_type = 'call' and text like 'AI voice agent%%'") == "AI voice agent took this call · 2 min 10 s · The customer asked about prices."
    assert v.w.db.one("select status from conversations") != "requesting"


def test_a_hand_over_puts_the_chat_in_front_of_a_person_and_a_call_that_never_connected_is_a_missed_call(v):
    call = _call(v)
    v.w.do(lambda cur, tid: voice_agent.finish(cur, call, {**RESULT, "handoff": True, "reason": "asked for a person"}, ""))
    assert v.w.db.one("select status from conversations") == "requesting"
    v.w.db.q("delete from messages"); v.w.db.q("update conversations set status = 'open', bot_paused = false")
    v.w.do(lambda cur, tid: voice_agent.finish(cur, call, {"transcript": [], "seconds": 0, "handoff": False, "reason": "", "ended_by": "no_media", "connected": False, "language": "en-IN"}, ""))
    row = v.w.db.q("select status, error from calls")[0]
    assert row["status"] == "failed" and "could not set up the sound" in row["error"]
    assert v.w.db.one("select status from conversations") == "requesting" and v.w.db.one("select text from messages where msg_type = 'call'") == "The AI voice agent could not connect the call"


def test_release_marks_a_refused_call_failed_and_asks_a_person(v):
    call = _call(v)
    v.w.do(lambda cur, tid: voice_agent.release(cur, call, "WhatsApp refused"))
    assert v.w.db.q("select status, error from calls")[0] == {"status": "failed", "error": "WhatsApp refused"} and v.w.db.one("select status from conversations") == "requesting"


def test_the_brain_answers_with_the_published_agent_in_a_phone_voice_and_never_runs_a_changing_action(v):
    call = _call(v)
    model = Model("Our gift box is ten rupees.")
    brain = voice_agent.Brain(v.w.conn, call, llm=model)
    out = brain.reply("What does the gift box cost?", [{"from": "bot", "text": "Hello"}])
    assert out == {"reply": "Our gift box is ten rupees.", "handoff": False, "reason": "asked"}
    system = model.seen[0][0]["content"]
    assert "live PHONE CALL" in system and "Sell sweets." in system
    assert v.w.db.one("select count(*) from ai_usage where kind = 'aux'") == 1
    handoff = voice_agent.Brain(v.w.conn, call, llm=Model("One moment.", handoff=True)).reply("I want a person", [])
    assert handoff["handoff"] is True


def test_the_summary_comes_from_the_model_and_is_empty_without_one(v):
    assert voice_agent.summarise(Model(), RESULT["transcript"]) == "The customer asked about prices. Nothing is open."
    assert voice_agent.summarise(None, RESULT["transcript"]) == "" and voice_agent.summarise(Model(), []) == ""

    class Down:
        def chat(self, *a, **k):
            raise RuntimeError("down")
    assert voice_agent.summarise(Down(), RESULT["transcript"]) == ""


# ── the worker ───────────────────────────────────────────────────────────────

class FakeSession:
    """Stands in for voice.session.VoiceSession: no sound, a scripted result."""
    refuse = None
    result = None

    def __init__(self, **kw):
        self.kw = kw

    async def answer(self, offer):
        assert offer == OFFER
        return ANSWER

    async def run(self):
        return dict(type(self).result)

    async def close(self):
        pass


def test_the_worker_answers_with_our_session_waits_for_the_end_hangs_up_and_writes_the_call(v):
    call = _call(v, greeting="Hi")
    FakeSession.result = {**RESULT, "ended_by": "handoff", "handoff": True, "reason": "asked"}
    out = asyncio.run(voice_worker.handle(call, connect=v.w.conn, stt=None, tts=None, llm=Model(), session_class=FakeSession))
    assert out["handoff"]
    [accept] = v.w.meta_.posts("accept")
    assert accept[3]["session"] == {"sdp_type": "answer", "sdp": ANSWER} and accept[3]["call_id"] == CALL
    assert len(v.w.meta_.posts("terminate")) == 1                                # the AI ended it, so the AI hangs up
    row = v.w.db.q("select ai_seconds, summary from calls")[0]
    assert row["ai_seconds"] == 130 and row["summary"].startswith("The customer asked")
    assert v.w.db.one("select status from conversations") == "requesting"


def test_a_caller_who_hangs_up_is_not_hung_up_on_again(v):
    call = _call(v)
    FakeSession.result = {**RESULT, "ended_by": "hung_up"}
    asyncio.run(voice_worker.handle(call, connect=v.w.conn, stt=None, tts=None, llm=None, session_class=FakeSession))
    assert v.w.meta_.posts("terminate") == [] and v.w.db.one("select ai_seconds from calls") == 130


def test_when_whatsapp_refuses_the_answer_the_call_is_released_to_a_person(v):
    call = _call(v)
    v.w.meta_.fail[call["number_id"] and v.w.db.one("select phone_number_id from phone_numbers") + "/calls"] = (131000, "call is over")
    out = asyncio.run(voice_worker.handle(call, connect=v.w.conn, stt=None, tts=None, llm=None, session_class=FakeSession))
    assert out == {"connected": False}
    row = v.w.db.q("select status, error from calls")[0]
    assert row["status"] == "failed" and "could not take the call" in row["error"] and v.w.db.one("select status from conversations") == "requesting"


def test_serve_takes_a_ringing_call_and_stops_when_asked(v):
    v.agent()
    v.on()
    _ring(v.w)
    FakeSession.result = {**RESULT, "ended_by": "hung_up"}
    stop = threading.Event()

    async def go():
        task = asyncio.ensure_future(voice_worker.serve(v.w.conn, stt=None, tts=None, llm=Model(), stop=stop, session_class=FakeSession))
        for _ in range(100):
            await asyncio.sleep(0.1)
            if v.w.db.one("select ai_seconds from calls"):
                break
        stop.set()
        await asyncio.wait_for(task, 10)
    asyncio.run(go())
    assert v.w.db.one("select answered_by from calls") == "ai" and v.w.db.one("select ai_seconds from calls") == 130
    assert voice_agent.worker_status(*(lambda c: (c.cursor(),))(v.w.conn())) == "running"


# ── the routes ───────────────────────────────────────────────────────────────

def test_the_routes_show_settings_minutes_worker_state_and_let_an_owner_try_the_agent(v, monkeypatch):
    assert set(ops_voice.OPS) <= set(ops.CURSOR_OPS) and len(ops_voice.OPS) == 4
    owner = v.w.agent()
    aid = v.agent()
    got = v.w.do(ops_voice.OPS["/internal/calls/voice/get"], {"by_agent_id": str(owner["id"])})
    assert got["bought"] and got["ready"] and got["worker"] == "never" and got["settings"]["enabled"] is False
    assert [a["name"] for a in got["agents"]] == ["Aria"] and got["usage"]["allowance"] == 300
    saved = v.w.do(ops_voice.OPS["/internal/calls/voice/save"], {"by_agent_id": str(owner["id"]), "settings": {"enabled": True, "agent_id": str(aid), "voice": "pooja"}})
    assert saved["settings"]["enabled"] and saved["settings"]["voice"] == "pooja"
    monkeypatch.setattr(ai_agent, "LLM_CLIENT", Model("Ten rupees."))
    tried = v.w.do(ops_voice.OPS["/internal/calls/voice/test"], {"by_agent_id": str(owner["id"]), "text": "gift box price?", "history": [{"from": "bot", "text": "Hello"}]})
    assert tried == {"reply": "Ten rupees.", "handoff": False, "reason": "asked"}
    assert v.w.db.one("select count(*) from ai_usage where kind = 'test'") == 1
    voice_agent.beat(v.w.conn)
    assert v.w.do(ops_voice.OPS["/internal/calls/voice/get"], {"by_agent_id": str(owner["id"])})["worker"] == "running"
    seat = v.w.agent("Seat", role="agent")
    with pytest.raises(inbox.InboxError):
        v.w.do(ops_voice.OPS["/internal/calls/voice/save"], {"by_agent_id": str(seat["id"]), "settings": {"enabled": False}})
    assert v.w.do(ops_voice.OPS["/internal/calls/voice/recent"], {})["calls"] == []
    assert ops._answer_for(voice_agent.VoiceError("no_agent", "x"))[0] == 409 and ops._answer_for(voice_agent.VoiceError("bad_mode", "x"))[0] == 400
