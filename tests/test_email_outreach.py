"""Email Outreach's "Send from the server" (email_out.py, email_in.py, ops_email.py) — against a real Postgres, with the clock and the mail
servers under the test's control. Nothing touches the network.

The owner, 28/29-Nov-2026: the e-mail outreach must keep sending when the Prism app is not turned on. What must hold:
  * a mailbox is kept only after its login worked, and its password is never stored in plain text;
  * one message goes to a whole list, {name} filled for each person, with the attachments, at the gap (plus its random extra) and the daily
    cap the owner set, starting when they said; a list longer than a day's cap carries on the next day by itself;
  * pause, resume and stop take effect before the next mail; a crash never sends a mail twice;
  * a copy is filed in the Sent folder when asked (never for Gmail, which files its own);
  * a bounce marks that person and keeps the address from ever being mailed again; a reply is noted.
"""
import base64
import json
import os
import smtplib
from datetime import datetime, timedelta, timezone

import helpers as H
import psycopg2
import pytest
from fastapi.testclient import TestClient

from prism_wa import email_in as EI
from prism_wa import email_out as EO
from prism_wa.app import create_app
from prism_wa.graph import Graph
from prism_wa.vault import Vault

IST = timezone(timedelta(hours=5, minutes=30))
INTERNAL = "internal-shared-secret"
PASSWORD = "app-password-1234"
PDF = base64.b64encode(b"%PDF-1.4 the price list").decode()


def at(y, m, d, hh=10, mm=0, ss=0):
    return datetime(y, m, d, hh, mm, ss, tzinfo=IST).astimezone(timezone.utc)


T0 = at(2026, 11, 29, 10)          # a Sunday: Email Outreach sends every day unless told otherwise


class Smtp:
    """A mail server that keeps what it is sent. `fail` is raised by the next send, `refuse_login` by the next login."""
    sent: list = []
    fail = None
    refuse_login = False

    def __init__(self, host, port, security):
        self.host = host

    def login(self, user, password):
        if Smtp.refuse_login:
            raise smtplib.SMTPAuthenticationError(535, b"5.7.8 Username and Password not accepted")
        assert password == PASSWORD

    def send_message(self, msg, from_addr=None, to_addrs=None):
        if Smtp.fail is not None:
            exc, Smtp.fail = Smtp.fail, None
            raise exc
        Smtp.sent.append(msg)

    def quit(self):
        pass


class Imap:
    """An inbox holding (uid, raw message) pairs, and a Sent folder that keeps what is appended."""
    messages: list = []
    appended: list = []
    validity = 7

    def __init__(self, host, port):
        pass

    def login(self, user, password):
        assert password == PASSWORD

    def select(self, box, readonly=False):
        assert readonly, "the inbox is only ever read"
        return "OK", [b"1"]

    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren \\Sent) "/" "Sent Items"']

    def append(self, folder, flags, when, raw):
        Imap.appended.append((folder, raw))
        return "OK", [b"done"]

    def response(self, code):
        return "OK", [str(Imap.validity).encode()]

    def uid(self, command, *args):
        if command == "search":
            criteria = args[-1]
            low = int(criteria.split()[1].split(":")[0]) if criteria.startswith("UID") else 0
            return "OK", [" ".join(str(u) for u, _ in Imap.messages if u >= low).encode()]
        uid = int(args[0])
        raw = dict(Imap.messages)[uid]
        return "OK", [(b"%d (UID %d BODY[]<0> {%d}" % (uid, uid, len(raw)), raw), b")"]

    def logout(self):
        pass


@pytest.fixture(autouse=True)
def servers():
    Smtp.sent, Smtp.fail, Smtp.refuse_login = [], None, False
    Imap.messages, Imap.appended, Imap.validity = [], [], 7
    yield


