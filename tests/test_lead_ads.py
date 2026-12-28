"""Lead ads: a person fills in a Facebook or Instagram lead form and the lead lands in Prism (lead_ads.py). Against the same fake Meta as test_social.py; nothing here has run against Meta."""
import json
import time

import pytest

from prism_wa import lead_ads, ops, ops_lead_ads, social, social_events
from prism_wa.graph import Graph
from test_social import FakeMeta, IG, PAGE, world   # noqa: F401  (world is the fixture)

LEAD = "444555666777"


class Leads:
    """Meta's lead endpoint, which the shared fake does not know."""

    def __init__(self, inner):
        self.inner, self.calls, self.fail = inner, [], None
        self.lead = {"created_time": "2026-12-28T05:30:00+0000", "ad_id": "6012345", "ad_name": "Gift box", "campaign_name": "Diwali", "form_id": "9988776655",
                     "field_data": [{"name": "full_name", "values": ["Meera Joshi"]}, {"name": "email", "values": ["meera@example.in"]}, {"name": "phone_number", "values": ["+919800000009"]},
                                    {"name": "company_name", "values": ["Joshi Traders"]}, {"name": "city", "values": ["Surat"]}, {"name": "how_many_boxes_do_you_need?", "values": ["50", "100"]}]}

    def __call__(self, method, url, body, headers):
        path = url.split("/v", 1)[1].split("/", 1)[1].split("?")[0] if "/v" in url else url
        if path == LEAD:
            self.calls.append((method, url, headers.get("Authorization", "")))
            if self.fail:
                return 400, json.dumps({"error": {"message": self.fail, "code": 10}}).encode()
            return 200, json.dumps({"id": LEAD, **self.lead}).encode()
        return self.inner(method, url, body, headers)


@pytest.fixture
def w(world):
    leads = Leads(world.meta_)
    social.configure(graph=Graph(leads), vault=social.VAULT)
    world.leads = leads
    world.connect()
    return world


def webhook(lead_id=LEAD, page=PAGE, field="leadgen", obj="page"):
    ts = int(time.time())
    return {"object": obj, "entry": [{"id": page, "time": ts, "changes": [{"field": field, "value": {"leadgen_id": lead_id, "page_id": page, "form_id": "9988776655", "ad_id": "6012345",
                                                                                                           "created_time": ts}}]}]}


def test_a_leadgen_change_is_an_event_and_nothing_else_is():
    [ev] = social_events.normalise(webhook())
    assert (ev.kind, ev.channel, ev.account_id, ev.wamid, ev.dedupe_key) == ("lead_ad", "messenger", PAGE, LEAD, "leadgen:" + LEAD)
    assert social_events.normalise(webhook(field="feed")) == [] and social_events.normalise(webhook(lead_id="abc")) == [] and social_events.normalise(webhook(obj="instagram")) == []


def test_the_answers_are_sorted_into_the_standard_fields_and_kept_whole():
    standard, every = lead_ads._answers([{"name": "First_Name", "values": ["Asha"]}, {"name": "last_name", "values": ["Patel"]}, {"name": "phone", "values": ["99"]}, {"name": "empty", "values": []},
                                          {"name": "What size?", "values": ["Large", "Small"]}])
    assert standard == {"phone": "99", "name": "Asha Patel"} and every["what_size"] == "Large, Small" and "empty" not in every


def test_a_submitted_form_is_read_from_meta_with_the_pages_token_and_kept(w):
    w.arrive(webhook())
    [(method, url, auth)] = w.leads.calls
    assert method == "GET" and "fields=" in url and "field_data" in url and auth == "Bearer " + w.meta_.page_token
    row = w.db.q("select * from lead_ad_leads")[0]
    assert (row["name"], row["email"], row["phone"], row["company"], row["city"]) == ("Meera Joshi", "meera@example.in", "+919800000009", "Joshi Traders", "Surat")
    assert (row["leadgen_id"], row["form_id"], row["ad_id"], row["ad_name"], row["campaign_name"], row["state"]) == (LEAD, "9988776655", "6012345", "Gift box", "Diwali", "new")
    assert row["fields"]["how_many_boxes_do_you_need"] == "50, 100"
    w.arrive(webhook())
    assert w.db.one("select count(*) from lead_ad_leads") == 1                      # the same lead again is not a second one


def test_a_lead_meta_will_not_give_is_not_kept_and_a_page_that_is_not_ours_is_skipped(w):
    w.leads.fail = "Permissions error"
    w.arrive(webhook())
    assert w.db.one("select count(*) from lead_ad_leads") == 0
    w.leads.fail = None
    w.arrive(webhook(lead_id="555666777888", page="999999999"))
    assert w.db.one("select count(*) from lead_ad_leads") == 0


def test_the_app_lists_the_new_ones_and_settles_them(w):
    w.arrive(webhook())
    got = w.do(lead_ads.list_leads)
    assert [g["name"] for g in got] == ["Meera Joshi"] and w.do(lead_ads.list_leads, "imported") == []
    assert w.do(lead_ads.mark, [got[0]["id"]], "imported") == 1
    assert w.do(lead_ads.list_leads) == [] and [g["state"] for g in w.do(lead_ads.list_leads, "all")] == ["imported"]
    for bad in (lambda: w.do(lead_ads.mark, [], "imported"), lambda: w.do(lead_ads.mark, [got[0]["id"]], "nope"), lambda: w.do(lead_ads.list_leads, "weird")):
        with pytest.raises(lead_ads.LeadAdError):
            bad()


def test_the_routes_are_registered_and_connecting_survives_a_page_that_refuses_lead_forms(w):
    assert set(ops_lead_ads.OPS) <= set(ops.CURSOR_OPS)
    assert ops._answer_for(lead_ads.LeadAdError("meta_refused", "x"))[0] == 502 and ops._answer_for(lead_ads.LeadAdError("bad_state", "x"))[0] == 400
    assert "leads_retrieval" in social.SCOPES
    w.meta_.fail[PAGE + "/subscribed_apps"] = (200, 0, "no")
    started = w.do(social.start, app_id="1234567890", redirect_uri="https://licence.example/cb")
    w.do(social.finish, state=started["state"], code="C", app_id="1234567890", app_secret="secret")
    with pytest.raises(social.SocialError, match="would not let this app receive"):
        w.do(social.choose, state=started["state"], page_id=PAGE)                         # the main subscribe still has to work
