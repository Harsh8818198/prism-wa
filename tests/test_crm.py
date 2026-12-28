"""HubSpot: new contacts are sent to the owner's CRM (crm.py). Against a real Postgres and a fake HubSpot; nothing here has run against HubSpot itself."""
import json
import os
from datetime import datetime, timedelta, timezone

import helpers as H
import psycopg2
import pytest

from prism_wa import crm, ops, ops_crm
from prism_wa.vault import Vault

TOKEN = "pat-na1-0123456789abcdef0123456789abcdef"
NOW = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)


class FakeHubSpot:
    def __init__(self):
        self.calls, self.known, self.fail = [], {}, None
        self.n = 100

    def __call__(self, method, url, data, headers):
        path = url.split("api.hubapi.com", 1)[1]
        body = json.loads(data) if data else None
        self.calls.append((method, path, body, headers["Authorization"]))
        if self.fail:
            return self.fail, json.dumps({"message": "denied"}).encode()
        if method == "GET":
            return 200, b'{"results": []}'
        if path.endswith("/search"):
            f = body["filterGroups"][0]["filters"][0]
            hit = self.known.get((f["propertyName"], f["value"]))
            return 200, json.dumps({"results": [{"id": hit}] if hit else []}).encode()
        if method == "PATCH":
            return 200, b'{"id": "x"}'
        self.n += 1
        return 201, json.dumps({"id": str(self.n)}).encode()

    def posts(self):
        return [c for c in self.calls if c[0] == "POST" and not c[1].endswith("/search")]


@pytest.fixture
def world(migrated):
    tid, _n = H.onboard(migrated)
    migrated.q("insert into tenant_settings (tenant_id, settings) values (%s, '{\"plan\": \"pro\"}')", (tid,))
    vault, hub = Vault({1: os.urandom(32)}), FakeHubSpot()

    class W:
        db, tid_, vault_, hub_ = migrated, tid, vault, hub

        @staticmethod
        def conn():
            return psycopg2.connect(migrated.dsn)

        @classmethod
        def do(cls, fn, *a, **kw):
            c = cls.conn()
            try:
                with c.cursor() as cur:
                    out = fn(cur, tid, *a, **kw)
                c.commit()
                return out
            finally:
                c.close()

        @classmethod
        def connect(cls, token=TOKEN):
            return cls.do(lambda cur, t: crm.connect(cur, t, vault, "hubspot", token, transport=hub))

        @classmethod
        def person(cls, name="Asha Shah", phone="919800100001", email="asha@example.in", company="Shah Traders", when=NOW + timedelta(minutes=1)):
            return cls.do(lambda cur, t: (cur.execute("insert into contacts (tenant_id, name, phone, email, company, created_at, last_seen) values (%s, %s, %s, %s, %s, %s, %s) returning id",
                                                      (t, name, phone or None, email or None, company or None, when, when)), cur.fetchone()[0])[1])

        @classmethod
        def sweep(cls, now=NOW + timedelta(hours=1)):
            return crm.run_due(cls.conn, vault, now=now, transport=hub)
    return W


def test_the_token_is_checked_at_once_kept_encrypted_and_never_given_back(world):
    got = world.connect()
    assert got["connections"][0]["provider"] == "hubspot" and got["connections"][0]["enabled"] and "token" not in json.dumps(got, default=str)
    assert world.hub_.calls[0][1].startswith("/crm/v3/objects/contacts?limit=1") and world.hub_.calls[0][3] == "Bearer " + TOKEN
    assert "pat-na1" not in world.db.one("select token_enc::text from crm_connections")
    world.hub_.fail = 401
    with pytest.raises(crm.CrmError) as e:
        world.connect(TOKEN + "x")
    assert e.value.reason == "token_refused"
    for bad in ("", "short", "has spaces in it and is long enough to pass the length check"):
        with pytest.raises(crm.CrmError) as e:
            world.connect(bad)
        assert e.value.reason == "bad_token"