@pytest.fixture
def world(migrated):
    tid = H.tenant(migrated, "orena")
    vault = Vault({1: os.urandom(32)})

    class W:
        db = migrated

        @staticmethod
        def conn():
            return psycopg2.connect(migrated.dsn)

        @classmethod
        def do(cls, fn, *a, **kw):
            conn = cls.conn()
            try:
                with conn.cursor() as cur:
                    out = fn(cur, tid, *a, **kw)
                conn.commit()
                return out
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

        @classmethod
        def mailbox(cls, **kw):
            d = {"address": "Harsh@Orena.in", "password": PASSWORD, "smtp_host": "smtpout.secureserver.net", "from_name": "Harsh", **kw}
            return cls.do(EO.connect_mailbox, vault, d, test=lambda login, pw: None, inbox=lambda login, pw: "")

        @classmethod
        def blast(cls, mb, people, now=T0, **kw):
            d = {"mailbox_id": mb["id"], "subject": "Price list for {name}", "body": "Dear {name},\n\nOur new price list is attached.",
                 "recipients": people, "gap_seconds": 10, "jitter_seconds": 0, "daily_cap": 0, **kw}
            return cls.do(EO.create_blast, d, now=now)

        @classmethod
        def send(cls, now):
            return EO.run_due(cls.conn, vault, now=now, smtp_factory=Smtp, imap_factory=Imap)

        @classmethod
        def read_inbox(cls, now):
            return EI.check_due(cls.conn, vault, now=now, imap_factory=Imap)

        @classmethod
        def get(cls, blast):
            return cls.do(EO.get_blast, blast["blast"]["id"])

        @classmethod
        def people(cls, blast):
            return {p["email"]: p["status"] for p in cls.do(EO.blast_people, {"blast_id": blast["blast"]["id"]})}

    W.tid, W.vault = tid, vault
    return W


def person(email, name="Asha"):
    return {"email": email, "name": name}


def run(world, start, n, step_seconds=11):
    t = start
    for _ in range(n):
        world.send(t)
        t += timedelta(seconds=step_seconds)
    return t


# ── connecting a mailbox ─────────────────────────────────────────────────────

class TestMailbox:
    def test_the_login_is_tried_first_and_the_password_is_kept_encrypted(self, world):
        tried = []
        mb = world.do(EO.connect_mailbox, world.vault, {"address": "harsh@gmail.com", "password": PASSWORD},
                      test=lambda login, pw: tried.append((login["smtp_host"], login["smtp_port"], login["imap_host"], pw)),
                      inbox=lambda login, pw: "")
        assert tried == [("smtp.gmail.com", 465, "imap.gmail.com", PASSWORD)]          # Gmail's settings came from the address
        assert mb["address"] == "harsh@gmail.com" and "secret_enc" not in mb and PASSWORD not in json.dumps(mb, default=str)
        blob = bytes(world.db.one("select secret_enc from email_mailboxes"))
        assert PASSWORD.encode() not in blob
        assert world.vault.decrypt(blob, context="email-mailbox:%s" % mb["id"]) == PASSWORD
        assert (mb["start_hour"], mb["end_hour"], mb["skip_sundays"], mb["footer"]) == (0, 24, False, "")   # Email Outreach: any time, no footer

    def test_the_inbox_server_follows_the_outgoing_one_and_an_inbox_that_refuses_is_noted_not_fatal(self, world):
        mb = world.do(EO.connect_mailbox, world.vault, {"address": "harsh@orena.in", "password": PASSWORD, "smtp_host": "smtpout.secureserver.net"},
                      test=lambda login, pw: None, inbox=lambda login, pw: "imap.secureserver.net refused the login")
        assert mb["imap_host"] == "imap.secureserver.net" and "refused" in mb["inbox_error"]

    def test_a_refused_login_keeps_nothing(self, world):
        def refuse(login, pw):
            raise EO.EmailError("login_refused", "refused")
        with pytest.raises(EO.EmailError):
            world.do(EO.connect_mailbox, world.vault, {"address": "harsh@gmail.com", "password": "wrong"}, test=refuse)
        assert world.db.one("select count(*) from email_mailboxes") == 0

    def test_port_25_and_unknown_servers_are_refused_in_words(self, world):
        with pytest.raises(EO.EmailError, match="Port 25"):
            world.mailbox(smtp_port=25)
        with pytest.raises(EO.EmailError, match="outgoing"):
            world.do(EO.connect_mailbox, world.vault, {"address": "a@unknown-host.in", "password": "x"}, test=lambda l, p: None)

    def test_connecting_the_same_address_again_changes_its_login_not_a_second_mailbox(self, world):
        first = world.mailbox()
        again = world.mailbox(address="harsh@orena.in")
        assert again["id"] == first["id"] and world.db.one("select count(*) from email_mailboxes") == 1


