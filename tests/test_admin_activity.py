"""The licence console's WhatsApp page: what each workspace did, against a real Postgres."""
import json
from datetime import timedelta

import helpers as H
import payloads as P
from psycopg2.extras import Json

from prism_wa.jobs import utcnow
from test_internal_onboarding import AUTH, contact, make_client, meta, vault  # noqa: F401 (meta, vault are fixtures)

URL = "/internal/admin/activity"


def message(db, tenant, conv, direction, status=None, error=None, ago=timedelta(minutes=5), text="SECRET WORDS"):
    db.q("insert into messages (tenant_id, conversation_id, direction, sender, text, channel, status, error, created_at)"
         " values (%s, %s, %s, 'agent', %s, 'whatsapp', %s, %s, %s)",
         (tenant, conv, direction, text, status, Json(error) if error else None, utcnow() - ago))


def busy_workspace(db):
    tenant, number = H.onboard(db)
    db.q("update phone_numbers set display = '+91 98250 00000' where id = %s", (number,))
    contact(db, tenant, number=number)
    conv = db.one("select id from conversations")
    message(db, tenant, conv, "out", "sent")
    message(db, tenant, conv, "out", "delivered")
    message(db, tenant, conv, "out", "read")
    message(db, tenant, conv, "out", "failed", {"code": 131042, "message": "Business eligibility payment issue"})
    message(db, tenant, conv, "out", "failed", {"code": 131042, "message": "Business eligibility payment issue"})
    message(db, tenant, conv, "out", "queued")
    message(db, tenant, conv, "in")
    message(db, tenant, conv, "out", "sent", ago=timedelta(days=40))
    db.q("insert into wa_audit_log (tenant_id, actor_label, action, summary) values (%s, 'Ravi (owner)', 'campaigns.launch', 'Launched a campaign')",
         (tenant,))
    return tenant


def row(answer, tenant):
    return next(w for w in answer["workspaces"] if w["tenant_id"] == str(tenant))


def test_it_counts_what_moved_and_says_why_sends_failed(migrated, meta, vault):
    tenant = busy_workspace(migrated)
    r = make_client(migrated, meta, vault).post(URL, headers=AUTH, json={"days": 7})
    assert r.status_code == 200, r.text
    w = row(r.json(), tenant)
    assert (w["sent"], w["delivered"], w["failed"], w["waiting"], w["received"]) == (3, 2, 2, 1, 1)
    assert w["numbers"][0]["display"] == "+91 98250 00000"
    assert w["last_sent_at"] and w["last_received_at"] and w["last_action_at"]
    assert w["problems"] == [{"code": 131042, "reason": "Your WhatsApp account has a payment problem.",
                              "advice": "Add or fix the payment method on your WhatsApp account in Meta.", "count": 2,
                              "last_at": w["problems"][0]["last_at"]}]
    assert "timeline" not in r.json()


def test_one_workspace_gets_a_timeline_without_any_message_words_or_contact_numbers(migrated, meta, vault):
    tenant = busy_workspace(migrated)
    r = make_client(migrated, meta, vault).post(URL, headers=AUTH, json={"days": 7, "tenant_id": str(tenant)})
    assert r.status_code == 200, r.text
    lines = r.json()["timeline"]
    texts = [line["text"] for line in lines]
    assert "Launched a campaign" in texts
    assert "1 message received" in texts
    assert "2 messages failed: Your WhatsApp account has a payment problem." in texts
    assert [line["at"] for line in lines] == sorted((line["at"] for line in lines), reverse=True)
    assert next(line for line in lines if line["text"] == "Launched a campaign")["who"] == "Ravi (owner)"
    whole = json.dumps(r.json())
    assert "SECRET WORDS" not in whole and "Asha" not in whole and P.ASHA not in whole


def test_it_reports_the_numbers_health_and_which_templates_meta_turned_down(migrated, meta, vault):
    tenant, number = H.onboard(migrated)
    waba = migrated.one("select id from wabas where tenant_id = %s", (tenant,))
    migrated.q("update phone_numbers set quality = 'YELLOW', status = 'CONNECTED', messaging_tier = 'TIER_1K', limits_checked_at = now()"
               " where id = %s", (number,))
    for name, status, reason in (("welcome", "APPROVED", None), ("price_list", "APPROVED", None), ("new_one", "PENDING", None),
                                 ("diwali_offer", "REJECTED", "INVALID_FORMAT"), ("old_offer", "PAUSED", None), ("scrap", "DRAFT", None)):
        migrated.q("insert into templates (tenant_id, waba_id, name, language, category, status, reject_reason)"
                   " values (%s, %s, %s, 'en_US', 'MARKETING', %s, %s)", (tenant, waba, name, status, reason))
    w = row(make_client(migrated, meta, vault).post(URL, headers=AUTH, json={}).json(), tenant)
    n = w["numbers"][0]
    assert (n["quality"], n["status"], n["daily_limit"], n["unlimited"]) == ("YELLOW", "CONNECTED", 1000, False)
    assert n["checked_at"]
    assert w["templates"] == {"approved": 2, "pending": 1, "rejected": 1, "paused": 1}
    assert sorted((p["name"], p["status"], p["reason"]) for p in w["template_problems"]) == [
        ("diwali_offer", "REJECTED", "INVALID_FORMAT"), ("old_offer", "PAUSED", "")]