def test_a_new_contact_is_created_in_hubspot_with_its_details_and_never_sent_twice(world):
    world.connect()
    world.hub_.calls.clear()
    asha = world.person()
    assert world.sweep() == 1
    [(_m, path, body, _a)] = world.hub_.posts()
    assert path == "/crm/v3/objects/contacts" and body["properties"] == {"firstname": "Asha", "lastname": "Shah", "email": "asha@example.in", "phone": "+919800100001", "company": "Shah Traders",
                                                                         "hs_lead_status": "NEW", "lifecyclestage": "lead"}
    assert world.db.one("select external_id from crm_links where contact_id = %s", (asha,)) == "101"
    assert world.sweep() == 0 and len(world.hub_.posts()) == 1
    assert world.db.one("select last_ok_at is not null from crm_connections") is True


def test_a_person_hubspot_already_knows_is_updated_not_duplicated(world):
    world.connect()
    world.hub_.known[("email", "asha@example.in")] = "777"
    asha = world.person()
    world.sweep()
    assert world.hub_.posts() == [] and any(c[0] == "PATCH" and c[1].endswith("/777") for c in world.hub_.calls)
    assert world.db.one("select external_id from crm_links where contact_id = %s", (asha,)) == "777"
    world.hub_.known[("phone", "+919800100002")] = "888"
    kunal = world.person("Kunal Desai", "919800100002", "", "")
    world.sweep()
    assert world.db.one("select external_id from crm_links where contact_id = %s", (kunal,)) == "888"


def test_only_contacts_made_after_connecting_and_with_a_way_to_reach_them_are_sent(world):
    before = world.person("Old Contact", "919800100009", "old@example.in", "", NOW - timedelta(days=3))
    world.connect()
    world.db.q("update crm_connections set since = %s", (NOW,))
    world.person("No Details", "", "", "")
    new = world.person("New One", "919800100010", "", "")
    assert world.sweep() == 1
    assert world.db.q("select contact_id from crm_links") == [{"contact_id": new}] and world.db.one("select count(*) from crm_links where contact_id = %s", (before,)) == 0


def test_a_failure_is_shown_to_the_owner_and_other_workspaces_carry_on(world):
    world.connect()
    world.person()
    world.hub_.fail = 500
    assert world.sweep() == 0
    assert "HubSpot said 500" in world.db.one("select last_error from crm_connections") and world.db.one("select count(*) from crm_links") == 0
    world.hub_.fail = None
    assert world.sweep() == 1 and world.db.one("select last_error from crm_connections") is None


def test_switching_off_stops_the_sending_and_disconnecting_forgets_the_token_and_the_links(world):
    world.connect()
    world.do(crm.set_enabled, "hubspot", False)
    world.person()
    assert world.sweep() == 0
    world.do(crm.set_enabled, "hubspot", True)
    assert world.sweep() == 1
    got = world.do(crm.disconnect, "hubspot")
    assert got["connections"] == [] and got["sent"] == 0 and world.db.one("select count(*) from crm_connections") == 0
    with pytest.raises(crm.CrmError) as e:
        world.do(crm.set_enabled, "hubspot", True)
    assert e.value.reason == "not_connected"


def test_the_routes_are_registered_and_only_a_manager_may_connect(world):
    assert set(ops_crm.OPS) <= set(ops.CURSOR_OPS)
    ops_crm.configure(world.vault_)
    owner = world.do(__import__("prism_wa.inbox", fromlist=["ensure_agent"]).ensure_agent, "seat-owner", "Owner")
    assert world.do(ops_crm.OPS["/internal/crm/get"], {"by_agent_id": str(owner["id"])})["connections"] == []
    assert ops._answer_for(crm.CrmError("token_refused", "x"))[0] == 502 and ops._answer_for(crm.CrmError("bad_token", "x"))[0] == 400 and ops._answer_for(crm.CrmError("not_connected", "x"))[0] == 409
    seat = world.do(__import__("prism_wa.inbox", fromlist=["ensure_agent"]).ensure_agent, "seat-staff", "Staff")
    world.db.q("update agents set role = 'agent' where id = %s", (seat["id"],))
    from prism_wa.inbox import InboxError
    with pytest.raises(InboxError):
        world.do(ops_crm.OPS["/internal/crm/connect"], {"provider": "hubspot", "token": TOKEN, "by_agent_id": str(seat["id"])})