# ── one message to a list ────────────────────────────────────────────────────

class TestBlast:
    def test_each_person_gets_their_own_copy_with_their_name_and_the_attachment(self, world):
        mb = world.mailbox()
        out = world.blast(mb, [person("a@acme.in", "Asha"), person("b@beta.in", "")], files=[{"name": "prices.pdf", "mime": "application/pdf", "data": PDF}])
        assert out["blast"]["total"] == 2 and out["blast"]["files"] == ["prices.pdf"] and out["skipped"] == []
        run(world, T0, 2)
        a, b = Smtp.sent
        assert (a["To"], a["Subject"]) == ("Asha <a@acme.in>", "Price list for Asha")
        assert b["Subject"] == "Price list for there" and "Dear there," in b.get_body(("plain",)).get_content()
        [att] = list(a.iter_attachments())
        assert (att.get_filename(), att.get_content()) == ("prices.pdf", b"%PDF-1.4 the price list")
        assert "In-Reply-To" not in a
        view = world.get(out)
        assert (view["state"], view["sent"], view["waiting"]) == ("done", 2, 0)

    def test_bad_twice_and_never_again_are_skipped_with_a_reason(self, world):
        mb = world.mailbox()
        world.do(EO.suppress, "gone@acme.in", "bounced")
        out = world.blast(mb, [person("a@acme.in"), person("A@acme.in"), {"email": "nope"}, person("gone@acme.in")])
        assert out["blast"]["total"] == 1
        assert sorted(s["reason"] for s in out["skipped"]) == ["listed twice", "never mail again (bounced)", "not an e-mail address"]

    def test_attachments_over_10_mb_are_refused(self, world):
        mb = world.mailbox()
        big = base64.b64encode(b"x" * (EO.MAX_FILES_BYTES + 1)).decode()
        with pytest.raises(EO.EmailError, match="10 MB"):
            world.blast(mb, [person("a@acme.in")], files=[{"name": "big.zip", "data": big}])

    def test_it_waits_for_the_start_time(self, world):
        mb = world.mailbox()
        world.blast(mb, [person("a@acme.in")], start_at=(T0 + timedelta(hours=2)).isoformat())
        assert world.send(T0 + timedelta(hours=1)) == 0
        assert world.send(T0 + timedelta(hours=2, seconds=1)) == 1


class TestPace:
    def test_one_at_a_time_never_before_the_gap(self, world):
        mb = world.mailbox()
        world.blast(mb, [person("%s@acme.in" % c) for c in "abc"], gap_seconds=30)
        assert world.send(T0) == 1
        assert world.send(T0 + timedelta(seconds=20)) == 0
        assert world.send(T0 + timedelta(seconds=30)) == 1
        assert len(Smtp.sent) == 2

    def test_the_random_extra_is_added_to_the_gap(self, world, monkeypatch):
        mb = world.mailbox()
        world.blast(mb, [person("a@acme.in"), person("b@acme.in")], gap_seconds=30, jitter_seconds=20)
        monkeypatch.setattr(EO.random, "uniform", lambda a, b: 15.0)
        world.send(T0)
        assert world.send(T0 + timedelta(seconds=40)) == 0
        assert world.send(T0 + timedelta(seconds=45)) == 1

    def test_a_list_longer_than_the_daily_cap_carries_on_the_next_day(self, world):
        mb = world.mailbox()
        out = world.blast(mb, [person("%s@acme.in" % c) for c in "abcd"], daily_cap=2)
        run(world, T0, 4)
        assert len(Smtp.sent) == 2
        view = world.do(EO.get_mailbox, mb["id"], now=T0 + timedelta(minutes=5))
        assert (view["sent_today"], view["waiting"], view["next_send_at"]) == (2, 2, at(2026, 11, 30, 0))
        run(world, at(2026, 11, 30, 0, 0, 1), 2)
        assert len(Smtp.sent) == 4 and world.get(out)["state"] == "done"

    def test_hours_and_sundays_hold_it_when_set(self, world):
        mb = world.mailbox()
        world.do(EO.update_mailbox, {"mailbox_id": mb["id"], "start_hour": 9, "end_hour": 19, "skip_sundays": True})
        world.blast(mb, [person("a@acme.in")])
        assert world.send(T0) == 0                                        # Sunday
        assert world.send(at(2026, 11, 30, 8)) == 0
        assert world.send(at(2026, 11, 30, 9)) == 1


