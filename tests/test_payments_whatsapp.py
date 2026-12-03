"""Payment reminders on WhatsApp with a UPI QR (ladder_wa.py, email_pay.py phase 3) -- against a real Postgres, the clock under the test's
control, and the real ingest worker for the customer's answers.

What must hold (Email inquiry automation, phase 3, 1-Dec-2026):
  * a rung that says "wa" is queued as the approved template prism_payment_due, once, on its date; the latest of several overdue rungs
    goes alone; a sync or a second run never queues it twice;
  * the e-mail rungs and the WhatsApp rungs walk the ladder independently ("email": false keeps a rung off e-mail; no e-mail address
    means WhatsApp only);
  * "Already paid", "Call me", or a message from a number that was sent a reminder stops the ladder on both channels and is kept for the
    owner; a sync alone never restarts it, resume does; paid on the desktop stops WhatsApp too;
  * nothing reaches Meta without a number, an approved template, a UPI ID and the server's public address -- the owner is told why;
  * the pay page shows the QR for the right amount, names nobody, and an unknown token gets nothing;
  * "{pay_link}" in an e-mail rung becomes the pay page.
"""
import io
from datetime import timedelta

import helpers as H
import payloads as P
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from prism_wa import email_pay as EP
from prism_wa import ladder_wa as LW
from test_email_outreach import Smtp, at, servers, world  # noqa: F401  (fixtures)

DUE = at(2026, 12, 10, 10, 30)
PHONE = P.ASHA                                  # 919800000001: the payloads' customer
UPI = {"vpa": "ganeshsteel@okhdfc", "name": "Ganesh Steel Works", "amount": "48000", "note": "INV-1", "invoice": "INV-1", "due": "10 Dec 2026"}
BASE = "https://wa.prism.test"


def ladder(wa=("due", "late", "firm"), email_off=()):
    days = (-3, 0, 7, 15, 30)
    keys = ("before", "due", "late", "firm", "final")
    return [{"key": k, "at": (DUE + timedelta(days=d)).isoformat(), "subject": "Invoice INV-1: %s" % k,
             "body": "Dear Sir,\n\nAbout invoice INV-1 (%s).\nPay by UPI: {pay_link}" % k, "wa": k in wa, "email": k not in email_off}
            for k, d in zip(keys, days)]


def inv(key="INV-1", email="accounts@sgs.example", **kw):
    return {"key": key, "to_email": email, "to_name": "Rameshbhai", "company": "SGS", "to_phone": "98000 00001", "upi": dict(UPI),
            "rungs": ladder(), **kw}


@pytest.fixture
def wa(world, monkeypatch):
    """A workspace with one WhatsApp number and the reminder template approved."""
    monkeypatch.setenv("PUBLIC_URL", BASE)
    tid = world.tid
    wid = world.db.one("insert into wabas (tenant_id, waba_id) values (%s, %s) returning id", (tid, P.WABA))
    world.db.one("insert into phone_numbers (tenant_id, waba_id, phone_number_id) values (%s, %s, %s) returning id", (tid, wid, P.PNID))
    world.db.q("insert into templates (tenant_id, waba_id, name, language, category, status, components)"
               " values (%s, %s, %s, %s, 'UTILITY', 'APPROVED', %s)", (tid, wid, LW.TEMPLATE, LW.LANGUAGE,
                                                                          __import__("json").dumps(LW.template_components(BASE, "h"))))
    world.wid = wid
    return world


def sync(world, mb, invoices, now):
    return world.do(EP.sync, {"mailbox_id": mb["id"], "invoices": invoices}, now=now)


def run(world, now):
    conn = world.conn()
    try:
        with conn.cursor() as cur:
            n = LW.run_due(cur, now=now)
        conn.commit()
        return n
    finally:
        conn.close()


def queued(world):
    rows = world.db.q("select idem_key, payload from outbox where idem_key like 'payladder:%%' order by created_at, idem_key")
    return [(r["idem_key"], r["payload"]) if isinstance(r, dict) else tuple(r) for r in rows]


def view(world):
    return world.do(EP.list_ladders, {})[0]


def rung_of(idem_key):
    return int(idem_key.rsplit(":", 1)[1])


