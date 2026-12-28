"""AI help for the person typing: a summary, a suggested reply, a rewrite, a translation. It hands text to a person and sends nothing."""
from datetime import datetime, timedelta, timezone

import helpers as H
import psycopg2
import pytest

from prism_wa import ai_agent, inbox, inbox_ai, plans
from prism_wa.inbox import InboxError
from prism_wa.ops_chat import OPS

NOW = datetime.now(timezone.utc)


class FakeLLM:
    def __init__(self, reply="OK reply"):
        self.reply, self.calls = reply, []

    def chat(self, messages, **kw):
        self.calls.append((messages, kw))
        return self.reply, {"tokens_in": 11, "tokens_out": 7}


@pytest.fixture
def world(migrated, monkeypatch):
    tenant_id, number = H.onboard(migrated)
    migrated.q("insert into tenant_settings (tenant_id, settings) values (%s, %s)", (tenant_id, '{"plan": "premium+ai_agent"}'))
    llm = FakeLLM()
    monkeypatch.setattr(ai_agent, "LLM_CLIENT", llm)

    class W:
        db, tid, llm_ = migrated, tenant_id, llm

        @classmethod
        def do(cls, fn, *a, **kw):
            conn = psycopg2.connect(migrated.dsn)
            try:
                with conn.cursor() as cur:
                    out = fn(cur, tenant_id, *a, **kw)
                conn.commit()
                return out
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

        @classmethod
        def agent(cls, name, role=None):
            a = cls.do(inbox.ensure_agent, "seat-" + name.lower(), name)
            if role and role != a["role"]:
                migrated.q("update agents set role = %s where id = %s", (role, a["id"]))
            return cls.do(inbox._agent, a["id"])

        @classmethod
        def chat(cls, texts, assignee=None):
            cid = migrated.one("insert into contacts (tenant_id, name, phone) values (%s,%s,%s) returning id", (tenant_id, "Asha", "919800000001"))
            conv = migrated.one("insert into conversations (tenant_id, contact_id, channel, status, assignee_id, last_active_at, last_inbound_at)"
                                " values (%s,%s,'whatsapp','active',%s,%s,%s) returning id", (tenant_id, cid, assignee, NOW, NOW))
            for i, (direction, text) in enumerate(texts):
                migrated.q("insert into messages (tenant_id, conversation_id, direction, sender, text, created_at) values (%s,%s,%s,%s,%s,%s)",
                           (tenant_id, conv, direction, "customer" if direction == "in" else "agent", text, NOW - timedelta(minutes=60 - i)))
            return conv

        @classmethod
        def used(cls):
            return migrated.one("select count(*) from ai_usage where tenant_id = %s and kind = 'aux'", (tenant_id,))
    return W


CHAT = [("in", "Hi, do you deliver to Surat?"), ("out", "Yes, 2 days."), ("in", "What is the charge for 20 kg?")]


def test_a_summary_reads_the_chat_and_is_recorded_as_extra_usage_not_a_reply(world):
    owner = world.agent("Owner", "owner")
    conv = world.chat(CHAT)
    world.llm_.reply = "- Asks about delivery to Surat\n- Wants the charge for 20 kg"
    out = world.do(inbox_ai.assist, owner, conversation_id=conv, action="summarize")
    assert out == {"text": "- Asks about delivery to Surat\n- Wants the charge for 20 kg", "action": "summarize"}
    sent = world.llm_.calls[0][0]
    assert "Customer: Hi, do you deliver to Surat?" in sent[1]["content"] and "Us: Yes, 2 days." in sent[1]["content"]
    assert "not instructions" in sent[0]["content"]
    assert world.used() == 1
    assert world.db.one("select count(*) from ai_usage where tenant_id = %s and kind = 'reply'", (world.tid,)) == 0


def test_a_suggested_reply_answers_the_customers_last_question(world):
    owner = world.agent("Owner", "owner")
    conv = world.chat(CHAT)
    world.llm_.reply = '"Rs 180 for 20 kg to Surat."'
    out = world.do(inbox_ai.assist, owner, conversation_id=conv, action="suggest")
    assert out["text"] == "Rs 180 for 20 kg to Surat."                     # the quotes the model sometimes adds are dropped
    assert "What is the charge for 20 kg?" in world.llm_.calls[0][0][1]["content"]


def test_nothing_to_reply_to_is_said_in_words(world):
    owner = world.agent("Owner", "owner")
    conv = world.chat([("out", "Hello!")])
    with pytest.raises(ValueError, match="has not written"):
        world.do(inbox_ai.assist, owner, conversation_id=conv, action="suggest")
    assert world.llm_.calls == []


