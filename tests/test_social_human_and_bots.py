"""Instagram and Messenger: a person may reply for 7 days (Meta's Human Agent tag), and flows, the AI agent's sender and automatic replies work on these chats.

Against the same fake Meta as test_social.py. Nothing here has run against Meta itself."""
import time

import pytest

from prism_wa import flows, inbox, inbox_view, send, social
from prism_wa.ops_social import status as social_status
from test_social import FakeMeta, IG, IGSID, PAGE, PSID, ig_message, page_message, world   # noqa: F401  (world is the fixture)

HELLO = {"type": "keyword", "match": "contains", "keywords": ["hello"]}
MENU = {"entry": "menu", "nodes": {
    "menu": {"type": "buttons", "text": "Hi {{first_name}}! What do you need?",
             "options": [{"id": "quote", "title": "Get a quote", "next": "thanks"}, {"id": "visit", "title": "Site visit", "next": "thanks"}]},
    "thanks": {"type": "send_text", "text": "Great, we will get back to you."}}}


def quick_reply(payload, title, mid, psid=PSID):
    ts = int(time.time() * 1000)
    return {"object": "page", "entry": [{"id": PAGE, "time": ts, "messaging": [{"sender": {"id": psid}, "recipient": {"id": PAGE}, "timestamp": ts,
                                                                                   "message": {"mid": mid, "text": title, "quick_reply": {"payload": payload}}}]}]}


def postback(payload, title, mid, psid=PSID):
    ts = int(time.time() * 1000)
    return {"object": "page", "entry": [{"id": PAGE, "time": ts, "messaging": [{"sender": {"id": psid}, "recipient": {"id": PAGE}, "timestamp": ts,
                                                                                   "postback": {"mid": mid, "title": title, "payload": payload}}]}]}


def sends(world):
    return [c for c in world.meta_.calls if c[0] == "POST" and c[1] == PAGE + "/messages"]


def aged(world, interval):
    world.db.q("update conversations set last_inbound_at = now() - interval '%s'" % interval)


# ── Human Agent: a person for 7 days ─────────────────────────────────────────

def test_inside_24_hours_a_reply_is_an_ordinary_one_and_after_24_hours_a_person_may_still_reply_with_the_human_agent_tag(world):
    world.connect()
    world.arrive(page_message())
    owner = world.agent()
    conv = world.db.one("select id from conversations")
    out = world.do(inbox_view.send_text, owner, conversation_id=conv, text="Inside the day")
    assert out["as_person"] is False and "tag" not in sends(world)[-1][3] and sends(world)[-1][3]["messaging_type"] == "RESPONSE"
    aged(world, "30 hours")
    out = world.do(inbox_view.send_text, owner, conversation_id=conv, text="A day and a half later", client_ref="late1")
    assert out["sent"] is True and out["as_person"] is True
    body = sends(world)[-1][3]
    assert body["messaging_type"] == "MESSAGE_TAG" and body["tag"] == "HUMAN_AGENT" and body["recipient"] == {"id": PSID}
    assert world.do(inbox_view.send_text, owner, conversation_id=conv, text="A day and a half later", client_ref="late1")["sent"] is True
    assert len(sends(world)) == 2                                                    # the retry sent nothing more


def test_after_7_days_it_is_closed_and_with_the_feature_switched_off_it_is_24_hours(world, monkeypatch):
    world.connect()
    world.arrive(page_message())
    owner = world.agent()
    conv = world.db.one("select id from conversations")
    aged(world, "8 days")
    with pytest.raises(social.SocialError, match="7 days"):
        world.do(inbox_view.send_text, owner, conversation_id=conv, text="too late")
    aged(world, "30 hours")
    monkeypatch.setenv("META_HUMAN_AGENT", "0")
    with pytest.raises(social.SocialError, match="24 hours"):
        world.do(inbox_view.send_text, owner, conversation_id=conv, text="no tag until Meta approves it")
    assert sends(world) == []


def test_meta_saying_the_app_has_no_human_agent_access_is_explained(world):
    world.connect()
    world.arrive(page_message())
    aged(world, "30 hours")
    owner = world.agent()
    conv = world.db.one("select id from conversations")
    world.meta_.fail[PAGE + "/messages"] = (10, None, "(#10) App doesn't have Human Agent Tag Access.")
    with pytest.raises(social.SocialError) as why:
        world.do(inbox_view.send_text, owner, conversation_id=conv, text="hello again")
    assert why.value.reason == "human_agent_not_approved" and "not approved" in str(why.value)


def test_the_thread_says_how_long_a_person_may_still_reply_and_the_status_says_whether_the_feature_is_on(world, monkeypatch):
    world.connect()
    world.arrive(page_message())
    owner = world.agent()
    conv = world.db.one("select id from conversations")
    assert world.do(inbox_view.thread, owner, conv)["conversation"]["reply_mode"] == "standard"
    aged(world, "30 hours")
    v = world.do(inbox_view.thread, owner, conv)["conversation"]
    assert v["reply_mode"] == "human_agent" and v["window_open"] is False and v["reply_until"] is not None
    aged(world, "9 days")
    assert world.do(inbox_view.thread, owner, conv)["conversation"]["reply_mode"] == "closed"
    assert world.do(social_status, {})["human_agent"] is True
    monkeypatch.setenv("META_HUMAN_AGENT", "off")
    assert world.do(social_status, {})["human_agent"] is False


# ── bots on these chats ─────────────────────────────────────────────────────