class TestControl:
    def test_pause_resume_and_stop(self, world):
        mb = world.mailbox()
        out = world.blast(mb, [person("%s@acme.in" % c) for c in "abc"])
        world.send(T0)
        world.do(EO.set_blast_state, {"blast_id": out["blast"]["id"]}, "paused")
        assert world.send(T0 + timedelta(minutes=1)) == 0
        world.do(EO.set_blast_state, {"blast_id": out["blast"]["id"]}, "sending")
        assert world.send(T0 + timedelta(minutes=2)) == 1
        stopped = world.do(EO.set_blast_state, {"blast_id": out["blast"]["id"]}, "stopped")
        assert (stopped["state"], stopped["sent"], stopped["cancelled"]) == ("stopped", 2, 1)
        assert world.send(T0 + timedelta(minutes=3)) == 0
        with pytest.raises(EO.EmailError):
            world.do(EO.set_blast_state, {"blast_id": out["blast"]["id"]}, "sending")      # a stopped send cannot be resumed

    def test_a_crash_mid_send_never_sends_the_mail_again(self, world):
        mb = world.mailbox()
        out = world.blast(mb, [person("a@acme.in")])
        conn = world.conn()
        assert EO.claim(conn, world.vault, mb["id"], T0) is not None     # written down as "sending", then the process dies
        conn.close()
        world.send(T0 + timedelta(minutes=20))
        assert Smtp.sent == [] and world.db.one("select state from email_sends") == "unknown"
        assert world.get(out)["state"] == "done"

    def test_removing_the_mailbox_removes_its_sends(self, world):
        mb = world.mailbox()
        world.blast(mb, [person("a@acme.in"), person("b@acme.in")])
        assert world.do(EO.delete_mailbox, mb["id"]) == 2
        assert world.db.one("select count(*) from email_blasts") == 0


class TestSentCopy:
    def test_a_copy_goes_into_the_sent_folder_the_server_names(self, world):
        mb = world.mailbox()
        world.blast(mb, [person("a@acme.in")])
        world.send(T0)
        [(folder, raw)] = Imap.appended
        assert folder == '"Sent Items"' and b"Price list for Asha" in raw

    def test_not_when_switched_off_and_never_for_gmail(self, world):
        mb = world.mailbox()
        world.blast(mb, [person("a@acme.in")], copy_to_sent=False)
        world.send(T0)
        g = world.do(EO.connect_mailbox, world.vault, {"address": "h@gmail.com", "password": PASSWORD}, test=lambda l, p: None, inbox=lambda l, p: "")
        world.blast(g, [person("b@acme.in")])
        world.send(T0 + timedelta(minutes=1))
        assert len(Smtp.sent) == 2 and Imap.appended == []


class TestFailures:
    def test_a_refused_login_pauses_the_mailbox_and_the_mail_stays_due(self, world):
        mb = world.mailbox()
        out = world.blast(mb, [person("a@acme.in")])
        Smtp.refuse_login = True
        world.send(T0)
        view = world.do(EO.get_mailbox, mb["id"], now=T0)
        assert "Password not accepted" in view["last_error"] and view["paused_until"] == T0 + EO.MAILBOX_PAUSE
        Smtp.refuse_login = False
        assert world.send(T0 + timedelta(minutes=10)) == 0
        world.send(T0 + timedelta(minutes=31))
        assert len(Smtp.sent) == 1 and world.get(out)["sent"] == 1

    def test_an_address_that_does_not_exist_is_marked_and_never_mailed_again(self, world):
        mb = world.mailbox()
        out = world.blast(mb, [person("a@acme.in"), person("b@acme.in")])
        Smtp.fail = smtplib.SMTPRecipientsRefused({"a@acme.in": (550, b"5.1.1 user unknown")})
        run(world, T0, 2)
        assert world.people(out) == {"a@acme.in": "bounced", "b@acme.in": "sent"}
        assert world.get(out)["state"] == "done"
        assert world.blast(mb, [person("a@acme.in"), person("c@acme.in")])["skipped"][0]["reason"] == "never mail again (bounced)"

    def test_a_temporary_failure_is_tried_three_times(self, world):
        mb = world.mailbox()
        out = world.blast(mb, [person("a@acme.in")])
        t = T0
        for _ in range(3):
            Smtp.fail = smtplib.SMTPDataError(454, b"temporary")
            world.send(t)
            t += timedelta(minutes=16)
        assert world.people(out) == {"a@acme.in": "failed"}


