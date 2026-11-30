"""Payment reminders from the server (email_pay.py, with email_out.py / email_in.py) -- against a real Postgres, the clock and the mail
servers under the test's control.

What must hold (Email inquiry automation, 30-Nov-2026):
  * one ladder per invoice; a sync replaces it, never doubles it; several invoices to one customer are several ladders;
  * each rung goes on its own date, inside the mailbox's hours; an invoice handed over late sends only the latest overdue rung, once;
  * a rung that went is never sent again, whatever the desktop syncs afterwards; "skip" rungs never go;
  * paid / paused on the desktop stops the ladder before the next mail;
  * a reply stops all of that customer's ladders, is kept for the owner, and a sync alone never restarts them (resume does);
  * no unsubscribe header; the statement goes only with the rungs that ask; "stop" to a mailing does not block a payment reminder.
"""
import base64
from datetime import timedelta

import pytest

from prism_wa import email_out as EO
from prism_wa import email_pay as EP
from test_email_outreach import IST, Imap, Smtp, at, servers, world  # noqa: F401  (fixtures)

DUE = at(2026, 12, 10, 10, 30)
PDF = base64.b64encode(b"%PDF-1.4 statement").decode()


def ladder(due=DUE, skip=(), attach_from=3):
    days = (-3, 0, 7, 15, 30)
    keys = ("before", "due", "late", "firm", "final")
    return [{"key": k, "at": (due + timedelta(days=d)).isoformat(), "subject": "Invoice INV-1: %s" % k,
             "body": "Dear Sir,\n\nAbout invoice INV-1 (%s)." % k, "attach": i >= attach_from, "skip": k in skip}
            for i, (k, d) in enumerate(zip(keys, days))]


def inv(key="INV-1", email="accounts@sgs.example", **kw):
    return {"key": key, "to_email": email, "to_name": "Accounts", "company": "SGS", "rungs": ladder(), **kw}


def sync(world, mb, invoices, now):
    return world.do(EP.sync, {"mailbox_id": mb["id"], "invoices": invoices}, now=now)


def subjects():
    return [m["Subject"] for m in Smtp.sent]


class TestLadder:
    def test_each_rung_on_its_date_then_done(self, world):
        mb = world.mailbox()
        out = sync(world, mb, [inv()], at(2026, 12, 1))
        assert out["refused"] == [] and out["ladders"][0]["next"]["key"] == "before"
        world.send(at(2026, 12, 6, 10))                     # before the first rung's time
        assert Smtp.sent == []
        for day in (7, 10, 17, 25):
            world.send(at(2026, 12, day, 11))
        world.send(at(2027, 1, 9, 11))
        assert subjects() == ["Invoice INV-1: before", "Invoice INV-1: due", "Invoice INV-1: late", "Invoice INV-1: firm",
                              "Invoice INV-1: final"]
        view = world.do(EP.list_ladders, {})[0]
        assert view["key"] == "INV-1" and view["state"] == "done" and len(view["sent"]) == 5

    def test_handed_over_late_sends_only_the_latest_overdue_rung(self, world):
        mb = world.mailbox()
        sync(world, mb, [inv()], at(2026, 12, 28))           # 18 days late: before, due, late and firm are all past
        world.send(at(2026, 12, 28, 11))
        world.send(at(2026, 12, 28, 12))
        assert subjects() == ["Invoice INV-1: firm"]

    def test_a_sync_never_resends_and_skip_never_goes(self, world):
        mb = world.mailbox()
        sync(world, mb, [inv(rungs=ladder(skip=("before",)))], at(2026, 12, 1))
        world.send(at(2026, 12, 7, 11))
        assert Smtp.sent == []                                 # "before" was switched off
        world.send(at(2026, 12, 10, 11))
        assert subjects() == ["Invoice INV-1: due"]
        sync(world, mb, [inv()], at(2026, 12, 10, 12))         # the same ladder again, "before" back on: both already behind it
        world.send(at(2026, 12, 10, 13))
        assert len(Smtp.sent) == 1
        assert world.db.one("select count(*) from email_enrolments") == 1

    def test_several_invoices_to_one_customer_are_several_ladders(self, world):
        mb = world.mailbox()
        out = sync(world, mb, [inv("INV-1"), inv("INV-2")], at(2026, 12, 1))
        assert [l["key"] for l in out["ladders"]] == ["INV-1", "INV-2"]
        assert world.db.one("select count(*) from email_enrolments where state = 'active'") == 2

    def test_paid_on_the_desktop_stops_before_the_next_mail(self, world):
        mb = world.mailbox()
        sync(world, mb, [inv()], at(2026, 12, 1))
        world.send(at(2026, 12, 7, 11))
        sync(world, mb, [{"key": "INV-1", "active": False, "reason": "paid"}], at(2026, 12, 8))
        world.send(at(2026, 12, 10, 11))
        assert subjects() == ["Invoice INV-1: before"]
        view = world.do(EP.list_ladders, {"keys": ["INV-1"]})[0]
        assert (view["state"], view["stop_reason"]) == ("stopped", "paid")

    def test_a_promise_moves_the_rungs_and_a_resync_reactivates_a_paused_ladder(self, world):
        mb = world.mailbox()
        sync(world, mb, [inv()], at(2026, 12, 1))
        sync(world, mb, [{"key": "INV-1", "active": False, "reason": "paused"}], at(2026, 12, 2))
        promised = at(2026, 12, 20, 10, 30)
        later = [dict(r, at=max(r["at"], promised.isoformat())) for r in ladder()]
        sync(world, mb, [inv(rungs=later)], at(2026, 12, 3))
        world.send(at(2026, 12, 10, 11))
        assert Smtp.sent == []
        world.send(at(2026, 12, 20, 11))
        assert subjects() == ["Invoice INV-1: late"]         # before, due and late all fell on the promise date: only the latest

    def test_bad_invoices_are_refused_one_by_one(self, world):
        mb = world.mailbox()
        bad = inv("INV-9", email="not an address")
        unordered = inv("INV-8", rungs=list(reversed(ladder())))
        out = sync(world, mb, [inv("INV-1"), bad, unordered], at(2026, 12, 1))
        assert [l["key"] for l in out["ladders"]] == ["INV-1"]
        assert {r["key"] for r in out["refused"]} == {"INV-9", "INV-8"}


