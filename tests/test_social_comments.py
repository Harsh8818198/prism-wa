"""Comment to DM (Instagram comments, Facebook Page comments): rules, matching, the private message and the public answer.

Against the fake Meta of test_social.py. Nothing here has run against Meta itself."""
import time

import pytest

from prism_wa import inbox, ops, ops_social, social, social_comments, social_events
from test_social import FakeMeta, IG, IGSID, PAGE, PSID, page_message, world   # noqa: F401  (world is the fixture)

MEDIA = "17900000000000001"


def ig_comment(text="What is the price?", comment_id="c1", who=IGSID, username="ravi.s", media=MEDIA, parent=None, account=IG, field="comments"):
    value = {"id": comment_id, "from": {"id": who, "username": username}, "text": text, "media": {"id": media, "media_product_type": "REELS"}}
    if parent:
        value["parent_id"] = parent
    return {"object": "instagram", "entry": [{"id": account, "time": int(time.time()), "changes": [{"field": field, "value": value}]}]}


def fb_comment(text="price please", comment_id="fbc1", post="104_555", who="7001", name="Kunal Desai", verb="add", item="comment", parent=None):
    value = {"item": item, "verb": verb, "comment_id": comment_id, "post_id": post, "parent_id": parent or post, "from": {"id": who, "name": name}, "message": text,
             "created_time": int(time.time())}
    return {"object": "page", "entry": [{"id": PAGE, "time": int(time.time()), "changes": [{"field": "feed", "value": value}]}]}


RULE = {"name": "Price", "channel": "instagram", "match_mode": "keywords", "keywords": ["price", "rate"], "dm_text": "Hi {{first_name}}, the price is Rs 450.",
        "reply_texts": ["Sent you a DM!"], "max_per_hour": 100}


# ── reading the webhooks and the rules (no database) ─────────────────────────

def test_an_instagram_comment_and_a_page_comment_are_read():
    [e] = social_events.normalise(ig_comment())
    assert (e.kind, e.channel, e.account_id, e.sender_id, e.text, e.wamid, e.reply_to, e.username) == ("social_comment", "instagram", IG, IGSID, "What is the price?", "c1", MEDIA, "ravi.s")
    assert social_events.normalise(ig_comment(field="live_comments"))[0].channel == "instagram"
    [f] = social_events.normalise(fb_comment())
    assert (f.channel, f.account_id, f.sender_id, f.wamid, f.reply_to, f.profile_name) == ("messenger", PAGE, "7001", "fbc1", "104_555", "Kunal Desai")


def test_replies_the_accounts_own_comments_and_other_page_activity_are_ignored():
    assert social_events.normalise(ig_comment(parent="c0")) == []                       # an answer under someone's comment
    assert social_events.normalise(ig_comment(who=IG)) == []                            # the account's own comment
    assert social_events.normalise(fb_comment(parent="104_555_77")) == []               # a Facebook reply to a comment
    assert social_events.normalise(fb_comment(verb="edited")) == [] and social_events.normalise(fb_comment(verb="remove")) == []
    assert social_events.normalise(fb_comment(item="reaction")) == []


def test_matching_looks_for_words_and_leaves_out_others():
    rule = social_comments.check_rule({**RULE, "exclude_words": ["free"]})
    assert social_comments.matches(rule, "What is the PRICE?") and social_comments.matches(rule, "rate for 20 pcs") and not social_comments.matches(rule, "lovely pictures")
    assert not social_comments.matches(rule, "price? is it free")
    any_rule = social_comments.check_rule({**RULE, "match_mode": "any", "keywords": []})
    assert social_comments.matches(any_rule, "anything at all") and not social_comments.matches({**any_rule, "exclude_words": ["spam"]}, "this is spam")


@pytest.mark.parametrize("change,why", [({"name": "  "}, "name"), ({"channel": "twitter"}, "Instagram or Facebook"), ({"match_mode": "sometimes"}, "every comment"),
                                        ({"keywords": []}, "words a comment must contain"), ({"dm_text": "", "reply_texts": []}, "private message, a public answer"),
                                        ({"dm_text": "x" * 1001}, "1,000"), ({"max_per_hour": 0}, "between 1 and 750"), ({"max_per_hour": 751}, "750"),
                                        ({"reply_texts": ["a"] * 6}, "up to 5")])
