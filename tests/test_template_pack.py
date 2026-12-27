"""The template pack (29-Nov-2026): a newly connected account gets Prism's ready-made library and Meta's no-input
pre-approved templates submitted by themselves, in hourly rounds. Real Postgres, a fake Graph."""
import json
import os
from datetime import timedelta

import helpers as H
import payloads as P
import psycopg2
import pytest

from prism_wa import jobs, template_library, template_pack as TP
from prism_wa.graph import Graph
from prism_wa.vault import Vault

TOKEN = "EAAB-pack-token"
META_ITEMS = [
    {"name": "order_confirmed", "language": "en_US", "category": "UTILITY", "topic": "ORDER_MANAGEMENT", "usecase": "ORDER_CONFIRMATION",
     "body": "Hi {{1}}, your order {{2}} is confirmed.", "body_params": ["Asha", "A-1"]},
    {"name": "delivery_update_1", "language": "en_US", "category": "UTILITY", "topic": "ORDER_MANAGEMENT", "usecase": "DELIVERY_UPDATE",
     "body": "Hi {{1}}, order {{2}} is on its way.", "body_params": ["Asha", "A-1"],
     "buttons": [{"type": "URL", "text": "Track", "url": "https://x.com/{{1}}"}]},          # needs a website: left out
]


class Meta:
    def __init__(self):
        self.created, self.refuse = [], set()

    def __call__(self, method, url, data, headers):
        body = json.loads(data) if data else None
        if method == "GET" and "message_template_library" in url:
            return 200, json.dumps({"data": META_ITEMS}).encode()
        if method == "POST" and url.endswith("/message_templates"):
            if body["name"] in self.refuse:
                return 400, json.dumps({"error": {"message": "Invalid parameter", "code": 100}}).encode()
            self.created.append(body)
            return 200, json.dumps({"id": "m-%d" % len(self.created), "status": "APPROVED", "category": body["category"]}).encode()
        return 404, b"{}"


@pytest.fixture
def world(migrated, monkeypatch):
    vault = Vault({1: os.urandom(32)})
    tenant, _number = H.onboard(migrated)
    blob, ver = vault.encrypt(TOKEN, context=P.WABA)
    migrated.q("update wabas set token_enc = %s, key_ver = %s", (psycopg2.Binary(blob), ver))
    waba = migrated.one("select id from wabas")
    meta = Meta()
    TP.configure(graph=Graph(meta, version="v25.0"), vault=vault)
    monkeypatch.setattr(TP, "BATCH", 10)                       # small rounds so the test sees several

    class W:
        db, tid = migrated, tenant

        @staticmethod
        def start(**kw):
            conn = psycopg2.connect(migrated.dsn)
            try:
                with conn.cursor() as cur:
                    out = TP.start(cur, tenant, waba, **kw)
                conn.commit()
                return out
            finally:
                conn.close()

        @staticmethod
        def run(now=None):
            conn = psycopg2.connect(migrated.dsn)
            try:
                return jobs.run_once(conn, {TP.KIND: TP.handle_job}, now=now)
            finally:
                conn.close()

        @staticmethod
        def pack():
            return migrated.one("select settings->'template_pack' from tenant_settings where tenant_id = %s", (tenant,))
    W.meta, W.waba = meta, waba
    return W


def test_the_pack_holds_the_library_and_metas_no_input_templates(world):
    names = [i["name"] for i in TP.prism_items()]
    # also left out: ours with a website or call button, whose link or number is only a placeholder
    skipped = [t["key"] for t in template_library.LIBRARY if t.get("needs_media") or t.get("needs_app")
               or any(b["type"] in ("URL", "PHONE_NUMBER") for c in t["components"] if c["type"] == "BUTTONS" for b in c["buttons"])]
    assert len(names) == len(template_library.LIBRARY) - len(skipped) and not set(names) & set(skipped)
    meta = TP.meta_items(TP._CFG["graph"], TOKEN)
    assert [m["name"] for m in meta] == ["meta_order_confirmed"] and meta[0]["library_template_name"] == "order_confirmed"


def test_one_round_sends_a_batch_and_queues_the_next_an_hour_later(world):
    assert world.start() is True
    world.run()
    assert len(world.meta.created) == 10
    pack = world.pack()
    assert pack["state"] == "running" and pack["submitted"] == 10 and pack["left"] > 0
    nxt = world.db.one("select run_at - now() from wa_jobs where kind = 'template_pack' and state = 'queued'")
    assert nxt > timedelta(minutes=55)


def test_rounds_continue_until_everything_is_sent_and_metas_go_by_library_name(world, monkeypatch):
    monkeypatch.setattr(TP, "BATCH", 500)
    world.start()
    world.run()
    pack = world.pack()
    total = len(TP.prism_items()) + 1
    assert pack["state"] == "done" and pack["submitted"] == total and pack["left"] == 0
    meta = [c for c in world.meta.created if c.get("library_template_name")]
    assert meta == [{"name": "meta_order_confirmed", "language": "en_US", "category": "UTILITY", "library_template_name": "order_confirmed"}]
    assert world.db.one("select count(*) from templates where status = 'APPROVED'") == total


def test_a_name_the_customer_already_has_is_left_alone(world, monkeypatch):
    monkeypatch.setattr(TP, "BATCH", 500)
    first = TP.prism_items()[0]
    world.db.q("insert into templates (tenant_id, waba_id, name, language, category, components, status)"
               " values (%s, %s, %s, %s, 'MARKETING', '[]', 'APPROVED')", (world.tid, world.waba, first["name"], first["language"]))
    world.start()
    world.run()
    assert first["name"] not in [c["name"] for c in world.meta.created]
    assert world.db.one("select category from templates where name = %s", (first["name"],)) == "MARKETING"
    assert world.pack()["already_there"] == 1


def test_a_refused_template_is_counted_and_the_rest_still_go(world, monkeypatch):
    monkeypatch.setattr(TP, "BATCH", 500)
    bad = TP.prism_items()[1]["name"]
    world.meta.refuse = {bad}
    world.start()
    world.run()
    pack = world.pack()
    assert pack["failed"] == 1 and pack["errors"][0]["name"] == bad and pack["state"] == "done"
    assert world.db.one("select status from templates where name = %s", (bad,)) == "DRAFT"


def test_the_account_is_never_filled_past_the_cap(world, monkeypatch):
    monkeypatch.setattr(TP, "BATCH", 500)
    monkeypatch.setattr(TP, "PACK_CAP", 5)
    world.start()
    world.run()
    assert len(world.meta.created) == 5 and world.pack()["state"] == "full"


def test_it_starts_once_per_account_unless_asked_again(world):
    assert world.start() is True
    assert world.start() is False
    assert world.start(again=True) is True


def test_the_pack_never_sends_a_placeholder_link_or_phone_number(world):
    """A customer's new account must not get buttons pointing at example.com or a made-up number."""
    buttons = [b for i in TP.prism_items() for c in i["components"] if c["type"] == "BUTTONS" for b in c["buttons"]]
    assert buttons and {b["type"] for b in buttons} <= {"QUICK_REPLY", "OTP"}
    assert "flash_sale" in {t["key"] for t in TP.template_library.LIBRARY}                 # still offered by hand
    assert "flash_sale" not in {i["name"] for i in TP.prism_items()}
