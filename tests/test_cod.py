"""Cash on delivery: an order nobody confirmed is cancelled by silence (cod.py). Against a real Postgres, the clock under the test's control; the store's address is a fake."""
import json
from datetime import datetime, timedelta, timezone

import helpers as H
import psycopg2
import pytest

from prism_wa import cod, send

BODY = {"type": "BODY", "text": "Your COD order is ready. Please confirm.", "example": {"body_text": [[]]}}
T0 = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)


@pytest.fixture
def world(migrated):
    tid, _number = H.onboard(migrated)
    migrated.q("insert into tenant_settings (tenant_id, settings) values (%s, '{\"plan\": \"pro\"}')", (tid,))
    waba = migrated.one("select id from wabas")
    for name in ("cod_confirm_request", "other_template"):
        migrated.q("insert into templates (tenant_id, waba_id, name, language, category, status, components) values (%s, %s, %s, 'en_US', 'UTILITY', 'APPROVED', %s)",
                   (tid, waba, name, json.dumps([BODY])))

    class W:
        db = migrated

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
        def person(cls, phone="919800100001", name="Asha Shah"):
            return cls.do(lambda cur, t: (cur.execute("insert into contacts (tenant_id, name, phone, opted_in) values (%s, %s, %s, true) returning id", (t, name, phone)), cur.fetchone()[0])[1])

        @classmethod
        def confirm(cls, contact, name="cod_confirm_request", key="k1", now=T0):
            return cls.do(lambda cur, t: send.enqueue_template(cur, t, contact_id=contact, name=name, idem_key=key, now=now))

        @classmethod
        def sweep(cls, now, post=None):
            c = cls.conn()
            with c.cursor() as cur:
                n = cod.run_due(cur, now=now, post=post or (lambda url, body: 200))
            c.commit()
            c.close()
            return n
    return W


def _on(world, **kw):
    return world.do(cod.save, {"enabled": True, **kw})


def test_settings_are_checked_and_off_by_default(world):
    assert world.do(cod.get)["enabled"] is False
    saved = _on(world, cancel_after_h="48", cancel_url=" https://store.example.in/cancel ")
    assert saved["cancel_after_h"] == 48 and saved["cancel_url"] == "https://store.example.in/cancel" and world.do(cod.get) == saved
    for bad in ({"cancel_after_h": 0}, {"cancel_after_h": 200}, {"cancel_after_h": "x"}, {"cancel_url": "http://store.example.in"}, {"cancel_url": "https://localhost"}, {"enabled": "yes"}, {"template_name": ""}, {"nope": 1}):
        with pytest.raises(cod.CodError) as e:
            world.do(cod.save, bad)
        assert e.value.reason.startswith(("bad_", "unknown_"))
    world.db.q("update tenant_settings set settings = '{\"plan\": \"free\"}'")
    from prism_wa.plans import PlanLimit
    with pytest.raises(PlanLimit):
        world.do(cod.save, {"enabled": False})


def test_only_the_cod_template_starts_a_clock_and_only_when_it_is_on(world):
    asha = world.person()
    world.confirm(asha, key="a")
    assert world.db.one("select count(*) from cod_orders") == 0                    # off: nothing waits
    _on(world)
    world.confirm(asha, name="other_template", key="b")
    assert world.db.one("select count(*) from cod_orders") == 0                    # not the COD template
    world.confirm(asha, key="c")
    assert world.db.q("select state, template_name from cod_orders") == [{"state": "pending", "template_name": "cod_confirm_request"}]


def test_silence_for_the_hours_cancels_the_order_tags_the_contact_and_tells_the_store(world):
    _on(world, cancel_after_h=24, cancel_url="https://store.example.in/cancel")
    asha = world.person()
    world.confirm(asha)
    told = []
    assert world.sweep(T0 + timedelta(hours=23), post=lambda u, b: told.append((u, b)) or 200) == 0 and told == []          # not yet
    assert world.sweep(T0 + timedelta(hours=25), post=lambda u, b: told.append((u, b)) or 200) == 1
    assert told == [("https://store.example.in/cancel", {"phone": "919800100001", "reason": "no reply to the COD confirmation within 24 hours"})]
    row = world.db.q("select state, note from cod_orders")[0]
    assert row["state"] == "auto_cancelled" and "No reply in 24 hours" in row["note"] and "The store was told (HTTP 200)" in row["note"]
    assert world.db.one("select value #>> '{}' from contact_attributes where key = 'CODStatus'") == "cancelled"
    assert "cod-auto-cancelled" in world.db.one("select tags from contacts where id = %s", (asha,))
    assert "No reply in 24 hours" in world.db.one("select text from messages where msg_type = 'note'")
    assert world.sweep(T0 + timedelta(hours=26)) == 0                              # settled: not done twice


def test_any_message_from_the_customer_means_a_person_should_read_it_not_a_timer(world):
    _on(world)
    asha = world.person()
    world.confirm(asha)
    conv = world.db.one("select id from conversations where contact_id = %s", (asha,))
    world.db.q("insert into messages (tenant_id, conversation_id, direction, sender, text, channel, msg_type, created_at) select tenant_id, id, 'in', 'customer', 'when will it come?', 'whatsapp', 'text', %s"
               " from conversations where id = %s", (T0 + timedelta(hours=2), conv))
    assert world.sweep(T0 + timedelta(hours=30)) == 0
    assert world.db.one("select state from cod_orders") == "replied" and world.db.one("select count(*) from contact_attributes") == 0


def test_a_store_that_cannot_be_told_does_not_stop_the_cancel_and_the_note_says_so(world):
    _on(world, cancel_url="https://store.example.in/cancel")
    world.confirm(world.person())

    def down(url, body):
        raise OSError("connection refused")
    assert world.sweep(T0 + timedelta(hours=30), post=down) == 1
    assert "The store could not be told: connection refused" in world.db.one("select note from cod_orders")


def test_the_store_address_is_never_a_private_one_and_switching_off_stops_the_cancelling(world):
    with pytest.raises(cod.CodError, match="private network"):
        cod._safe_post("https://localhost/cancel", {})
    with pytest.raises(cod.CodError):
        cod._safe_post("http://store.example.in/cancel", {})
    _on(world)
    world.confirm(world.person())
    world.do(cod.save, {"enabled": False})
    assert world.sweep(T0 + timedelta(hours=100)) == 0 and world.db.one("select state from cod_orders") == "pending"


def test_the_routes_show_settings_and_recent_orders(world):
    from prism_wa import ops, ops_cod
    assert set(ops_cod.OPS) <= set(ops.CURSOR_OPS)
    _on(world)
    world.confirm(world.person())
    out = world.do(ops_cod.OPS["/internal/cod/settings_get"], {})
    assert out["settings"]["enabled"] and out["recent"][0]["state"] == "pending" and out["recent"][0]["contact_name"] == "Asha Shah"
    assert ops._answer_for(cod.CodError("bad_hours", "x"))[0] == 400
