"""A large campaign is queued in batches: the launch answers at once, jobs queue the rest."""
import psycopg2
import pytest
from test_campaigns import vault, world      # noqa: F401  (fixtures)

from prism_wa import campaigns, ingest, jobs


@pytest.fixture(autouse=True)
def small_batches(monkeypatch):
    monkeypatch.setattr(campaigns, "INLINE_BATCH", 2)
    monkeypatch.setattr(campaigns, "QUEUE_BATCH", 2)


def run_jobs(world, passes=20):
    conn = world.conn()
    try:
        for _ in range(passes):
            if not jobs.run_once(conn, ingest.JOB_HANDLERS).claimed:
                return
    finally:
        conn.close()


def count(world, table, cid, where="true"):
    return world.db.one("select count(*) from %s where campaign_id = %%s and %s" % (table, where), (cid,))


def test_launch_queues_one_batch_and_jobs_queue_the_rest(world):
    world.people(5)
    cid = world.make()
    result = world.do(campaigns.launch, cid)
    assert (result["status"], result["queued"]) == ("sending", 5)
    assert count(world, "outbox", cid) == 2
    assert world.db.one("select total from campaigns where id = %s", (cid,)) == 5

    world.deliver()                                              # the first batch going out does not finish the campaign
    assert world.status(cid) == "sending"

    run_jobs(world)
    assert count(world, "outbox", cid) == 5
    world.deliver()
    assert world.status(cid) == "done"
    assert len(world.graph.calls) == 5


def test_a_paused_campaign_is_not_queued_further_until_resumed(world):
    world.people(5)
    cid = world.make()
    world.do(campaigns.launch, cid)
    world.do(campaigns.pause, cid)
    run_jobs(world)
    assert count(world, "outbox", cid) == 2
    world.do(campaigns.resume, cid)
    run_jobs(world)
    assert count(world, "outbox", cid) == 5


def test_cancelling_midway_drops_those_not_yet_queued(world):
    world.people(5)
    cid = world.make()
    world.do(campaigns.launch, cid)
    world.do(campaigns.cancel, cid)
    run_jobs(world)
    assert count(world, "outbox", cid) == 2
    assert count(world, "campaign_recipients", cid, "skip_reason = 'cancelled'") == 5


def test_someone_who_opts_out_before_their_batch_is_skipped_and_the_campaign_still_finishes(world):
    ids = world.people(5)
    cid = world.make()
    world.do(campaigns.launch, cid)
    queued = [row["contact_id"] for row in world.db.q(
        "select contact_id::text as contact_id from campaign_recipients where campaign_id = %s and status = 'queued'", (cid,))]
    later = next(i for i in ids if str(i) not in queued)
    world.db.q("update contacts set opt_out = true where id = %s", (later,))
    run_jobs(world)
    world.deliver()
    assert world.status(cid) == "done" and len(world.graph.calls) == 4
    assert world.db.one("select total from campaigns where id = %s", (cid,)) == 4


def test_one_record_that_cannot_be_built_does_not_stall_the_rest(world, monkeypatch):
    world.people(5)
    real = campaigns.build_components

    def build(template, mapping, contact, attrs, **kw):
        if contact["name"].endswith("3"):
            raise KeyError("1")
        return real(template, mapping, contact, attrs, **kw)
    monkeypatch.setattr(campaigns, "build_components", build)
    cid = world.make()
    world.do(campaigns.launch, cid)
    run_jobs(world)
    assert count(world, "outbox", cid) == 4
    assert count(world, "campaign_recipients", cid, "skip_reason = 'error'") == 1


def test_the_rows_of_a_file_keep_their_own_values_across_batches(world):
    world.db.q("update tenant_settings set settings = '{\"plan\": \"premium\"}'")
    world.people(1)
    cid = world.make(audience={"rows": [{"phone": "919800100000", "values": {"City": "Bill %d" % i}} for i in range(5)]})
    world.do(campaigns.launch, cid)
    run_jobs(world)
    values = sorted(r["v"] for r in world.db.q(
        "select params->'components'->0->'parameters'->1->>'text' as v from campaign_recipients where campaign_id = %s", (cid,)))
    assert values == ["Bill %d" % i for i in range(5)]


def test_a_scheduled_campaign_larger_than_a_batch_is_queued_whole(world):
    world.people(5)
    cid = world.make()
    world.do(campaigns.start, cid)
    run_jobs(world)
    assert count(world, "outbox", cid) == 5