# ── reading the inbox ────────────────────────────────────────────────────────

def mail(sender, subject, body, **headers):
    lines = ["From: %s" % sender, "To: harsh@orena.in", "Subject: %s" % subject, "Message-ID: <in-%s@x>" % abs(hash(body))]
    lines += ["%s: %s" % (k.replace("_", "-"), v) for k, v in headers.items()]
    return ("\r\n".join(lines) + "\r\n\r\n" + body + "\r\n").encode()


class TestInbox:
    def sent(self, world, people=("a@acme.in",)):
        mb = world.mailbox()
        out = world.blast(mb, [person(p) for p in people])
        run(world, T0, len(people))
        return out

    def test_a_late_bounce_marks_that_person_and_suppresses_the_address(self, world):
        out = self.sent(world, ("a@acme.in", "ravi@beta.in"))
        Imap.messages = [(9, mail("Mail Delivery System <MAILER-DAEMON@secureserver.net>", "Undelivered Mail Returned to Sender",
                                  "Delivery to the following recipient failed permanently:\n\n    ravi@beta.in\n\n550 5.1.1 No such user"))]
        world.read_inbox(T0 + timedelta(hours=1))
        assert world.people(out) == {"a@acme.in": "sent", "ravi@beta.in": "bounced"}
        assert world.do(EO.suppressed, ["ravi@beta.in"]) == {"ravi@beta.in": "bounced"}

    def test_a_reply_is_counted_and_an_out_of_office_is_not(self, world):
        out = self.sent(world)
        touch = Smtp.sent[0]["Message-ID"]
        Imap.messages = [(5, mail("a@acme.in", "Automatic reply: Price list", "Away until Monday.")),
                         (6, mail("Asha <a@acme.in>", "Re: Price list", "Send me the catalogue too.", In_Reply_To=touch))]
        world.read_inbox(T0 + timedelta(hours=1))
        assert world.get(out)["replied"] == 1

    def test_each_message_is_read_once(self, world):
        self.sent(world)
        Imap.messages = [(5, mail("someone@else.in", "Hello", "Unrelated"))]
        assert world.read_inbox(T0 + timedelta(hours=1)) == 0
        assert world.db.one("select inbox_last_uid from email_mailboxes") == 5
        Imap.messages.append((6, mail("a@acme.in", "Re", "Sounds good")))
        assert world.read_inbox(T0 + timedelta(hours=2)) == 1
        assert world.read_inbox(T0 + timedelta(hours=3)) == 0


# ── over HTTP ────────────────────────────────────────────────────────────────

def test_the_routes_need_the_secret_and_a_send_is_made_and_listed(world, monkeypatch):
    app = create_app(app_secrets="s", verify_token="v", connect=world.conn, internal_token=INTERNAL, graph=Graph(), vault=world.vault)
    client = TestClient(app)
    auth = {"X-Internal-Token": INTERNAL}
    body = {"tenant_id": str(world.tid), "address": "harsh@gmail.com", "password": PASSWORD}
    assert client.post("/internal/email/mailboxes/connect", json=body).status_code == 401

    def refuse(login, pw):
        raise EO.EmailError("login_refused", "Gmail refused the address and password.")
    monkeypatch.setattr(EO, "check_login", refuse)
    r = client.post("/internal/email/mailboxes/connect", json=body, headers=auth)
    assert r.status_code == 409 and r.json()["error"] == "login_refused"

    monkeypatch.setattr(EO, "check_login", lambda login, pw: None)
    monkeypatch.setattr(EO, "inbox_problem", lambda login, pw: "")
    r = client.post("/internal/email/mailboxes/connect", json=body, headers=auth)
    assert r.status_code == 200, r.text
    mb = r.json()["mailbox"]
    r = client.post("/internal/email/blasts/create", headers=auth, json={
        "tenant_id": str(world.tid), "mailbox_id": mb["id"], "subject": "Hi {name}", "body": "Hello {name}",
        "recipients": [person("a@acme.in")], "files": [{"name": "p.pdf", "data": PDF}], "gap_seconds": 8.5, "daily_cap": 0})
    assert r.status_code == 200, r.text
    blast = r.json()["blast"]
    assert (blast["total"], blast["state"], blast["files"]) == (1, "sending", ["p.pdf"])
    r = client.post("/internal/email/blasts/list", json={"tenant_id": str(world.tid)}, headers=auth)
    assert [b["id"] for b in r.json()["blasts"]] == [blast["id"]]
    r = client.post("/internal/email/blasts/pause", json={"tenant_id": str(world.tid), "blast_id": blast["id"]}, headers=auth)
    assert r.json()["blast"]["state"] == "paused"
    r = client.post("/internal/email/blasts/get", json={"tenant_id": str(world.tid), "blast_id": "nope"}, headers=auth)
    assert r.status_code == 404


