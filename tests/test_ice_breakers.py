"""Ice breakers on Instagram and Messenger, and the ad a chat came from (28-Dec-2026). Against the same fake Meta as test_social.py: nothing here has run against Meta."""
import json
import time

import pytest

from prism_wa import ops, ops_social, social, social_events, social_ice_breakers as ice
from prism_wa.graph import Graph
from test_social import FakeMeta, IG, IGSID, PAGE, PSID, ig_message, page_message, world   # noqa: F401  (world is the fixture)


class Profile:
    """The Page's messenger_profile endpoint, which the shared fake does not know."""

    def __init__(self, inner):
        self.inner, self.calls, self.fail = inner, [], None

    def __call__(self, method, url, body, headers):
        if "messenger_profile" in url:
            self.calls.append((method, url, json.loads(body) if body else None, headers.get("Authorization", "")))
            if self.fail:
                return 400, json.dumps({"error": {"message": self.fail, "code": 100}}).encode()
            return 200, b'{"result": "success"}'
        return self.inner(method, url, body, headers)


@pytest.fixture
def w(world):
    profile = Profile(world.meta_)
    social.configure(graph=Graph(profile), vault=social.VAULT)
    world.profile = profile
    world.accounts = {a["kind"]: a for a in world.connect()}
    return world


def postback(payload, title, mid, psid=PSID, *, channel="page"):
    ts = int(time.time() * 1000)
    me = PAGE if channel == "page" else IG
    return {"object": channel, "entry": [{"id": me, "time": ts, "messaging": [{"sender": {"id": psid}, "recipient": {"id": me}, "timestamp": ts,
                                                                                 "postback": {"mid": mid, "title": title, "payload": payload}}]}]}


def sends(world, account=PAGE):
    return [c for c in world.meta_.calls if c[0] == "POST" and c[1] == account + "/messages"]


# ── the rules (no database) ──────────────────────────────────────────────────

def test_questions_are_trimmed_numbered_and_limited():
    got = ice.clean([{"question": "  What are your   hours? ", "reply": " 9 to 6. "}, "Do you deliver?", {"question": ""}])
    assert [(g["question"], g["reply"]) for g in got] == [("What are your hours?", "9 to 6."), ("Do you deliver?", "")]
    assert all(len(g["id"]) == 8 for g in got) and got[0]["id"] != got[1]["id"]
    again = ice.clean([{**got[0], "question": "Opening hours?"}])
    assert again[0]["id"] == got[0]["id"]                                           # an old question keeps its id, so an old tap still finds its answer
    for bad, reason in (([f"q{i}" for i in range(5)], "too_many"), (["x" * 81], "too_long"), (["Hi", "hi"], "duplicate"), ([{"question": "ok", "reply": "r" * 1001}], "too_long"), ("no", "bad_items")):
        with pytest.raises(ice.IceBreakerError) as e:
            ice.clean(bad)
        assert e.value.reason == reason


def test_the_ad_referral_is_read_from_a_message_and_only_when_it_is_an_ad():
    ts = int(time.time() * 1000)
    payload = {"object": "instagram", "entry": [{"id": IG, "time": ts, "messaging": [{"sender": {"id": IGSID}, "recipient": {"id": IG}, "timestamp": ts, "message": {
        "mid": "ig_ad_1", "text": "Price?", "referral": {"source": "ADS", "ad_id": "6012345", "ref": "diwali", "type": "OPEN_THREAD", "ads_context_data": {"ad_title": "Gift boxes"}}}}]}]}
    [ev] = social_events.normalise(payload)
    assert ev.referral == {"source": "ADS", "ad_id": "6012345", "ref": "diwali", "ad_title": "Gift boxes"}
    payload["entry"][0]["messaging"][0]["message"]["referral"] = {"source": "SHORTLINK", "ref": "x"}
    assert social_events.normalise(payload)[0].referral == {}
    assert social_events.normalise(ig_message())[0].referral == {}


def test_the_routes_are_registered_and_their_errors_have_words():
    assert {"get", "save", "clear"} <= {r.rsplit("/", 1)[1] for r in ops_social.OPS if "ice_breakers" in r}
    assert set(ops_social.OPS) <= set(ops.CURSOR_OPS)
    assert ops._answer_for(ice.IceBreakerError("too_many", "x"))[0] == 400 and ops._answer_for(ice.IceBreakerError("unknown_account", "x"))[0] == 404
    assert ops._answer_for(ice.IceBreakerError("meta_refused", "x"))[0] == 502


# ── against a real database ──────────────────────────────────────────────────

