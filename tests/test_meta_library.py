"""Meta's Template Library (28-Nov-2026): browse Meta's pre-approved utility templates and submit one under the business's
own name. Real Postgres, a fake Graph."""
import json
import os

import helpers as H
import payloads as P
import psycopg2
import pytest

from prism_wa import meta_library as ML
from prism_wa.graph import Graph
from prism_wa.templates import TemplateInvalid, TemplateRejected
from prism_wa.vault import Vault

TOKEN = "EAAB-library-token"
DELIVERY = {"name": "delivery_update_1", "language": "en_US", "category": "UTILITY", "topic": "ORDER_MANAGEMENT",
            "usecase": "DELIVERY_UPDATE", "industry": ["E_COMMERCE"], "header": "Your order is on its way",
            "body": "Good news, {{1}}! Your order {{2}} is on its way.", "body_params": ["Asha", "A-1"],
            "buttons": [{"type": "URL", "text": "Track order", "url": "https://www.example.com/{{1}}"}], "id": "lib-1"}
FEEDBACK = {"name": "feedback_survey_1", "language": "en_US", "category": "UTILITY", "topic": "CUSTOMER_FEEDBACK",
            "usecase": "FEEDBACK_SURVEY", "industry": "E_COMMERCE", "body": "Thanks for shopping with us, {{1}}.",
            "body_params": ["Asha"], "buttons": [{"type": "QUICK_REPLY", "text": "Great"}], "id": "lib-2"}


class Meta:
    def __init__(self):
        self.calls, self.reject = [], None
        self.library = {"data": [DELIVERY, FEEDBACK, {"name": "broken"}], "paging": {"cursors": {"after": "C2"}}}

    def __call__(self, method, url, data, headers):
        self.calls.append({"method": method, "url": url, "body": json.loads(data) if data else None})
        if method == "GET" and "message_template_library" in url:
            return 200, json.dumps(self.library).encode()
        if method == "POST" and url.endswith("/message_templates"):
            if self.reject:
                return 400, json.dumps({"error": {"message": "Invalid parameter", "code": 100, "error_user_msg": self.reject}}).encode()
            return 200, json.dumps({"id": "tmpl-9", "status": "APPROVED", "category": "UTILITY"}).encode()
        return 404, b"{}"


@pytest.fixture
def world(migrated):
    vault = Vault({1: os.urandom(32)})
    tenant, _number = H.onboard(migrated)
    blob, ver = vault.encrypt(TOKEN, context=P.WABA)
    migrated.q("update wabas set token_enc = %s, key_ver = %s", (psycopg2.Binary(blob), ver))
    waba_row = migrated.one("select id from wabas")
    meta = Meta()

    class W:
        db, tid, waba, vault_ = migrated, tenant, waba_row, vault
        graph = Graph(meta, version="v25.0")

        @classmethod
        def create(cls, name="my_delivery_update", item=None, inputs=None):
            item = item if item is not None else ML._present(DELIVERY)
            inputs = inputs if inputs is not None else [{"index": 0, "url": "https://shop.in/track/{{1}}", "example": "https://shop.in/track/A-1"}]
            conn = psycopg2.connect(migrated.dsn)
            try:
                return ML.create_from_library(conn, graph=cls.graph, vault=vault, tenant_id=tenant, waba_row_id=waba_row,
                                              name=name, item=item, inputs=inputs)
            finally:
                conn.close()
    W.meta = meta
    return W


# ── what the app is shown ─────────────────────────────────────────────────
def test_browsing_asks_meta_and_gives_the_app_items_it_can_preview(world):
    out = ML.browse(world.graph, TOKEN, topic="order_management", search="delivery")
    call = world.meta.calls[-1]
    assert call["method"] == "GET" and "message_template_library" in call["url"]
    assert "topic=ORDER_MANAGEMENT" in call["url"] and "search=delivery" in call["url"] and "language=en_US" in call["url"]
    assert [i["name"] for i in out["library"]] == ["delivery_update_1", "feedback_survey_1"]          # the broken item is dropped
    first = out["library"][0]
    assert first["title"] == "Delivery update" and first["source"] == "meta" and first["industries"] == ["E_COMMERCE"]
    assert [c["type"] for c in first["components"]] == ["HEADER", "BODY", "BUTTONS"]
    assert first["components"][1]["example"] == {"body_text": [["Asha", "A-1"]]}
    assert first["button_inputs"] == [{"index": 0, "type": "URL", "text": "Track order"}]
    assert out["library"][1]["industries"] == ["E_COMMERCE"] and out["library"][1]["button_inputs"] == []
    assert out["after"] is None                                       # no "next": the last page