# ── phases 1 and 2 (docs/EMAIL_SERVER_SEND_GAPS.md): schedule, speed, safety, follow-ups ─────────────────────────────────────────────

MONDAY = at(2026, 11, 30, 10)
FOLLOW = [{"after_days": 3, "subject": "", "body": "Hi {name}, a short nudge."}, {"after_days": 4, "subject": "Last note", "body": "Last one, {name}."}]


class TestSchedule:
    def test_a_send_keeps_to_its_own_days_hours_and_time_zone(self, world):
        mb = world.mailbox()
        world.blast(mb, [person("a@acme.in")], days=[0, 1, 2, 3, 4], start_hour=9, end_hour=18, timezone="Asia/Kolkata")
        assert world.send(T0) == 0                                        # Sunday
        assert world.send(at(2026, 11, 30, 8, 59)) == 0
        assert world.send(at(2026, 11, 30, 18, 0)) == 0
        assert world.send(at(2026, 11, 30, 9, 0)) == 1

    def test_two_sends_on_one_account_each_keep_their_own_hours(self, world):
        mb = world.mailbox()
        world.blast(mb, [person("night@acme.in")], start_hour=20, end_hour=23)
        world.blast(mb, [person("day@acme.in")], start_hour=9, end_hour=18)
        world.send(at(2026, 11, 30, 10))
        assert [m["To"] for m in Smtp.sent] == ["Asha <day@acme.in>"]

    def test_the_gap_is_a_range_in_minutes(self, world, monkeypatch):
        mb = world.mailbox()
        world.blast(mb, [person("a@acme.in"), person("b@acme.in")], gap_min_seconds=180, gap_max_seconds=360)
        view = world.do(EO.get_mailbox, mb["id"])
        assert (view["gap_seconds"], view["jitter_seconds"]) == (180, 180)
        monkeypatch.setattr(EO.random, "uniform", lambda a, b: b)
        world.send(MONDAY)
        assert world.send(MONDAY + timedelta(minutes=5)) == 0
        assert world.send(MONDAY + timedelta(minutes=6)) == 1

    def test_bad_schedules_are_refused(self, world):
        mb = world.mailbox()
        for bad in ({"days": []}, {"start_hour": 18, "end_hour": 9}, {"timezone": "Mars/Base"}):
            with pytest.raises(EO.EmailError):
                world.blast(mb, [person("a@acme.in")], **bad)