def test_saving_for_instagram_sends_the_documented_request_and_keeps_what_meta_accepted(w):
    acct = w.accounts["instagram"]
    got = w.do(ice.save, acct["id"], [{"question": "Price of the gift box?", "reply": "Our gift box is Rs 500."}, "Do you deliver to Surat?"])
    [(method, url, body, auth)] = w.profile.calls
    assert method == "POST" and "me/messenger_profile" in url and "platform=instagram" in url and auth == "Bearer " + w.meta_.page_token
    assert body["platform"] == "instagram"
    [group] = body["ice_breakers"]
    assert group["locale"] == "default" and [c["question"] for c in group["call_to_actions"]] == ["Price of the gift box?", "Do you deliver to Surat?"]
    assert all(c["payload"].startswith("ib:") and len(c["payload"]) == 11 for c in group["call_to_actions"])
    assert [i["question"] for i in got["items"]] == ["Price of the gift box?", "Do you deliver to Surat?"] and got["synced_at"] is not None
    assert w.do(ice.get, acct["id"])["items"][0]["reply"] == "Our gift box is Rs 500."


def test_messenger_uses_the_same_call_without_the_platform_and_a_refusal_keeps_nothing(w):
    acct = w.accounts["messenger"]
    w.do(ice.save, acct["id"], ["Opening hours?"])
    _m, url, body, _a = w.profile.calls[-1]
    assert "platform" not in url and "platform" not in body
    w.profile.fail = "Invalid question"
    with pytest.raises(ice.IceBreakerError, match="Invalid question") as e:
        w.do(ice.save, acct["id"], ["Something else?"])
    assert e.value.reason == "meta_refused"
    assert [i["question"] for i in w.do(ice.get, acct["id"])["items"]] == ["Opening hours?"]


def test_clearing_takes_them_off_meta_and_saving_nothing_clears(w):
    acct = w.accounts["instagram"]
    w.do(ice.save, acct["id"], ["Hi?"])
    w.profile.calls.clear()
    got = w.do(ice.save, acct["id"], [])
    [(method, _url, body, _a)] = w.profile.calls
    assert method == "DELETE" and body["fields"] == ["ice_breakers"] and body["platform"] == "instagram"
    assert got["items"] == [] and got["synced_at"] is None
    w.profile.calls.clear()
    w.do(ice.clear, acct["id"])
    assert w.profile.calls == []                                                     # nothing was set, so nothing is asked of Meta


def test_an_account_of_another_workspace_or_a_missing_one_is_refused(w):
    with pytest.raises(ice.IceBreakerError) as e:
        w.do(ice.get, "00000000-0000-0000-0000-000000000000")
    assert e.value.reason == "unknown_account"


def test_a_tap_with_a_ready_answer_sends_it_at_once_and_no_bot_answers_over_it(w):
    acct = w.accounts["messenger"]
    saved = w.do(ice.save, acct["id"], [{"question": "Opening hours?", "reply": "We are open 9 to 6, every day."}])
    payload = ice.PREFIX + saved["items"][0]["id"]
    w.arrive(postback(payload, "Opening hours?", "pb_ib_1"))
    assert sends(w)[-1][3]["message"]["text"] == "We are open 9 to 6, every day."
    assert w.db.q("select text, msg_type from messages where wamid = 'pb_ib_1'")[0] == {"text": "Opening hours?", "msg_type": "button_reply"}
    assert w.db.q("select sender from messages where direction = 'out'")[0]["sender"] == "autoreply"


def test_a_tap_with_no_ready_answer_goes_on_to_the_flows_and_the_agent_like_any_message(w):
    acct = w.accounts["instagram"]
    saved = w.do(ice.save, acct["id"], ["Price of the gift box?"])
    w.arrive(postback(ice.PREFIX + saved["items"][0]["id"], "Price of the gift box?", "pb_ib_2", IGSID, channel="instagram"))
    assert w.db.q("select text, msg_type from messages where wamid = 'pb_ib_2'")[0] == {"text": "Price of the gift box?", "msg_type": "button_reply"}
    assert sends(w, IG) == []                                                        # no flow and no agent here: nothing answers, and nothing breaks


def test_a_tap_is_not_answered_when_a_person_has_the_chat_and_an_unknown_payload_is_ignored(w):
    acct = w.accounts["messenger"]
    saved = w.do(ice.save, acct["id"], [{"question": "Opening hours?", "reply": "9 to 6."}])
    w.arrive(page_message(mid="m1", text="hello"))
    w.db.q("update conversations set status = 'requesting'")
    w.arrive(postback(ice.PREFIX + saved["items"][0]["id"], "Opening hours?", "pb_ib_3"))
    w.arrive(postback("ib:deadbeef", "Gone", "pb_ib_4"))
    assert [c for c in sends(w) if c[3]["message"].get("text") == "9 to 6."] == []


def test_a_chat_that_came_from_an_ad_is_counted_as_one_and_tagged(w):
    w.connect()
    ts = int(time.time() * 1000)
    ad = {"object": "instagram", "entry": [{"id": IG, "time": ts, "messaging": [{"sender": {"id": IGSID}, "recipient": {"id": IG}, "timestamp": ts, "message": {
        "mid": "ig_ad_9", "text": "Price?", "referral": {"source": "ADS", "ad_id": "6012345", "ads_context_data": {"ad_title": "Gift boxes"}}}}]}]}
    w.arrive(ad)
    row = w.db.q("select source_first_seen, first_msg_tag from contacts where name like 'Instagram%%' or name = 'Ravi Shah'")[0]
    assert row == {"source_first_seen": "instagram_ad", "first_msg_tag": "ad:6012345"}
    w.arrive(page_message(mid="m_plain", text="hello", psid="7001"))
    plain = w.db.q("select source_first_seen, first_msg_tag from contacts where source_first_seen = 'messenger'")[0]
    assert plain["first_msg_tag"] is None