def _flow(world, graph=MENU, trigger=HELLO):
    world.db.q("update tenant_settings set settings = '{\"plan\": \"pro+chatbot\"}'")

    def make(cur, tid):
        fid = flows.create(cur, tid, "Menu", trigger=trigger, graph=graph)
        flows.publish(cur, tid, fid)
        flows.set_enabled(cur, tid, fid, True)
        return fid
    return world.do(make)


def test_a_flow_answers_a_messenger_chat_with_quick_replies_and_carries_on_when_one_is_tapped(world):
    world.connect()
    _flow(world)
    world.arrive(page_message(text="hello there"))
    [call] = sends(world)
    body = call[3]
    assert body["messaging_type"] == "RESPONSE" and body["recipient"] == {"id": PSID} and body["message"]["text"] == "Hi Kunal! What do you need?"
    assert body["message"]["quick_replies"] == [{"content_type": "text", "title": "Get a quote", "payload": "quote"}, {"content_type": "text", "title": "Site visit", "payload": "visit"}]
    assert world.db.q("select sender, msg_type from messages where direction = 'out'")[0] == {"sender": "bot", "msg_type": "interactive"}
    world.arrive(quick_reply("quote", "Get a quote", "m_qr_1"))
    assert sends(world)[-1][3]["message"]["text"] == "Great, we will get back to you."
    assert world.db.one("select msg_type from messages where wamid = 'm_qr_1'") == "button_reply"


def test_a_tap_on_a_button_or_an_ice_breaker_starts_a_flow_by_its_payload(world):
    world.connect()
    _flow(world, trigger={"type": "button", "payload": "ICE_QUOTE"}, graph={"entry": "a", "nodes": {"a": {"type": "send_text", "text": "Tell us what you need."}}})
    world.arrive(postback("ICE_QUOTE", "Ask for a quote", "pb_1"))
    assert sends(world)[-1][3]["message"]["text"] == "Tell us what you need."
    assert world.db.q("select text, msg_type from messages where wamid = 'pb_1'")[0] == {"text": "Ask for a quote", "msg_type": "button_reply"}


def test_a_flow_works_on_instagram_too(world):
    world.connect()
    _flow(world)
    world.arrive(ig_message(text="hello"))
    [call] = sends(world)
    body = call[3]
    assert body["recipient"] == {"id": IGSID} and body["message"]["quick_replies"][0]["payload"] == "quote"


def test_a_bot_never_replies_after_24_hours_but_a_person_may(world):
    world.connect()
    world.arrive(page_message())
    contact = world.db.one("select contact_id from conversations")
    aged(world, "30 hours")
    for sender in ("bot", "ai", "autoreply"):
        with pytest.raises(send.SendRefused) as why:
            world.do(send.enqueue_text, contact_id=contact, text="automatic", idem_key="k-" + sender, sender=sender)
        assert why.value.reason == "window_closed"
    assert sends(world) == []
    world.do(send.enqueue_text, contact_id=contact, text="by a person", idem_key="k-person", sender="agent")
    assert sends(world)[-1][3]["messaging_type"] == "MESSAGE_TAG"


def test_what_social_chats_cannot_carry_is_refused_in_words_and_the_flow_stops_cleanly(world):
    world.connect()
    world.arrive(page_message())
    contact = world.db.one("select contact_id from conversations")
    with pytest.raises(send.SendRefused) as why:
        world.do(send.enqueue_template, contact_id=contact, name="offer", idem_key="t1")
    assert why.value.reason == "not_on_channel" and "WhatsApp" in str(why.value)
    for payload in ({"type": "image", "image": {"id": "x"}}, {"type": "interactive", "interactive": {"type": "location_request_message", "body": {"text": "x"}}}):
        kind = "media" if payload["type"] == "image" else "interactive"
        with pytest.raises(send.SendRefused):
            social.to_social_message(kind, payload)
    bad = {"entry": "a", "nodes": {"a": {"type": "location_request", "text": "Share your location"}}}
    _flow(world, graph=bad, trigger={"type": "keyword", "match": "contains", "keywords": ["where"]})
    world.arrive(page_message(mid="m_w", text="where are you"))
    assert world.db.one("select state from flow_runs") in ("failed", "done") and world.db.one("select count(*) from messages where direction = 'out'") == 0


def test_a_list_becomes_quick_replies_cut_to_what_meta_allows(world):
    rows = [{"id": "r%d" % i, "title": "A very long option title number %d" % i} for i in range(15)]
    message, shown = social.to_social_message("interactive", {"type": "interactive", "interactive": {"type": "list", "body": {"text": "Pick one"},
                                                                                                      "action": {"button": "Choose", "sections": [{"title": "x", "rows": rows}]}}})
    assert shown == "Pick one" and len(message["quick_replies"]) == 13 and all(len(q["title"]) <= 20 for q in message["quick_replies"])


def test_the_same_bot_message_is_sent_once(world):
    world.connect()
    world.arrive(page_message())
    contact = world.db.one("select contact_id from conversations")
    for _ in range(2):
        world.do(send.enqueue_text, contact_id=contact, text="once", idem_key="same-key", sender="bot")
    assert len(sends(world)) == 1 and world.db.one("select count(*) from messages where message_hash = 'same-key'") == 1


def test_the_welcome_message_is_sent_to_a_new_social_chat_like_a_whatsapp_one(world):
    world.connect()
    owner = world.agent()
    world.do(inbox.save_settings, {"welcome": {"enabled": True, "text": "Thanks for writing to Asha Sweets!", "once_per_hours": 24}})
    world.arrive(page_message())
    assert sends(world)[-1][3]["message"]["text"] == "Thanks for writing to Asha Sweets!"
    assert world.db.q("select sender from messages where direction = 'out'")[0]["sender"] == "autoreply"