class TestSending:
    def test_each_whatsapp_rung_once_on_its_date(self, wa):
        mb = wa.mailbox()
        out = sync(wa, mb, [inv()], at(2026, 12, 1))
        assert out["refused"] == []
        v = out["ladders"][0]
        assert v["pay_url"].startswith(BASE + "/pay/") and v["wa"]["next"]["key"] == "due" and v["wa"]["to_phone"] == PHONE
        assert run(wa, at(2026, 12, 9)) == 0 and queued(wa) == []
        assert run(wa, at(2026, 12, 10, 11)) == 1
        assert run(wa, at(2026, 12, 10, 12)) == 0                     # the same rung, again: nothing
        sync(wa, mb, [inv()], at(2026, 12, 10, 13))                     # the desktop syncs again: still nothing new
        assert run(wa, at(2026, 12, 10, 14)) == 0
        run(wa, at(2026, 12, 17, 11))
        run(wa, at(2026, 12, 25, 11))
        run(wa, at(2027, 1, 20))
        assert [rung_of(k) for k, _p in queued(wa)] == [1, 2, 3]        # due, late, firm; "before" and "final" are e-mail only
        sent = view(wa)["wa"]["sent"]
        assert [s["key"] for s in sent] == ["due", "late", "firm"] and all(s["state"] == "queued" for s in sent)

    def test_the_message_is_the_template_with_qr_amount_and_buttons(self, wa):
        mb = wa.mailbox()
        token = sync(wa, mb, [inv()], at(2026, 12, 1))["ladders"][0]["pay_url"].rsplit("/", 1)[1]
        run(wa, at(2026, 12, 10, 11))
        (_key, payload), = queued(wa)
        tpl = payload["template"]
        assert tpl["name"] == "prism_payment_due" and tpl["language"]["code"] == "en"
        comps = {(c["type"], c.get("index")): c for c in tpl["components"]}
        assert comps[("header", None)]["parameters"][0]["image"]["link"] == "%s/pay/%s.png" % (BASE, token)
        assert [p["text"] for p in comps[("body", None)]["parameters"]] == ["Rameshbhai", "INV-1", "48,000", "10 Dec 2026"]
        assert comps[("button", "0")]["parameters"][0]["text"] == token
        eid = wa.db.one("select id from email_enrolments")
        assert comps[("button", "1")]["parameters"][0]["payload"] == "pay:%s:paid" % eid
        assert comps[("button", "2")]["parameters"][0]["payload"] == "pay:%s:call" % eid
        assert wa.db.one("select phone from contacts where phone like %s", ("%" + PHONE[-10:],))

    def test_handed_over_late_sends_only_the_latest_overdue_rung(self, wa):
        mb = wa.mailbox()
        sync(wa, mb, [inv()], at(2026, 12, 28))                        # due, late and firm are all past
        run(wa, at(2026, 12, 28, 11))
        run(wa, at(2026, 12, 28, 12))
        assert [rung_of(k) for k, _p in queued(wa)] == [3]

    def test_email_and_whatsapp_walk_the_ladder_apart(self, wa):
        mb = wa.mailbox()
        sync(wa, mb, [inv(rungs=ladder(wa=("late",), email_off=("late",)))], at(2026, 12, 1))
        for day in (7, 10, 17):
            wa.send(at(2026, 12, day, 11))
            run(wa, at(2026, 12, day, 11))
        assert [m["Subject"] for m in Smtp.sent] == ["Invoice INV-1: before", "Invoice INV-1: due"]   # "late" is WhatsApp only
        assert [rung_of(k) for k, _p in queued(wa)] == [2]

    def test_no_email_address_means_whatsapp_only(self, wa):
        mb = wa.mailbox()
        out = sync(wa, mb, [inv(email="")], at(2026, 12, 1))
        assert out["refused"] == []
        for day in (7, 10):
            wa.send(at(2026, 12, day, 11))
            run(wa, at(2026, 12, day, 11))
        assert Smtp.sent == [] and [rung_of(k) for k, _p in queued(wa)] == [1]

    def test_the_pay_link_is_filled_into_the_email(self, wa):
        mb = wa.mailbox()
        url = sync(wa, mb, [inv()], at(2026, 12, 1))["ladders"][0]["pay_url"]
        wa.send(at(2026, 12, 7, 11))
        body = Smtp.sent[0].get_body().get_content()
        assert "Pay by UPI: %s" % url in body and "{pay_link}" not in body