class TestFollowUps:
    def test_follow_ups_go_on_their_days_in_the_same_thread_without_the_attachment(self, world):
        mb = world.mailbox()
        out = world.blast(mb, [person("a@acme.in", "Asha")], followups=FOLLOW, files=[{"name": "p.pdf", "data": PDF}])
        world.send(MONDAY)
        assert world.send(MONDAY + timedelta(days=2)) == 0
        world.send(MONDAY + timedelta(days=3, minutes=1))
        world.send(MONDAY + timedelta(days=7, minutes=2))
        first, second, third = Smtp.sent
        assert second["Subject"] == "Re: Price list for Asha" and second["In-Reply-To"] == first["Message-ID"]
        assert third["Subject"] == "Last note" and "Last one, Asha." in third.get_body(("plain",)).get_content()
        assert len(list(first.iter_attachments())) == 1 and list(second.iter_attachments()) == []
        view = world.get(out)
        assert (view["state"], view["sent"], view["followups_sent"], view["followups"]) == ("done", 1, 2, 2)

    def test_a_reply_stops_the_follow_ups_for_that_person_only(self, world):
        mb = world.mailbox()
        out = world.blast(mb, [person("a@acme.in"), person("b@acme.in")], followups=FOLLOW)
        run(world, MONDAY, 2)
        Imap.messages = [(5, mail("a@acme.in", "Re: Price list", "Yes, send the catalogue", In_Reply_To=Smtp.sent[0]["Message-ID"]))]
        world.read_inbox(MONDAY + timedelta(hours=1))
        run(world, MONDAY + timedelta(days=3, minutes=1), 2)
        assert [m["To"] for m in Smtp.sent[2:]] == ["Asha <b@acme.in>"]
        assert world.people(out) == {"a@acme.in": "replied", "b@acme.in": "following up"}

    def test_an_out_of_office_stops_follow_ups_only_when_asked(self, world):
        mb = world.mailbox()
        stop = world.blast(mb, [person("a@acme.in")], followups=FOLLOW)
        keep = world.blast(mb, [person("b@acme.in")], followups=FOLLOW, stop_on_auto_reply=False)
        run(world, MONDAY, 2)
        Imap.messages = [(5, mail("a@acme.in", "Automatic reply: Price list", "Away")), (6, mail("b@acme.in", "Out of office", "Away"))]
        world.read_inbox(MONDAY + timedelta(hours=1))
        assert world.get(stop)["auto_replied"] == 1 and world.get(keep)["auto_replied"] == 0
        assert world.people(keep) == {"b@acme.in": "following up"}

    def test_at_most_three_follow_ups(self, world):
        mb = world.mailbox()
        with pytest.raises(EO.EmailError, match="At most 3"):
            world.blast(mb, [person("a@acme.in")], followups=[{"after_days": 1, "body": "x"}] * 4)