def test_a_rule_is_checked_in_words(change, why):
    with pytest.raises(social_comments.CommentError, match=why):
        social_comments.check_rule({**RULE, **change})


# ── against a real database ──────────────────────────────────────────────────

def _rule(world, **change):
    world.db.q("update tenant_settings set settings = '{\"plan\": \"pro+chatbot\"}'")
    return world.do(social_comments.save_rule, {**RULE, **change})


def calls_to(world, suffix):
    return [c for c in world.meta_.calls if c[0] == "POST" and c[1].endswith(suffix)]


def test_a_matching_instagram_comment_gets_a_private_message_and_a_public_answer(world):
    world.connect()
    _rule(world)
    world.arrive(ig_comment())
    [dm] = [c for c in calls_to(world, "/messages") if c[3].get("recipient", {}).get("comment_id")]
    assert dm[1] == PAGE + "/messages" and dm[3] == {"recipient": {"comment_id": "c1"}, "message": {"text": "Hi ravi.s, the price is Rs 450."}} and dm[2] == "Bearer " + world.meta_.page_token
    [pub] = calls_to(world, "/replies")
    assert pub[1] == "c1/replies" and pub[3] == {"message": "Sent you a DM!"}
    row = world.db.q("select status, commenter_name, post_id, text from comment_log")[0]
    assert (row["status"], row["commenter_name"], row["post_id"]) == ("sent", "ravi.s", MEDIA)


def test_a_comment_that_fits_no_rule_is_left_alone_and_is_not_even_logged(world):
    world.connect()
    _rule(world)
    world.arrive(ig_comment(text="beautiful photo!"))
    assert calls_to(world, "/messages") == [] and world.db.one("select count(*) from comment_log") == 0


def test_the_same_comment_delivered_twice_is_answered_once(world):
    world.connect()
    _rule(world)
    world.arrive(ig_comment())
    world.arrive(ig_comment())
    assert len([c for c in calls_to(world, "/messages") if c[3]["recipient"].get("comment_id")]) == 1 and world.db.one("select count(*) from comment_log") == 1


def test_a_person_gets_one_private_message_per_post_but_one_for_another_post(world):
    world.connect()
    _rule(world, reply_texts=[])
    world.arrive(ig_comment(comment_id="c1"))
    world.arrive(ig_comment(comment_id="c2", text="and the rate for 10?"))
    world.arrive(ig_comment(comment_id="c3", media="17900000000000002"))
    assert world.db.q("select comment_id, status from comment_log order by at, comment_id") == [{"comment_id": "c1", "status": "sent"}, {"comment_id": "c2", "status": "skipped"},
                                                                                                   {"comment_id": "c3", "status": "sent"}]
    assert "already got a message" in world.db.one("select reason from comment_log where comment_id = 'c2'")


def test_the_hourly_limit_stops_a_rule(world):
    world.connect()
    _rule(world, max_per_hour=1, reply_texts=[])
    world.arrive(ig_comment(comment_id="c1", who="9001"))
    world.arrive(ig_comment(comment_id="c2", who="9002"))
    assert world.db.one("select status from comment_log where comment_id = 'c2'") == "skipped" and "hourly" in world.db.one("select reason from comment_log where comment_id = 'c2'")


def test_a_facebook_page_comment_is_answered_through_the_page_and_under_the_comment(world):
    world.connect()
    _rule(world, channel="messenger", keywords=["price"], dm_text="Hello {{first_name}}! The price is Rs 450.", reply_texts=["Please check your messages."])
    world.arrive(fb_comment())
    [dm] = [c for c in calls_to(world, "/messages") if c[3]["recipient"].get("comment_id")]
    assert dm[3]["recipient"] == {"comment_id": "fbc1"} and dm[3]["message"]["text"] == "Hello Kunal! The price is Rs 450."
    assert calls_to(world, "/comments")[0][1] == "fbc1/comments"


def test_when_the_private_message_fails_the_public_answer_still_goes_and_it_is_logged_in_words(world):
    world.connect()
    _rule(world)
    world.meta_.fail[PAGE + "/messages"] = (10, None, "(#10) App doesn't have Human Agent Tag Access.")
    world.arrive(ig_comment())
    row = world.db.q("select status, reason from comment_log")[0]
    assert row["status"] == "replied" and "private message" in row["reason"] and calls_to(world, "/replies")