class TestStopping:
    def _sent_one(self, wa):
        mb = wa.mailbox()
        sync(wa, mb, [inv()], at(2026, 12, 1))
        run(wa, at(2026, 12, 10, 11))
        return mb

    @pytest.mark.parametrize("button,said", [("paid", "Already paid"), ("call", "Call me")])
    def test_a_button_stops_both_channels_and_is_kept(self, wa, button, said):
        mb = self._sent_one(wa)
        eid = wa.db.one("select id from email_enrolments")
        H.deliver(wa.db, P.inbound(P.template_button(payload="pay:%s:%s" % (eid, button), text_=said)))
        H.work(wa.db)
        v = view(wa)
        assert v["state"] == "stopped" and v["stop_reason"] == "replied" and said in v["reply"]
        wa.send(at(2026, 12, 17, 11))
        run(wa, at(2026, 12, 17, 11))
        assert len(queued(wa)) == 1 and Smtp.sent == []                  # nothing on either channel after the button
        sync(wa, mb, [inv()], at(2026, 12, 18))                         # a sync alone never restarts it
        run(wa, at(2026, 12, 25, 11))
        assert len(queued(wa)) == 1
        sync(wa, mb, [inv(resume=True)], at(2026, 12, 25, 12))           # the owner resumes it
        run(wa, at(2026, 12, 25, 13))
        assert [rung_of(k) for k, _p in queued(wa)] == [1, 3]

    def test_a_message_from_that_number_stops_it(self, wa):
        self._sent_one(wa)
        H.deliver(wa.db, P.inbound(P.text("will pay on monday")))
        H.work(wa.db)
        v = view(wa)
        assert v["state"] == "stopped" and "will pay on monday" in v["reply"]
        run(wa, at(2026, 12, 17, 11))
        assert len(queued(wa)) == 1

    def test_a_message_before_any_reminder_changes_nothing(self, wa):
        mb = wa.mailbox()
        sync(wa, mb, [inv()], at(2026, 12, 1))
        H.deliver(wa.db, P.inbound(P.text("hello")))
        H.work(wa.db)
        assert view(wa)["reply"] == ""
        run(wa, at(2026, 12, 10, 11))
        assert len(queued(wa)) == 1

    def test_paid_on_the_desktop_stops_whatsapp_too(self, wa):
        mb = wa.mailbox()
        sync(wa, mb, [inv(rungs=ladder(wa=("final",)))], at(2026, 12, 1))
        for day in (7, 10, 17, 25):                                      # every e-mail rung but "final" goes; e-mail is not done
            wa.send(at(2026, 12, day, 11))
        sync(wa, mb, [{"key": "INV-1", "active": False, "reason": "paid"}], at(2026, 12, 26))
        run(wa, at(2027, 1, 10, 11))
        assert queued(wa) == [] and view(wa)["state"] == "stopped"


class TestNotReady:
    def test_template_not_approved_is_told_and_retried(self, wa):
        wa.db.q("update templates set status = 'PENDING'")
        mb = wa.mailbox()
        sync(wa, mb, [inv()], at(2026, 12, 1))
        assert run(wa, at(2026, 12, 10, 11)) == 0
        assert "not approved" in view(wa)["wa"]["note"]
        wa.db.q("update templates set status = 'APPROVED'")
        assert run(wa, at(2026, 12, 10, 11, 30)) == 0                    # waits an hour before trying again
        assert run(wa, at(2026, 12, 10, 12, 31)) == 1
        assert view(wa)["wa"]["note"] == ""

    def test_no_number(self, world, monkeypatch):
        monkeypatch.setenv("PUBLIC_URL", BASE)
        mb = world.mailbox()
        sync(world, mb, [inv()], at(2026, 12, 1))
        run(world, at(2026, 12, 10, 11))
        assert "Connect your WhatsApp number" in view(world)["wa"]["note"]
        assert world.do(LW.status)["note"].startswith("Connect your WhatsApp number")

    def test_no_public_address(self, wa, monkeypatch):
        monkeypatch.delenv("PUBLIC_URL")
        monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
        mb = wa.mailbox()
        sync(wa, mb, [inv()], at(2026, 12, 1))
        run(wa, at(2026, 12, 10, 11))
        assert queued(wa) == [] and "PUBLIC_URL" in view(wa)["wa"]["note"]

    def test_a_worker_without_the_address_uses_the_one_from_the_sync(self, wa, monkeypatch):
        mb = wa.mailbox()
        token = sync(wa, mb, [inv()], at(2026, 12, 1))["ladders"][0]["pay_url"].rsplit("/", 1)[1]   # the gateway knows its address
        monkeypatch.delenv("PUBLIC_URL")                                                         # the worker (render.yaml) does not
        monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
        assert run(wa, at(2026, 12, 10, 11)) == 1
        header = next(c for c in queued(wa)[0][1]["template"]["components"] if c["type"] == "header")
        assert header["parameters"][0]["image"]["link"] == "%s/pay/%s.png" % (BASE, token)

    def test_whatsapp_rungs_need_a_number_and_a_upi_id(self, wa):
        mb = wa.mailbox()
        out = sync(wa, mb, [inv(key="A", upi=None), inv(key="B", to_phone="12"), inv(key="C", upi={**UPI, "vpa": "not a upi id"}),
                            inv(key="D", upi={**UPI, "amount": "0"})], at(2026, 12, 1))
        assert [r["key"] for r in out["refused"]] == ["A", "B", "C", "D"]

    def test_email_only_ladders_are_untouched(self, wa):
        mb = wa.mailbox()
        out = sync(wa, mb, [{"key": "E", "to_email": "a@b.example", "rungs": ladder(wa=())}], at(2026, 12, 1))
        assert "wa" not in out["ladders"][0] and "pay_url" not in out["ladders"][0]
        run(wa, at(2027, 1, 20))
        assert queued(wa) == []

    def test_setup_submits_the_template_once(self, wa, monkeypatch):
        wa.db.q("delete from templates")
        monkeypatch.setattr(LW.templates, "_waba_token", lambda cur, vault, t, w: (P.WABA, "token"))

        class Graph:
            calls = []

            def resumable_upload(self, token, app_id, name, mime, data):
                Graph.calls.append(("upload", name, data[:4]))
                return "handle-1"

            def create_template(self, token, waba, payload):
                Graph.calls.append(("create", payload["name"], payload["category"], payload["components"][0]["example"]["header_handle"]))
                return {"id": "77", "status": "PENDING"}

        conn = wa.conn()
        try:
            first = LW.setup(conn, graph=Graph(), vault=object(), app_id="app", tenant_id=wa.tid)
            again = LW.setup(conn, graph=Graph(), vault=object(), app_id="app", tenant_id=wa.tid)
        finally:
            conn.close()
        assert Graph.calls == [("upload", "upi_qr.png", b"\x89PNG"), ("create", "prism_payment_due", "UTILITY", ["handle-1"])]
        assert first["template"] == again["template"] == "PENDING" and "reviewing" in first["note"] and not first["ready"]

    def test_status_when_ready(self, wa):
        assert wa.do(LW.status) == {"numbers": 1, "template": "APPROVED", "public_url": True, "ready": True, "note": ""}


