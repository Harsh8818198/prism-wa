"""A satisfaction survey when a chat is resolved (trigger "resolved") and the cash-on-delivery flows.

docs/WHATSAPP_COMPETITOR_GAP.md G5 and G7: Wati and Zoko ship a survey after a chat; Zoko ships COD confirm / cancel / pay-online flows."""
import time
from datetime import datetime, timedelta, timezone

import helpers as H
import payloads as P
import psycopg2
import pytest

from prism_wa import flow_engine, flow_library, flows, inbox, reports, template_library, templates

CSAT = flow_library.get("csat_after_resolve")


# ── the rules ────────────────────────────────────────────────────────────────

def test_the_resolved_trigger_is_known_and_only_takes_person_or_any():
    assert flows.validate_trigger({"type": "resolved"}) == []
    assert flows.validate_trigger({"type": "resolved", "by": "any"}) == []
    assert flows.validate_trigger({"type": "resolved", "by": "robot"})


def test_the_new_library_flows_pass_the_rules_and_are_marked_where_a_person_must_edit():
    for key in ("csat_after_resolve", "cod_confirm_order", "cod_cancel_order", "cod_to_prepaid"):
        item = flow_library.get(key)
        assert item and flows.errors(flows.validate(item["graph"], item["trigger"])) == [], key
    assert flow_library.get("cod_cancel_order").get("needs_edit") is True          # carries a sample store address
    assert flow_library.get("csat_after_resolve")["trigger"] == {"type": "resolved", "by": "person"}


def test_the_cod_template_is_a_utility_message_with_the_three_buttons_the_flows_listen_for():
    item = template_library.get("cod_confirm_request")
    assert item["category"] == "UTILITY"
    buttons = [b["text"] for c in item["components"] if c["type"] == "BUTTONS" for b in c["buttons"]]
    assert buttons == ["Confirm order", "Cancel order", "Pay online"]
    keywords = {kw for key in ("cod_confirm_order", "cod_cancel_order", "cod_to_prepaid") for kw in flow_library.get(key)["trigger"]["keywords"]}
    assert keywords == set(buttons)
    problems = [i.code for i in templates.lint(name="cod_confirm_request", language="en_US", category=item["category"], components=item["components"])]
    assert problems == []


def test_the_console_walks_the_survey_and_the_cod_flows():
    out = flow_engine.test(CSAT["graph"], CSAT["trigger"], ["x", "5 - Excellent"], name="Asha")
    assert out["state"] == "done" and not out.get("handoff")
    low = flow_engine.test(CSAT["graph"], CSAT["trigger"], ["x", "2 - Poor"], name="Asha")
    assert low["handoff"] == "low satisfaction score"
    confirm = flow_library.get("cod_confirm_order")
    walk = flow_engine.test(confirm["graph"], confirm["trigger"], ["Confirm order"], name="Asha")
    assert walk["state"] == "done" and any("confirmed" in str(t.get("text")) for t in walk["transcript"])


# ── against a real database ──────────────────────────────────────────────────

@pytest.fixture
def world(migrated):
    tenant_id, number_id = H.onboard(migrated)
    migrated.q("insert into tenant_settings (tenant_id, settings) values (%s, '{\"plan\": \"pro+chatbot\"}')", (tenant_id,))

    class W:
        db, tid = migrated, tenant_id

        @staticmethod
        def conn():
            return psycopg2.connect(migrated.dsn)

        @classmethod
        def do(cls, fn, *a, **kw):
            conn = cls.conn()
            try:
                with conn.cursor() as cur:
                    out = fn(cur, tenant_id, *a, **kw)
                conn.commit()
                return out
            finally:
                conn.close()

        @classmethod
        def flow(cls, item, enable=True):
            def make(cur, tid):
                fid = flows.create(cur, tid, item["title"], trigger=item["trigger"], graph=item["graph"])
                flows.publish(cur, tid, fid)
                if enable:
                    flows.set_enabled(cur, tid, fid, True)
                return fid
            return cls.do(make)

        @classmethod
        def say(cls, text, wamid):
            H.deliver(migrated, P.inbound(P.text(text, wamid, ts=str(int(time.time())))))
            H.work(migrated)

        @classmethod
        def pick(cls, id_, title, wamid):
            H.deliver(migrated, P.inbound(P.list_reply(id_, title, wamid, ts=str(int(time.time())))))
            H.work(migrated)

        @classmethod
        def owner(cls):
            return cls.do(inbox.ensure_agent, "seat-owner", "Owner")

        @classmethod
        def conv(cls):
            return migrated.one("select id from conversations")

        @classmethod
        def resolve(cls, auto=False):
            owner = cls.owner()
            conv = cls.conv()
            cls.do(inbox.resolve, conv, None if auto else owner["id"], auto=auto)
            H.work(migrated)

        @classmethod
        def sent(cls):
            return migrated.q("select kind, payload from outbox order by created_at, id")

        @classmethod
        def status(cls):
            return migrated.one("select status from conversations")
    return W