class TestMail:
    def test_no_unsubscribe_and_the_statement_only_where_asked(self, world):
        mb = world.mailbox()
        sync(world, mb, [inv(files=[{"name": "Statement.pdf", "mime": "application/pdf", "data": PDF}])], at(2026, 12, 1))
        for day in (7, 10, 17, 25):
            world.send(at(2026, 12, day, 11))
        attached = [[p.get_filename() for p in m.iter_attachments()] for m in Smtp.sent]
        assert attached == [[], [], [], ["Statement.pdf"]]
        assert all(m["List-Unsubscribe"] is None for m in Smtp.sent)
        assert Smtp.sent[1]["In-Reply-To"] == Smtp.sent[0]["Message-ID"]       # one thread per invoice

    def test_said_stop_to_a_mailing_does_not_block_payment_reminders_but_a_bounce_does(self, world):
        mb = world.mailbox()
        world.do(EO.suppress, "accounts@sgs.example", "said stop")
        world.do(EO.suppress, "gone@sgs.example", "bounced")
        sync(world, mb, [inv(), inv("INV-2", email="gone@sgs.example")], at(2026, 12, 1))
        world.send(at(2026, 12, 7, 11))
        world.send(at(2026, 12, 7, 12))
        assert [m["To"] for m in Smtp.sent] == ["Accounts <accounts@sgs.example>"]


def reply(uid, sent, text="We will pay on Friday.", sender="accounts@sgs.example"):
    raw = ("From: %s\r\nTo: harsh@orena.in\r\nSubject: Re: %s\r\nIn-Reply-To: %s\r\nMessage-ID: <r%s@sgs.example>\r\n\r\n%s\r\n"
           % (sender, sent["Subject"], sent["Message-ID"], uid, text)).encode()
    return (uid, raw)


class TestReplies:
    def test_a_reply_stops_all_their_ladders_and_only_resume_restarts(self, world):
        mb = world.mailbox(imap_host="imap.secureserver.net")
        sync(world, mb, [inv("INV-1"), inv("INV-2")], at(2026, 12, 1))
        world.send(at(2026, 12, 7, 11))
        Imap.messages = [reply(1, Smtp.sent[0], "STOP, paid by NEFT yesterday")]
        world.read_inbox(at(2026, 12, 7, 12))
        views = {v["key"]: v for v in world.do(EP.list_ladders, {})}
        assert {k: (v["state"], v["stop_reason"]) for k, v in views.items()} == {"INV-1": ("stopped", "replied"),
                                                                                 "INV-2": ("stopped", "replied")}
        assert "paid by NEFT" in views["INV-1"]["reply"]
        assert world.db.one("select count(*) from email_suppressions") == 0
        sync(world, mb, [inv("INV-1")], at(2026, 12, 8))         # an ordinary sync: still stopped
        world.send(at(2026, 12, 10, 11))
        assert len(Smtp.sent) == 1
        sync(world, mb, [inv("INV-1", resume=True)], at(2026, 12, 11))
        world.send(at(2026, 12, 17, 11))
        assert subjects()[-1] == "Invoice INV-1: late"