class TestPayPage:
    def _client(self, wa):
        app = FastAPI()
        LW.mount(app, connect=wa.conn)
        return TestClient(app)

    def test_page_and_qr(self, wa):
        mb = wa.mailbox()
        token = sync(wa, mb, [inv()], at(2026, 12, 1))["ladders"][0]["pay_url"].rsplit("/", 1)[1]
        c = self._client(wa)
        page = c.get("/pay/" + token)
        assert page.status_code == 200 and "Rs. 48,000" in page.text and "ganeshsteel@okhdfc" in page.text
        assert "accounts@sgs.example" not in page.text and PHONE not in page.text        # names nobody
        assert "upi://pay?pa=ganeshsteel@okhdfc&amp;pn=Ganesh%20Steel%20Works&amp;am=48000.00&amp;cu=INR&amp;tn=INV-1" in page.text
        png = c.get("/pay/%s.png" % token)
        assert png.status_code == 200 and png.content[:8] == b"\x89PNG\r\n\x1a\n"
        assert c.get("/pay/nobody").status_code == 404 and c.get("/pay/nobody.png").status_code == 404

    def test_qr_reads_back(self):
        segno = pytest.importorskip("segno")
        assert segno.make(LW.upi_uri(LW.clean_upi(UPI)), error="m").version >= 1
        assert LW.qr_png("x")[:4] == b"\x89PNG"
        assert isinstance(io.BytesIO(LW.qr_png("x")), io.BytesIO)


class TestPieces:
    @pytest.mark.parametrize("paise,text", [(4800000, "48,000"), (12000000, "1,20,000"), (100, "1"), (4800050, "48,000.50"),
                                            (1234567800, "1,23,45,678")])
    def test_amount_text(self, paise, text):
        assert LW.amount_text(paise) == text

    def test_fill_pay_link(self):
        steps = [{"body": "a\nPay: {pay_link}\nb"}]
        assert LW.fill_pay_link(steps, "https://x/pay/t", None)[0]["body"] == "a\nPay: https://x/pay/t\nb"
        assert LW.fill_pay_link(steps, "", {"vpa": "a@b"})[0]["body"] == "a\nPay: UPI ID a@b\nb"
        assert LW.fill_pay_link(steps, "", None)[0]["body"] == "a\nb"
        assert steps[0]["body"] == "a\nPay: {pay_link}\nb"                  # the caller's list is not changed

    def test_template_passes_our_own_lint(self):
        from prism_wa import templates
        issues = templates.lint(name=LW.TEMPLATE, language=LW.LANGUAGE, category="UTILITY", components=LW.template_components(BASE, "h"))
        assert templates.errors(issues) == []