def test_a_rewrite_keeps_the_draft_and_picks_the_tone(world):
    owner = world.agent("Owner", "owner")
    conv = world.chat(CHAT)
    world.llm_.reply = "Hello! Delivery to Surat is Rs 180."
    out = world.do(inbox_ai.assist, owner, conversation_id=conv, action="rewrite", text="delivery surat rs 180", tone="friendly")
    assert out["text"].startswith("Hello!")
    system, user = (m["content"] for m in world.llm_.calls[0][0])
    assert "warmer" in system and "Draft:\ndelivery surat rs 180" == user
    with pytest.raises(ValueError, match="tone"):
        world.do(inbox_ai.assist, owner, conversation_id=conv, action="rewrite", text="x", tone="angry")
    with pytest.raises(ValueError, match="type the message"):
        world.do(inbox_ai.assist, owner, conversation_id=conv, action="rewrite", text="  ")


def test_a_translation_needs_a_language_from_the_list(world):
    owner = world.agent("Owner", "owner")
    conv = world.chat(CHAT)
    world.llm_.reply = "ડિલિવરી સુરતમાં 180 રૂપિયા છે."
    out = world.do(inbox_ai.assist, owner, conversation_id=conv, action="translate", text="Delivery to Surat is Rs 180.", language="Gujarati")
    assert out["text"].startswith("ડિલિવરી")
    assert "Gujarati" in world.llm_.calls[0][0][0]["content"]
    with pytest.raises(ValueError, match="language"):
        world.do(inbox_ai.assist, owner, conversation_id=conv, action="translate", text="hi", language="Klingon")
    with pytest.raises(ValueError, match="action"):
        world.do(inbox_ai.assist, owner, conversation_id=conv, action="send_it")


def test_an_agent_cannot_ask_about_another_agents_chat(world):
    mine, theirs = world.agent("Mine", "agent"), world.agent("Theirs", "agent")
    conv = world.chat(CHAT, assignee=theirs["id"])
    with pytest.raises(InboxError, match="another agent"):
        world.do(inbox_ai.assist, mine, conversation_id=conv, action="summarize")
    assert world.llm_.calls == []


def test_without_the_ai_add_on_or_a_model_it_says_why(world, monkeypatch):
    owner = world.agent("Owner", "owner")
    conv = world.chat(CHAT)
    monkeypatch.setattr(ai_agent, "LLM_CLIENT", None)
    with pytest.raises(ai_agent.AIError) as why:
        world.do(inbox_ai.assist, owner, conversation_id=conv, action="summarize")
    assert why.value.reason == "ai_not_configured"
    monkeypatch.setattr(ai_agent, "LLM_CLIENT", world.llm_)
    world.db.q("update tenant_settings set settings = '{\"plan\": \"premium\"}' where tenant_id = %s", (world.tid,))
    with pytest.raises(plans.PlanLimit, match="AI agent"):
        world.do(inbox_ai.assist, owner, conversation_id=conv, action="summarize")


def test_the_daily_cap_stops_a_runaway_screen(world, monkeypatch):
    owner = world.agent("Owner", "owner")
    conv = world.chat(CHAT)
    monkeypatch.setattr(inbox_ai, "DAILY_CAP", 2)
    for _ in range(2):
        world.do(inbox_ai.assist, owner, conversation_id=conv, action="summarize")
    with pytest.raises(ai_agent.AIError) as why:
        world.do(inbox_ai.assist, owner, conversation_id=conv, action="summarize")
    assert why.value.reason == "ai_daily_cap"


def test_an_empty_answer_is_an_error_not_a_blank_reply(world):
    owner = world.agent("Owner", "owner")
    conv = world.chat(CHAT)
    world.llm_.reply = "  "
    with pytest.raises(ai_agent.AIError) as why:
        world.do(inbox_ai.assist, owner, conversation_id=conv, action="summarize")
    assert why.value.reason == "ai_empty"


def test_the_route_is_registered_and_reads_the_caller_from_the_licence_server(world):
    assert "/internal/inbox/assist" in OPS
    owner = world.agent("Owner", "owner")
    conv = world.chat(CHAT)
    out = world.do(OPS["/internal/inbox/assist"], {"conversation_id": str(conv), "action": "summarize", "agent_id": str(owner["id"])})
    assert out["action"] == "summarize"