class TestRoutes:
    def test_ops_are_listed(self):
        from prism_wa import ops_email
        assert "/internal/email/payments/sync" in ops_email.OPS and "/internal/email/payments/list" in ops_email.OPS


# ── Email Outreach's deadline reminders on the same engine (kind = 'reminder') ──

def nudge(key="p1", email="asha@client.example", at_=None, **kw):
    when = (at_ or at(2026, 12, 11, 9)).isoformat()
    return {"key": key, "to_email": email, "to_name": "Asha",
            "rungs": [{"key": "after", "at": when, "subject": "Your documents were due on 10 Dec 2026",
                       "body": "Dear Asha,\n\nThe documents were due on 10 Dec 2026."}], **kw}


def sync_reminders(world, mb, items, now):
    return world.do(EP.sync, {"mailbox_id": mb["id"], "invoices": items}, now=now, kind="reminder")


def reminders(world, **d):
    return world.do(EP.list_ladders, d, kind="reminder")


class TestDeadlineReminders:
    def test_one_mail_the_morning_after_then_done(self, world):
        mb = world.mailbox()
        out = sync_reminders(world, mb, [nudge()], at(2026, 12, 1))
        assert out["refused"] == [] and out["ladders"][0]["key"] == "p1"
        world.send(at(2026, 12, 10, 12))
        assert Smtp.sent == []
        world.send(at(2026, 12, 11, 9, 5))
        world.send(at(2026, 12, 12, 9, 5))
        assert subjects() == ["Your documents were due on 10 Dec 2026"]
        assert Smtp.sent[0]["List-Unsubscribe"] is None
        view = reminders(world)[0]
        assert (view["state"], len(view["sent"])) == ("done", 1)

    def test_kinds_never_mix(self, world):
        mb = world.mailbox()
        sync(world, mb, [inv("p1", email="asha@client.example")], at(2026, 12, 1))       # a payment ladder with the same key
        sync_reminders(world, mb, [nudge("p1")], at(2026, 12, 1))
        assert world.db.one("select count(*) from email_enrolments where state = 'active'") == 2
        assert [v["key"] for v in reminders(world)] == ["p1"]
        assert len(world.do(EP.list_ladders, {})) == 1                                    # payments see only their own
        sync_reminders(world, mb, [{"key": "p1", "active": False, "reason": "done"}], at(2026, 12, 2))
        assert world.db.one("select count(*) from email_enrolments where state = 'active' and kind = 'payment'") == 1

    def test_a_resync_after_a_lost_answer_never_mails_twice(self, world):
        mb = world.mailbox()
        sync_reminders(world, mb, [nudge()], at(2026, 12, 1))
        sync_reminders(world, mb, [nudge()], at(2026, 12, 1, 10, 1))                      # the app did not hear back and asked again
        world.send(at(2026, 12, 11, 9, 5))
        sync_reminders(world, mb, [nudge()], at(2026, 12, 11, 10))                        # and again after it went
        world.send(at(2026, 12, 11, 11))
        assert len(Smtp.sent) == 1 and world.db.one("select count(*) from email_enrolments") == 1

    def test_a_reply_stops_only_reminders(self, world):
        mb = world.mailbox(imap_host="imap.secureserver.net")
        sync(world, mb, [inv("INV-1", email="asha@client.example")], at(2026, 12, 1))
        sync_reminders(world, mb, [nudge("p1", at_=at(2026, 12, 2, 9))], at(2026, 12, 1))
        world.send(at(2026, 12, 2, 9, 5))
        sent = next(m for m in Smtp.sent if "documents" in m["Subject"])
        Imap.messages = [reply(1, sent, "Sending them today", sender="asha@client.example")]
        world.read_inbox(at(2026, 12, 2, 12))
        assert "Sending them today" in reminders(world)[0]["reply"]
        assert world.do(EP.list_ladders, {})[0]["state"] == "active"                       # the payment ladder carries on

    def test_the_route_is_there(self):
        from prism_wa import ops_email
        assert {"/internal/email/reminders/sync", "/internal/email/reminders/list"} <= set(ops_email.OPS)