def test_a_malformed_filter_is_refused_before_meta_is_asked(world):
    with pytest.raises(ValueError):
        ML.browse(world.graph, TOKEN, topic="shoes; drop")
    assert world.meta.calls == []


def test_every_page_is_read_and_topics_come_from_the_templates(world):
    """28-Nov-2026 live: Meta's library has 100+ templates and topics its docs do not list (EVENT_REMINDER...)."""
    reminder = {**FEEDBACK, "name": "appointment_reminder", "topic": "EVENT_REMINDER"}
    pages = [{"data": [DELIVERY], "paging": {"cursors": {"after": "C2"}, "next": "https://x"}},
             {"data": [reminder], "paging": {"cursors": {"after": "C3"}}}]
    world.meta.library = None
    orig = world.meta.__call__

    class Paged:
        def __call__(self, method, url, data, headers):
            if "message_template_library" in url:
                world.meta.calls.append({"method": method, "url": url, "body": None})
                return 200, json.dumps(pages.pop(0)).encode()
            return orig(method, url, data, headers)
    out = ML.browse(Graph(Paged(), version="v25.0"), TOKEN)
    assert [i["name"] for i in out["library"]] == ["delivery_update_1", "appointment_reminder"]
    assert "after=C2" in world.meta.calls[-1]["url"] and out["after"] is None
    assert [t["key"] for t in out["topics"]] == ["EVENT_REMINDER", "ORDER_MANAGEMENT"]
    assert out["topics"][0]["label"] == "Event reminder"


# ── submitting one ────────────────────────────────────────────────────────
def test_a_library_template_is_submitted_by_its_library_name_and_recorded(world):
    out = world.create()
    body = world.meta.calls[-1]["body"]
    assert body["library_template_name"] == "delivery_update_1" and body["category"] == "UTILITY" and body["name"] == "my_delivery_update"
    assert body["library_template_button_inputs"] == [{"type": "URL", "url": {"base_url": "https://shop.in/track/{{1}}",
                                                                              "url_suffix_example": "https://shop.in/track/A-1"}}]
    assert "components" not in body                                   # Meta's words are fixed; we never send our own
    assert out["status"] == "APPROVED"
    assert world.db.one("select category from templates where id = %s", (out["id"],)) == "UTILITY"
    assert world.db.one("select status from templates where name = 'my_delivery_update'") == "APPROVED"


def test_a_button_needing_a_web_address_must_have_one(world):
    with pytest.raises(TemplateInvalid) as e:
        world.create(inputs=[])
    assert e.value.issues[0].code == "button_url"
    with pytest.raises(TemplateInvalid) as e:
        world.create(inputs=[{"index": 0, "url": "https://shop.in/track/{{1}}"}])
    assert e.value.issues[0].code == "button_url_example"
    assert world.meta.calls == [] and world.db.one("select count(*) from templates") == 0


def test_a_phone_button_needs_a_number_with_its_country_code(world):
    item = ML._present({**FEEDBACK, "buttons": [{"type": "PHONE_NUMBER", "text": "Call us"}]})
    with pytest.raises(TemplateInvalid):
        world.create(item=item, inputs=[{"index": 0, "phone_number": "98765 43210"}])
    world.create(item=item, inputs=[{"index": 0, "phone_number": "+91 98765 43210"}])
    assert world.meta.calls[-1]["body"]["library_template_button_inputs"] == [{"type": "PHONE_NUMBER", "phone_number": "+919876543210"}]


def test_a_template_without_buttons_needs_no_inputs(world):
    world.create(name="thanks", item=ML._present(FEEDBACK), inputs=[])
    assert "library_template_button_inputs" not in world.meta.calls[-1]["body"]


def test_a_bad_name_or_a_name_in_use_is_refused(world):
    with pytest.raises(TemplateInvalid):
        world.create(name="My Update")
    world.create()
    with pytest.raises(TemplateInvalid) as e:
        world.create()
    assert e.value.issues[0].code == "exists"


def test_a_refusal_is_kept_as_a_draft_with_metas_reason(world):
    world.meta.reject = "Library template not available in this language"
    with pytest.raises(TemplateRejected):
        world.create()
    assert world.db.one("select status from templates") == "DRAFT"
    assert "not available" in json.dumps(world.db.one("select last_error from templates"))