def test_when_nothing_could_be_sent_it_is_a_failure_in_the_log(world):
    world.connect()
    _rule(world)
    world.meta_.fail[PAGE + "/messages"] = (100, None, "There is already a private reply to this comment")
    world.meta_.fail["c1/replies"] = (200, None, "Permissions error")
    world.arrive(ig_comment())
    assert world.db.one("select status from comment_log") == "failed"


def test_a_switched_off_rule_another_accounts_rule_and_a_plan_without_the_add_on_do_nothing(world):
    world.connect()
    rule = _rule(world)
    world.do(social_comments.set_enabled, rule["id"], False)
    world.arrive(ig_comment(comment_id="d1"))
    assert calls_to(world, "/messages") == []
    world.do(social_comments.set_enabled, rule["id"], True)
    world.db.q("update tenant_settings set settings = '{\"plan\": \"pro\"}'")
    world.arrive(ig_comment(comment_id="d2"))
    assert calls_to(world, "/messages") == []
    world.db.q("update tenant_settings set settings = '{\"plan\": \"pro+chatbot\"}'")
    mess = world.db.one("select id from social_accounts where kind = 'messenger'")
    with pytest.raises(social_comments.CommentError, match="not connected here"):
        world.do(social_comments.save_rule, {**RULE, "account_id": str(mess)})        # an Instagram rule cannot point at the Facebook account


def test_the_private_message_appears_in_the_chat_when_meta_echoes_it_and_the_customers_answer_gets_a_flow(world):
    world.connect()
    _rule(world, reply_texts=[])
    world.arrive(ig_comment())
    # Meta tells us about the message we sent (an echo naming the customer by their messaging id)
    ts = int(time.time() * 1000)
    world.arrive({"object": "instagram", "entry": [{"id": IG, "time": ts, "messaging": [{"sender": {"id": IG}, "recipient": {"id": IGSID}, "timestamp": ts,
                                                                                         "message": {"mid": "echo_dm_1", "text": "Hi ravi.s, the price is Rs 450.", "is_echo": True}}]}]})
    assert world.db.q("select direction, text from messages")[0] == {"direction": "out", "text": "Hi ravi.s, the price is Rs 450."}
    assert world.db.one("select channel from conversations") == "instagram"


def test_the_rule_routes_save_list_test_switch_and_delete_and_agents_cannot_change_rules(world):
    world.connect()
    world.db.q("update tenant_settings set settings = '{\"plan\": \"pro+chatbot\"}'")
    owner, agent = world.agent("Owner", "owner"), world.agent("Staff", "agent")
    assert set(ops_social.OPS) <= set(ops.CURSOR_OPS)
    saved = world.do(ops_social.OPS["/internal/social/comments/save"], {"rule": RULE, "by_agent_id": str(owner["id"])})["rule"]
    assert saved["name"] == "Price" and saved["keywords"] == ["price", "rate"]
    assert [r["name"] for r in world.do(ops_social.OPS["/internal/social/comments/rules"], {})["rules"]] == ["Price"]
    assert world.do(ops_social.OPS["/internal/social/comments/test"], {"rule": RULE, "text": "price?"})["matches"] is True
    with pytest.raises(inbox.InboxError):
        world.do(ops_social.OPS["/internal/social/comments/save"], {"rule": RULE, "by_agent_id": str(agent["id"])})
    world.do(ops_social.OPS["/internal/social/comments/set_enabled"], {"rule_id": str(saved["id"]), "enabled": False, "by_agent_id": str(owner["id"])})
    assert world.db.one("select enabled from comment_rules") is False
    world.arrive(ig_comment())
    world.do(ops_social.OPS["/internal/social/comments/delete"], {"rule_id": str(saved["id"]), "by_agent_id": str(owner["id"])})
    assert world.db.one("select count(*) from comment_rules") == 0 and world.db.one("select count(*) from comment_log") == 0
    assert ops._answer_for(social_comments.CommentError("unknown_rule", "x"))[0] == 404 and ops._answer_for(social_comments.CommentError("bad_name", "x"))[0] == 400
    assert world.do(ops_social.OPS["/internal/social/comments/log"], {})["log"] == []