# ── the persistent menu ──────────────────────────────────────────────────────

def test_menu_entries_are_checked_numbered_and_limited():
    from prism_wa import social_menu as menu
    got = menu.clean([{"title": " Opening  hours ", "kind": "reply", "reply": "9 to 6"}, {"title": "Shop now", "url": "https://shop.example.in"}, {"title": ""}])
    assert [(g["title"], g["kind"]) for g in got] == [("Opening hours", "reply"), ("Shop now", "link")] and got[1]["url"] == "https://shop.example.in"
    for bad, reason in (([{"title": "t" * 31, "kind": "reply", "reply": "x"}], "too_long"), ([{"title": "A", "url": "http://x.example"}], "bad_link"), ([{"title": "A", "kind": "reply"}], "reply_required"),
                        ([{"title": "A", "kind": "reply", "reply": "x"}, {"title": "a", "kind": "reply", "reply": "y"}], "duplicate"), ([{"title": "A", "kind": "nope"}], "bad_kind"),
                        ([{"title": "t%d" % i, "kind": "reply", "reply": "x"} for i in range(6)], "too_many"), ("x", "bad_items")):
        with pytest.raises(ice.IceBreakerError) as e:
            menu.clean(bad)
        assert e.value.reason == reason


def test_the_menu_is_sent_as_postbacks_and_links_and_composer_input_is_only_for_messenger(w):
    from prism_wa import social_menu as menu
    items = [{"title": "Opening hours", "kind": "reply", "reply": "9 to 6"}, {"title": "Shop now", "url": "https://shop.example.in"}]
    w.do(menu.save, w.accounts["instagram"]["id"], items)
    _m, url, body, auth = w.profile.calls[-1]
    assert "platform=instagram" in url and auth == "Bearer " + w.meta_.page_token
    [group] = body["persistent_menu"]
    assert group["locale"] == "default" and "composer_input_disabled" not in group
    assert group["call_to_actions"][0]["type"] == "postback" and group["call_to_actions"][0]["payload"].startswith("pm:") and group["call_to_actions"][0]["title"] == "Opening hours"
    assert group["call_to_actions"][1] == {"type": "web_url", "title": "Shop now", "url": "https://shop.example.in"}
    w.do(menu.save, w.accounts["messenger"]["id"], items)
    assert w.profile.calls[-1][2]["persistent_menu"][0]["composer_input_disabled"] is False and "platform" not in w.profile.calls[-1][1]
    got = w.do(menu.get, w.accounts["instagram"]["id"])
    assert len(got["items"]) == 2 and got["synced_at"] is not None


def test_clearing_the_menu_asks_meta_once_and_a_refusal_keeps_the_old_menu(w):
    from prism_wa import social_menu as menu
    acct = w.accounts["messenger"]["id"]
    w.do(menu.save, acct, [{"title": "Hours", "kind": "reply", "reply": "9 to 6"}])
    w.profile.fail = "Invalid menu"
    with pytest.raises(ice.IceBreakerError, match="Invalid menu"):
        w.do(menu.save, acct, [{"title": "Other", "kind": "reply", "reply": "x"}])
    assert [i["title"] for i in w.do(menu.get, acct)["items"]] == ["Hours"]
    w.profile.fail = None
    w.profile.calls.clear()
    w.do(menu.save, acct, [])
    assert [c[0] for c in w.profile.calls] == ["DELETE"] and w.profile.calls[0][2]["fields"] == ["persistent_menu"] and w.do(menu.get, acct)["items"] == []


def test_a_tap_on_a_menu_entry_with_a_ready_answer_sends_it(w):
    from prism_wa import social_menu as menu
    got = w.do(menu.save, w.accounts["messenger"]["id"], [{"title": "Opening hours", "kind": "reply", "reply": "We are open 9 to 6, every day."}])
    w.arrive(postback(menu.PREFIX + got["items"][0]["id"], "Opening hours", "pb_pm_1"))
    assert sends(w)[-1][3]["message"]["text"] == "We are open 9 to 6, every day."
    w.arrive(postback("pm:deadbeef", "Gone", "pb_pm_2"))
    assert len([c for c in sends(w) if c[3]["message"].get("text") == "We are open 9 to 6, every day."]) == 1


def test_the_menu_routes_are_registered(w):
    assert {"get", "save", "clear"} <= {r.rsplit("/", 1)[1] for r in ops_social.OPS if "/menu/" in r}
    assert set(ops_social.OPS) <= set(ops.CURSOR_OPS)
