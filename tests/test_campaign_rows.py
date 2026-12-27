"""A campaign sent row by row: one number with three unpaid bills gets three messages, each with its own values."""
import pytest
from test_campaigns import MAPPING, codes, vault, world      # noqa: F401  (fixtures)

from prism_wa import campaigns
from prism_wa.campaigns import CampaignError


def bills(world, *values, phone="919800100000"):
    return {"rows": [{"phone": phone, "values": {"City": v}} for v in values]}


def premium(world):
    world.db.q("update tenant_settings set settings = '{\"plan\": \"premium\"}'")


def bodies(world, cid):
    return sorted(row["city"] for row in world.db.q(
        "select params->'components'->0->'parameters'->1->>'text' as city from campaign_recipients where campaign_id = %s", (cid,)))


def test_one_number_with_three_rows_gets_three_messages_each_with_its_own_value(world):
    premium(world)
    world.people(1)
    cid = world.make(audience=bills(world, "Bill 11", "Bill 12", "Bill 13"))
    report = world.do(campaigns.preflight, cid)
    assert report.ok and report.recipients == 3
    assert "repeated_numbers" in {w["code"] for w in report.warnings}
    assert world.do(campaigns.launch, cid)["queued"] == 3
    assert bodies(world, cid) == ["Bill 11", "Bill 12", "Bill 13"]
    world.deliver()
    assert len(world.graph.calls) == 3


def test_starting_twice_queues_nothing_more(world):
    premium(world)
    world.people(1)
    cid = world.make(audience=bills(world, "A", "B"))
    world.do(campaigns.launch, cid)
    assert world.do(campaigns.start, cid)["queued"] == 0
    assert world.db.one("select count(*) from outbox where campaign_id = %s", (cid,)) == 2


def test_a_blank_cell_uses_the_fallback_not_another_rows_value(world):
    premium(world)
    world.people(1, city="Saved from the last row")
    cid = world.make(audience=bills(world, ""))
    world.do(campaigns.launch, cid)
    assert bodies(world, cid) == ["your city"]


def test_rows_that_cannot_be_sent_are_left_out_and_counted(world):
    premium(world)
    ids = world.people(3)
    world.db.q("update contacts set opt_out = true where id = %s", (ids[1],))
    audience = {"rows": [{"phone": "9800100000", "values": {}},          # no country code, as a sheet has it
                         {"phone": "919800100001", "values": {}},        # opted out
                         {"phone": "not a number", "values": {}},
                         {"phone": "919999999999", "values": {}}]}       # never saved
    r = world.do(campaigns.preflight, world.make(audience=audience))
    assert (r.recipients, r.opted_out_removed) == (1, 3)


def test_metas_daily_limit_counts_people_not_messages(world):
    premium(world)
    world.people(1)
    world.db.q("update wabas set tier = 'TIER_250'")
    cid = world.make(audience=bills(world, *[str(i) for i in range(300)]))
    assert "tier_limit" not in codes(world.do(campaigns.preflight, cid))


def test_it_needs_the_premium_plan(world):
    world.people(1)                                          # the fixture's workspace is on Pro
    with pytest.raises(Exception) as e:
        world.make(audience=bills(world, "A"))
    assert getattr(e.value, "reason", "") == "plan_feature"


@pytest.mark.parametrize("rows, why", [([], "bad_rows"), (["x"], "bad_rows"), ([{"phone": "1", "values": "x"}], "bad_rows")])
def test_bad_rows_are_refused(world, rows, why):
    premium(world)
    with pytest.raises(CampaignError) as e:
        world.make(audience={"rows": rows})
    assert e.value.reason == why


def test_an_ordinary_campaign_still_sends_one_message_each(world):
    ids = world.people(3)
    cid = world.make(audience={"contact_ids": [str(ids[0]), str(ids[0]), str(ids[1])]})
    assert world.do(campaigns.launch, cid)["queued"] == 2
    assert world.db.one("select max(row_no) from campaign_recipients") == 0