def _survey_sent(world):
    return [r for r in world.sent() if r["kind"] == "interactive" and r["payload"]["interactive"]["type"] == "list"]


def test_a_person_resolving_a_chat_sends_the_survey_and_the_chat_stays_closed_while_they_answer(world):
    world.flow(CSAT)
    world.say("my parcel is late", "wamid.S1")
    assert _survey_sent(world) == []
    world.resolve()
    sent = _survey_sent(world)
    assert len(sent) == 1
    assert [r["id"] for r in sent[0]["payload"]["interactive"]["action"]["sections"][0]["rows"]] == ["c5", "c4", "c3", "c2", "c1"]
    assert world.status() == "closed"
    world.pick("c4", "4 - Good", "wamid.S2")
    assert world.status() == "closed"                                         # a "4" is not a new question
    assert world.db.one("select value #>> '{}' from contact_attributes where key = 'CSAT'") == "4"
    assert world.sent()[-1]["payload"]["text"]["body"].startswith("Thank you")


def test_a_low_score_is_tagged_and_goes_to_a_person_which_reopens_the_chat(world):
    world.flow(CSAT)
    world.say("my parcel is late", "wamid.S1")
    world.resolve()
    world.pick("c1", "1 - Very poor", "wamid.S2")
    assert "unhappy-csat" in world.db.one("select tags from contacts")
    assert world.status() == "requesting"


def test_a_chat_the_system_closed_gets_no_survey_unless_the_flow_says_any(world):
    world.flow(CSAT)
    world.say("hi", "wamid.S1")
    world.resolve(auto=True)
    assert _survey_sent(world) == []
    item = dict(CSAT, trigger={"type": "resolved", "by": "any"}, key="csat_any")
    world.db.q("delete from flows")
    world.flow(item)
    world.say("hello again", "wamid.S3")
    world.resolve(auto=True)
    assert len(_survey_sent(world)) == 1


def test_no_survey_when_the_window_is_closed_or_the_customer_opted_out(world):
    world.flow(CSAT)
    world.say("hi", "wamid.S1")
    world.db.q("update conversations set last_inbound_at = %s", (datetime.now(timezone.utc) - timedelta(hours=30),))
    world.resolve()
    assert _survey_sent(world) == []
    world.say("hi again", "wamid.S2")
    world.db.q("update contacts set opt_out = true")
    world.resolve()
    assert _survey_sent(world) == []


def test_a_workspace_without_the_survey_flow_resolves_exactly_as_before(world):
    world.say("hi", "wamid.S1")
    before = len(world.sent())
    world.resolve()
    assert world.status() == "closed" and len(world.sent()) == before


def test_the_dashboard_averages_the_scores_given_in_the_range(world):
    world.flow(CSAT)
    for n, (cid, title, score) in enumerate([("c5", "5 - Excellent", 5), ("c3", "3 - Okay", 3)]):
        world.say("hello %d" % n, "wamid.A%d" % n)
        world.resolve()
        world.pick(cid, title, "wamid.B%d" % n)
        break
    got = world.do(reports.csat)
    assert got["count"] == 1 and got["average"] == 5.0 and got["by_score"]["5"] == 1 and got["happy_pct"] == 100.0
    world.db.q("update contact_attributes set value = '\"not a score\"' where key = 'CSAT'")
    assert world.do(reports.csat)["count"] == 0
    assert "csat" in world.do(reports.dashboard)


def test_tapping_confirm_order_marks_the_order_confirmed(world):
    world.flow(flow_library.get("cod_confirm_order"))
    world.say("Confirm order", "wamid.C1")
    assert world.db.one("select value #>> '{}' from contact_attributes where key = 'CODStatus'") == "confirmed"
    assert "cod-confirmed" in world.db.one("select tags from contacts")
    assert "dispatched" in world.sent()[-1]["payload"]["text"]["body"]