class TestSafety:
    def test_a_send_pauses_itself_when_too_many_bounce(self, world):
        mb = world.mailbox()
        out = world.blast(mb, [person("p%02d@acme.in" % i) for i in range(12)], bounce_pause_percent=10)
        t = MONDAY
        for i in range(10):
            if i in (3, 7):
                Smtp.fail = smtplib.SMTPRecipientsRefused({"x": (550, b"5.1.1 user unknown")})
            world.send(t)
            t += timedelta(seconds=11)
        view = world.get(out)
        assert (view["state"], view["bounced"]) == ("paused", 2) and "2 of 10 bounced" in view["paused_reason"]
        assert world.send(t) == 0
        resumed = world.do(EO.set_blast_state, {"blast_id": out["blast"]["id"]}, "sending")
        assert resumed["paused_reason"] is None

    def test_one_click_unsubscribe_when_the_server_knows_its_address(self, world, monkeypatch):
        mb = world.mailbox()
        monkeypatch.setenv("PUBLIC_URL", "https://wa.example.com")
        world.blast(mb, [person("a@acme.in")])
        world.blast(mb, [person("b@acme.in")], one_click_unsubscribe=False)
        run(world, MONDAY, 2)
        a, b = Smtp.sent
        assert a["List-Unsubscribe"].startswith("<https://wa.example.com/u/") and a["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
        assert b["List-Unsubscribe"] == "<mailto:harsh@orena.in?subject=STOP>" and "List-Unsubscribe-Post" not in b

    def test_the_unsubscribe_page_asks_on_get_and_acts_on_post(self, world):
        mb = world.mailbox()
        out = world.blast(mb, [person("a@acme.in")], followups=FOLLOW)
        world.send(MONDAY)
        token = world.db.one("select unsub_token from email_enrolments")
        app = create_app(app_secrets="s", verify_token="v", connect=world.conn, graph=Graph(), vault=world.vault)
        client = TestClient(app)
        page = client.get("/u/" + token)
        assert page.status_code == 200 and "Unsubscribe" in page.text and "harsh@orena.in" in page.text
        assert world.people(out) == {"a@acme.in": "following up"}            # a link scanner's GET changes nothing
        done = client.post("/u/" + token, data={"List-Unsubscribe": "One-Click"})
        assert "will not get further e-mails" in done.text
        assert world.people(out) == {"a@acme.in": "unsubscribed"} and world.get(out)["unsubscribed"] == 1
        assert world.do(EO.suppressed, ["a@acme.in"]) == {"a@acme.in": "unsubscribed"}
        assert world.send(MONDAY + timedelta(days=4)) == 0
        assert "not valid" in client.get("/u/nobody").text

    def test_a_test_mail_goes_now_to_the_owner_as_the_first_person_gets_it(self, world):
        mb = world.mailbox()
        out = world.do(EO.send_test, world.vault, {"mailbox_id": mb["id"], "to": "me@orena.in", "subject": "Price list for {name}",
                                                   "body": "Dear {name}", "as_name": "Asha", "files": [{"name": "p.pdf", "data": PDF}]},
                       smtp_factory=Smtp)
        assert out == {"sent_to": "me@orena.in"}
        [m] = Smtp.sent
        assert (m["To"], m["Subject"]) == ("me@orena.in", "[Test] Price list for Asha") and len(list(m.iter_attachments())) == 1
        assert world.db.one("select count(*) from email_sends") == 0         # not counted, not logged


# ── versions: several wordings of one send (10-Dec-2026) ─────────────────────

V = [{"subject": "Price list for {name}", "body": "Dear {name},\n\nOur new price list is attached."},
     {"subject": "{name}, our new prices", "body": "Hello {name},\n\nThe new price list is attached."}]


class TestVersions:
    def test_each_person_gets_the_version_the_app_chose_with_their_name(self, world):
        mb = world.mailbox()
        out = world.blast(mb, [{**person("a@acme.in", "Asha"), "version": 1}, {**person("b@acme.in", "Ravi"), "version": 0}], versions=V)
        run(world, T0, 2)
        a, b = Smtp.sent
        assert (a["Subject"], b["Subject"]) == ("Asha, our new prices", "Price list for Ravi")
        assert "Hello Asha," in a.get_body(("plain",)).get_content()
        assert world.get(out)["versions"] == 2

    def test_no_choice_means_one_at_random_and_follow_ups_reply_to_the_persons_own_subject(self, world, monkeypatch):
        monkeypatch.setattr(EO.random, "randrange", lambda n: 1)
        mb = world.mailbox()
        world.blast(mb, [person("a@acme.in", "Asha")], versions=V, followups=FOLLOW)
        world.send(MONDAY)
        world.send(MONDAY + timedelta(days=3, minutes=1))
        first, second = Smtp.sent
        assert first["Subject"] == "Asha, our new prices" and second["Subject"] == "Re: Asha, our new prices"

    def test_a_send_without_versions_is_as_before(self, world):
        mb = world.mailbox()
        out = world.blast(mb, [person("a@acme.in", "Asha")])
        run(world, T0, 1)
        assert Smtp.sent[0]["Subject"] == "Price list for Asha" and world.get(out)["versions"] == 1

    def test_bad_versions_are_refused(self, world):
        mb = world.mailbox()
        for bad in ([{"subject": "x"}], V * 5, "two", [{"subject": "", "body": "b"}]):
            with pytest.raises(EO.EmailError):
                world.blast(mb, [person("a@acme.in")], versions=bad)

    def test_an_out_of_range_choice_falls_back_to_one_of_the_versions(self, world):
        mb = world.mailbox()
        world.blast(mb, [{**person("a@acme.in", "Asha"), "version": 9}, {**person("b@acme.in", "Ravi"), "version": True}], versions=V)
        run(world, T0, 2)
        assert {m["Subject"] for m in Smtp.sent} <= {"Price list for Asha", "Asha, our new prices", "Price list for Ravi", "Ravi, our new prices"}
def test_a_new_mailbox_is_kept_on_the_live_database_setup(world, as_live):
    conn = world.conn()
    try:
        with conn.cursor() as cur:                      # the live server hands every id over as text
            d = {"address": "harsh@orena.in", "password": PASSWORD, "smtp_host": "smtpout.secureserver.net"}
            mb = EO.connect_mailbox(cur, str(world.tid), world.vault, d, test=lambda login, pw: None, inbox=lambda login, pw: "")
        conn.commit()
    finally:
        conn.close()
    assert mb["address"] == "harsh@orena.in"