def test_the_period_is_respected(migrated, meta, vault):
    tenant = busy_workspace(migrated)
    c = make_client(migrated, meta, vault)
    assert row(c.post(URL, headers=AUTH, json={"days": 90}).json(), tenant)["sent"] == 4


def test_a_workspace_that_never_did_anything_is_listed_with_zeros(migrated, meta, vault):
    tenant = H.tenant(migrated, "orena")
    w = row(make_client(migrated, meta, vault).post(URL, headers=AUTH, json={}).json(), tenant)
    assert (w["sent"], w["received"], w["numbers"], w["problems"], w["last_sent_at"]) == (0, 0, [], [], None)


def test_only_the_licence_server_can_ask(migrated, meta, vault):
    c = make_client(migrated, meta, vault)
    assert c.post(URL, json={}).status_code == 401
    assert c.post(URL, json={}, headers={"X-Internal-Token": "wrong"}).status_code == 401
    assert make_client(migrated, meta, vault, internal_token="").post(URL, json={}, headers=AUTH).status_code == 404


def test_a_bad_request_is_refused(migrated, meta, vault):
    c = make_client(migrated, meta, vault)
    assert c.post(URL, headers=AUTH, json={"days": "soon"}).status_code == 400
    assert c.post(URL, headers=AUTH, json={"tenant_id": "not-a-uuid"}).status_code == 400


def mail_workspace(db):
    """One mailbox, two people, three sends and the replies to them."""
    tenant, _ = H.onboard(db)
    box = db.one("insert into email_mailboxes (tenant_id, address, smtp_host, smtp_port, smtp_security, username, secret_enc, secret_ver)"
                 " values (%s, 'sales@shop.example', 'smtp.shop.example', 465, 'ssl', 'sales', %s, 1) returning id", (tenant, b"x"))

    def person(address):
        return db.one("insert into email_enrolments (tenant_id, mailbox_id, to_email, steps) values (%s, %s, %s, %s) returning id",
                      (tenant, box, address, Json([])))

    a, b = person("a@client.example"), person("b@client.example")
    for eid, step, state, ago in ((a, 0, "sent", 1), (a, 1, "failed", 1), (b, 0, "unknown", 2), (b, 1, "sent", 40)):
        db.q("insert into email_sends (tenant_id, enrolment_id, mailbox_id, step, message_id, subject, state, at)"
             " values (%s, %s, %s, %s, %s, 'SECRET SUBJECT', %s, %s)",
             (tenant, eid, box, step, "<%s-%s@x>" % (eid, step), state, utcnow() - timedelta(days=ago)))
    for eid, kind, to in ((a, "replied", "a@client.example"), (a, "replied", "A@client.example"), (b, "bounced", "b@client.example")):
        db.q("insert into email_events (tenant_id, enrolment_id, kind, to_email) values (%s, %s, %s, %s)", (tenant, eid, kind, to))
    return tenant


def test_email_counts_are_numbers_only(migrated, meta, vault):
    tenant = mail_workspace(migrated)
    client = make_client(migrated, meta, vault)
    r = client.post("/internal/admin/email-counts", headers=AUTH, json={"days": 7, "tenant_id": str(tenant)})
    assert r.status_code == 200, r.text
    got = r.json()
    assert (got["sent"], got["failed"], got["replied"], got["bounced"], got["said_stop"]) == (2, 1, 1, 1, 0)
    assert got["last_sent_at"]
    assert "client.example" not in r.text and "SECRET" not in r.text


def test_email_counts_need_the_token_and_a_workspace(migrated, meta, vault):
    client = make_client(migrated, meta, vault)
    assert client.post("/internal/admin/email-counts", json={"tenant_id": "11111111-1111-4111-8111-111111111111"}).status_code in (401, 403)
    assert client.post("/internal/admin/email-counts", headers=AUTH, json={}).status_code == 400
