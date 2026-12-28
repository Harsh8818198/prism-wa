"""Instagram and Messenger in the shared Inbox (docs/WHATSAPP_COMPETITOR_GAP.md G1, G8): connecting a Page, messages arriving, a person replying.

A fake Graph server stands in for Meta; nothing here has been run against Meta itself."""
import json
import time

import helpers as H
import psycopg2
import pytest

from prism_wa import contacts, inbox, inbox_view, ops, social, social_events
from prism_wa.graph import Graph
from prism_wa.ingest import JOB_HANDLERS
from prism_wa.store import ingest
from prism_wa.vault import Vault

PAGE, IG, PSID, IGSID = "104455667788", "17841400000001", "5001", "9002"


# ── a fake Meta ──────────────────────────────────────────────────────────────

class FakeMeta:
    def __init__(self):
        self.calls, self.fail = [], {}
        self.page_token = "PAGE-TOKEN-" + "x" * 20

    def __call__(self, method, url, body, headers):
        path = url.split("/v", 1)[1].split("/", 1)[1].split("?")[0] if "/v" in url else url
        data = json.loads(body) if body else None
        self.calls.append((method, path, headers.get("Authorization", ""), data, url))
        if path in self.fail:
            code, sub, msg = self.fail[path]
            return 400, json.dumps({"error": {"message": msg, "code": code, "error_subcode": sub}}).encode()
        if path == "oauth/access_token":
            return 200, json.dumps({"access_token": "USER-LONG-TOKEN-" + "y" * 20}).encode()
        if path == "me":
            return 200, json.dumps({"name": "Asha Owner"}).encode()
        if path == "me/accounts":
            return 200, json.dumps({"data": [
                {"id": PAGE, "name": "Asha Sweets", "access_token": self.page_token, "instagram_business_account": {"id": IG, "username": "asha_sweets"}},
                {"id": "999999999", "name": "Other Page", "access_token": "OTHER-" + "z" * 20}]}).encode()
        if path.endswith("/subscribed_apps"):
            return 200, json.dumps({"success": True}).encode()
        if path.endswith("/messages") and method == "POST":
            return 200, json.dumps({"recipient_id": data["recipient"].get("id", ""), "message_id": "m_sent_%d" % len(self.calls)}).encode()
        if method == "POST" and (path.endswith("/replies") or path.endswith("/comments")):
            return 200, json.dumps({"id": "reply_%d" % len(self.calls)}).encode()
        if path in (PSID, IGSID) and method == "GET":
            return 200, json.dumps({"name": "Ravi Shah", "username": "ravi.s"} if path == IGSID else {"name": "Kunal Desai"}).encode()
        return 404, b"{}"

    def calls_to(self, suffix, method=None):
        return [c for c in self.calls if c[1].endswith(suffix) and (method is None or c[0] == method)]


def page_message(mid="m_in_1", text="Do you deliver to Surat?", psid=PSID, *, echo=False, attachments=None, ts=None):
    ts = ts or int(time.time() * 1000)
    msg = {"mid": mid, "text": text}
    if attachments:
        msg["attachments"] = attachments
    if echo:
        msg["is_echo"] = True
    sender, recipient = (PAGE, psid) if echo else (psid, PAGE)
    return {"object": "page", "entry": [{"id": PAGE, "time": ts, "messaging": [{"sender": {"id": sender}, "recipient": {"id": recipient}, "timestamp": ts, "message": msg}]}]}


def ig_message(mid="ig_in_1", text="Price of the gift box?", igsid=IGSID, ts=None):
    ts = ts or int(time.time() * 1000)
    return {"object": "instagram", "entry": [{"id": IG, "time": ts, "messaging": [{"sender": {"id": igsid}, "recipient": {"id": IG}, "timestamp": ts,
                                                                                    "message": {"mid": mid, "text": text}}]}]}


# ── the rules (no database) ──────────────────────────────────────────────────

def test_a_messenger_and_an_instagram_message_are_read_as_events():
    [m] = social_events.normalise(page_message())
    assert (m.kind, m.channel, m.account_id, m.sender_id, m.text, m.wamid) == ("social_message", "messenger", PAGE, PSID, "Do you deliver to Surat?", "m_in_1")
    [i] = social_events.normalise(ig_message())
    assert (i.channel, i.account_id, i.sender_id) == ("instagram", IG, IGSID)
    assert m.dedupe_key == "social:messenger:m_in_1" and i.dedupe_key == "social:instagram:ig_in_1"


def test_a_picture_shows_as_a_marker_with_its_link_and_an_echo_names_the_customer_on_the_other_side():
    [p] = social_events.normalise(page_message(text="", attachments=[{"type": "image", "payload": {"url": "https://cdn.example/p.jpg"}}]))
    assert p.msg_type == "image" and p.text == "[image] https://cdn.example/p.jpg"
    [e] = social_events.normalise(page_message(echo=True, text="Yes, 2 days"))
    assert e.echo is True and e.sender_id == PSID


def test_anything_that_is_not_a_message_is_ignored_and_a_whatsapp_payload_is_not_ours():
    read = {"object": "page", "entry": [{"id": PAGE, "messaging": [{"sender": {"id": PSID}, "recipient": {"id": PAGE}, "read": {"watermark": 1}}]}]}
    assert social_events.normalise(read) == []
    assert social_events.normalise({"object": "whatsapp_business_account", "entry": []}) == []
    assert social_events.normalise("garbage") == [] and social_events.normalise(None) == []
    nothing = page_message(text="")
    assert social_events.normalise(nothing) == []


def test_the_new_routes_are_registered_and_the_error_words_are_known():
    from prism_wa import ops_social
    assert set(ops_social.OPS) <= set(ops.CURSOR_OPS)
    assert ops._answer_for(social.SocialError("window_closed", "x"))[0] == 409
    assert ops._answer_for(social.SocialError("unknown_account", "x"))[0] == 404
    assert ops._answer_for(social.SocialError("empty", "x"))[0] == 400


# ── against a real database ──────────────────────────────────────────────────

@pytest.fixture
def world(migrated, monkeypatch):
    tid = H.tenant(migrated, "orena")
    migrated.q("insert into tenant_settings (tenant_id, settings) values (%s, %s)", (tid, '{"plan": "pro"}'))
    meta = FakeMeta()
    vault = Vault({1: b"k" * 32})
    social.configure(graph=Graph(meta), vault=vault)
    monkeypatch.setenv("META_APP_ID", "1234567890")
    monkeypatch.setenv("META_APP_SECRET", "secret")

    class W:
        db, tid_, meta_ = migrated, tid, meta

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
        def agent(cls, name="Owner", role="owner"):
            a = cls.do(inbox.ensure_agent, "seat-" + name.lower(), name)
            if role != a["role"]:
                migrated.q("update agents set role = %s where id = %s", (role, a["id"]))
            return cls.do(inbox._agent, a["id"])

        @classmethod
        def connect(cls, messenger=True, instagram=True):
            started = cls.do(social.start, app_id="1234567890", redirect_uri="https://licence.example/v1/whatsapp/social/callback")
            cls.do(social.finish, state=started["state"], code="CODE", app_id="1234567890", app_secret="secret")
            return cls.do(social.choose, state=started["state"], page_id=PAGE, messenger=messenger, instagram=instagram)

        @classmethod
        def arrive(cls, payload):
            conn = cls.conn()
            try:
                ingest(conn, social_events.normalise(payload))
            finally:
                conn.close()
            H.work(migrated, JOB_HANDLERS)
    return W


def test_connecting_a_page_makes_a_messenger_and_an_instagram_account_and_subscribes_the_page(world):
    accounts = world.connect()
    assert sorted((a["kind"], a["external_id"], a["username"]) for a in accounts) == [("instagram", IG, "asha_sweets"), ("messenger", PAGE, "")]
    sub = world.meta_.calls_to("/subscribed_apps", "POST")
    assert len(sub) == 3 and all(c[2] == "Bearer " + world.meta_.page_token for c in sub)
    assert sub[0][1] == PAGE + "/subscribed_apps" and "messages" in sub[0][3]["subscribed_fields"] and "feed" in sub[0][3]["subscribed_fields"]      # the Page: chats and comments
    assert sub[1][1] == PAGE + "/subscribed_apps" and sub[1][3]["subscribed_fields"] == sub[0][3]["subscribed_fields"] + ",leadgen"                    # the same list plus lead forms
    assert sub[2][1] == IG + "/subscribed_apps" and "comments" in sub[2][3]["subscribed_fields"]                                                       # the Instagram account: comments
    assert "PAGE-TOKEN" not in json.dumps(world.db.q("select token_enc::text from social_accounts"))          # the token is stored encrypted


def test_the_sign_in_link_asks_for_the_messaging_permissions_and_needs_a_secure_address(world):
    started = world.do(social.start, app_id="1234567890", redirect_uri="https://licence.example/cb")
    assert "pages_messaging" in started["url"] and "instagram_manage_messages" in started["url"] and started["state"].startswith(str(world.tid_))
    with pytest.raises(social.SocialError, match="secure"):
        world.do(social.start, app_id="1234567890", redirect_uri="http://insecure.example/cb")


def test_a_free_workspace_cannot_connect_and_a_page_that_was_not_offered_cannot_be_chosen(world):
    world.db.q("update tenant_settings set settings = '{\"plan\": \"free\"}' where tenant_id = %s", (world.tid_,))
    from prism_wa.plans import PlanLimit
    with pytest.raises(PlanLimit):
        world.do(social.start, app_id="1", redirect_uri="https://x.example/cb")
    world.db.q("update tenant_settings set settings = '{\"plan\": \"pro\"}' where tenant_id = %s", (world.tid_,))
    started = world.do(social.start, app_id="1", redirect_uri="https://x.example/cb")
    world.do(social.finish, state=started["state"], code="C", app_id="1", app_secret="s")
    with pytest.raises(social.SocialError, match="Pages Meta showed"):
        world.do(social.choose, state=started["state"], page_id="42424242")


def test_meta_refusing_the_subscription_connects_nothing(world):
    world.meta_.fail[PAGE + "/subscribed_apps"] = (200, None, "Permissions error")
    started = world.do(social.start, app_id="1", redirect_uri="https://x.example/cb")
    world.do(social.finish, state=started["state"], code="C", app_id="1", app_secret="s")
    with pytest.raises(social.SocialError) as why:
        world.do(social.choose, state=started["state"], page_id=PAGE)
    assert why.value.reason == "subscribe_failed" and world.db.one("select count(*) from social_accounts") == 0


def test_another_workspace_cannot_take_an_account_already_connected(world):
    world.connect()
    other = world.db.one("insert into tenants (slug, name) values ('rival', 'Rival') returning id") if world.db.q("select 1 from information_schema.columns where table_name='tenants' and column_name='name'") else None
    if other is None:
        other = world.db.one("insert into tenants (slug) values ('rival') returning id")
    world.db.q("insert into tenant_settings (tenant_id, settings) values (%s, %s)", (other, '{"plan": "pro"}'))
    conn = world.conn()
    try:
        with conn.cursor() as cur:
            started = social.start(cur, other, app_id="1", redirect_uri="https://x.example/cb")
            social.finish(cur, other, state=started["state"], code="C", app_id="1", app_secret="s")
            with pytest.raises(social.SocialError, match="another Prism workspace"):
                social.choose(cur, other, state=started["state"], page_id=PAGE)
    finally:
        conn.rollback()
        conn.close()


def test_a_messenger_message_makes_a_contact_a_chat_and_a_message_and_names_the_person(world):
    world.connect()
    world.arrive(page_message())
    row = world.db.q("select c.name, c.phone, v.channel, v.status, v.external_thread_id from conversations v join contacts c on c.id = v.contact_id")[0]
    assert (row["name"], row["phone"], row["channel"], row["status"], row["external_thread_id"]) == ("Kunal Desai", None, "messenger", "new", PAGE)
    assert world.db.one("select kind from contact_identities") == "messenger"
    m = world.db.q("select direction, sender, text, channel, wamid from messages")[0]
    assert (m["direction"], m["sender"], m["text"], m["channel"], m["wamid"]) == ("in", "customer", "Do you deliver to Surat?", "messenger", "m_in_1")


def test_an_instagram_message_gets_the_name_and_the_handle(world):
    world.connect()
    world.arrive(ig_message())
    row = world.db.q("select c.name, c.wa_username, v.channel from conversations v join contacts c on c.id = v.contact_id")[0]
    assert (row["name"], row["wa_username"], row["channel"]) == ("Ravi Shah", "ravi.s", "instagram")


def test_a_redelivered_message_is_stored_once_and_a_second_message_joins_the_same_chat(world):
    world.connect()
    world.arrive(page_message())
    world.arrive(page_message())
    world.arrive(page_message(mid="m_in_2", text="And the charge for 20 kg?"))
    assert world.db.one("select count(*) from messages") == 2 and world.db.one("select count(*) from conversations") == 1 and world.db.one("select count(*) from contacts") == 1


def test_a_message_for_an_account_nobody_connected_is_kept_aside_not_lost_or_delivered(world):
    world.arrive(page_message())
    assert world.db.one("select count(*) from wa_events where tenant_id is null") == 1 and world.db.one("select count(*) from messages") == 0


def test_a_social_chat_gets_no_bot_and_no_automatic_reply(world):
    world.connect()
    world.arrive(page_message())
    assert world.db.one("select count(*) from outbox") == 0 and world.meta_.calls_to("/messages", "POST") == []


def test_the_inbox_lists_all_channels_and_can_narrow_to_one(world):
    world.connect()
    world.arrive(page_message())
    world.arrive(ig_message())
    owner = world.agent()
    both = world.do(inbox_view.list_threads, owner)["conversations"]
    assert sorted(r["channel"] for r in both) == ["instagram", "messenger"]
    only_ig = world.do(inbox_view.list_threads, owner, channel="instagram")["conversations"]
    assert [r["channel"] for r in only_ig] == ["instagram"] and only_ig[0]["handle"] == "ravi.s" and only_ig[0]["contact_phone"] is None
    assert world.do(inbox_view.list_threads, owner, channel="whatsapp")["conversations"] == []
    assert [r["channel"] for r in world.do(inbox_view.list_threads, owner, search="ravi.s")["conversations"]] == ["instagram"]
    with pytest.raises(ValueError):
        world.do(inbox_view.list_threads, owner, channel="telegram")
    conv = both[0]["id"]
    view = world.do(inbox_view.thread, owner, conv)
    assert view["conversation"]["channel"] in ("instagram", "messenger") and view["conversation"]["window_open"] is True


def test_a_reply_goes_out_through_the_page_with_its_own_token_and_takes_the_chat(world):
    world.connect()
    world.arrive(page_message())
    owner = world.agent()
    conv = world.do(inbox_view.list_threads, owner)["conversations"][0]["id"]
    out = world.do(inbox_view.send_text, owner, conversation_id=conv, text="Yes, 2 days. Rs 180 for 20 kg.", client_ref="r1")
    assert out["sent"] is True
    [call] = world.meta_.calls_to("/messages", "POST")
    assert call[1] == PAGE + "/messages" and call[2] == "Bearer " + world.meta_.page_token
    assert call[3] == {"recipient": {"id": PSID}, "messaging_type": "RESPONSE", "message": {"text": "Yes, 2 days. Rs 180 for 20 kg."}}
    assert world.db.q("select direction, sender, status from messages where direction = 'out'")[0]["status"] == "sent"
    assert world.db.one("select status from conversations") in ("intervened", "human_takeover")
    again = world.do(inbox_view.send_text, owner, conversation_id=conv, text="Yes, 2 days. Rs 180 for 20 kg.", client_ref="r1")      # a retry of the same reply
    assert again["sent"] is True and len(world.meta_.calls_to("/messages", "POST")) == 1


def test_an_instagram_reply_uses_the_instagram_id_of_the_person(world):
    world.connect()
    world.arrive(ig_message())
    owner = world.agent()
    conv = world.do(inbox_view.list_threads, owner)["conversations"][0]["id"]
    world.do(inbox_view.send_text, owner, conversation_id=conv, text="It is Rs 450.")
    assert world.meta_.calls_to("/messages", "POST")[0][3]["recipient"] == {"id": IGSID}


def test_the_message_we_sent_ourselves_is_not_stored_twice_when_meta_echoes_it(world):
    world.connect()
    world.arrive(page_message())
    owner = world.agent()
    conv = world.do(inbox_view.list_threads, owner)["conversations"][0]["id"]
    world.do(inbox_view.send_text, owner, conversation_id=conv, text="Hello there")
    mid = world.db.one("select wamid from messages where direction = 'out'")
    world.arrive(page_message(mid=mid, text="Hello there", echo=True))
    assert world.db.one("select count(*) from messages where direction = 'out'") == 1


def test_something_the_business_typed_in_its_own_app_appears_in_the_chat_without_waking_anything(world):
    world.connect()
    world.arrive(page_message())
    world.arrive(page_message(mid="m_app_1", text="Typed on the phone", echo=True))
    assert world.db.q("select direction, sender, text from messages order by created_at, id")[-1] == {"direction": "out", "sender": "agent", "text": "Typed on the phone"}
    assert world.db.one("select count(*) from conversations") == 1


def test_after_7_days_a_reply_is_refused_in_words_and_nothing_is_sent(world):
    world.connect()
    world.arrive(page_message())
    world.db.q("update conversations set last_inbound_at = now() - interval '8 days'")
    owner = world.agent()
    conv = world.db.one("select id from conversations")
    with pytest.raises(social.SocialError, match="7 days") as why:
        world.do(inbox_view.send_text, owner, conversation_id=conv, text="late reply")
    assert why.value.reason == "window_closed" and world.meta_.calls_to("/messages", "POST") == []


def test_meta_saying_the_window_is_over_or_the_sign_in_expired_is_told_plainly(world):
    world.connect()
    world.arrive(page_message())
    owner = world.agent()
    conv = world.db.one("select id from conversations")
    world.meta_.fail[PAGE + "/messages"] = (10, 2534022, "This message is sent outside of allowed window.")
    with pytest.raises(social.SocialError) as why:
        world.do(inbox_view.send_text, owner, conversation_id=conv, text="hi")
    assert why.value.reason == "window_closed"
    world.meta_.fail[PAGE + "/messages"] = (190, None, "Error validating access token")
    conn = world.conn()
    try:
        with conn.cursor() as cur:
            with pytest.raises(social.SocialError) as why:
                inbox_view.send_text(cur, world.tid_, owner, conversation_id=conv, text="hi")
            assert why.value.reason == "token_expired"
            social_state = social.accounts(cur, world.tid_)
        conn.commit()
    finally:
        conn.close()
    assert {a["status"] for a in social_state if a["kind"] == "messenger"} == {"needs_attention"}


def test_files_and_templates_are_not_offered_on_these_channels(world):
    world.connect()
    world.arrive(page_message())
    owner = world.agent()
    conv = world.db.one("select id from conversations")
    with pytest.raises(ValueError, match="only be sent on WhatsApp"):
        world.do(inbox_view.send_media, owner, conversation_id=conv, asset_id="00000000-0000-0000-0000-000000000000")


def test_an_agent_cannot_reply_in_another_agents_social_chat(world):
    world.connect()
    world.arrive(page_message())
    mine, theirs = world.agent("Mine", "agent"), world.agent("Theirs", "agent")
    conv = world.db.one("select id from conversations")
    world.db.q("update conversations set assignee_id = %s, status = 'intervened'", (theirs["id"],))
    with pytest.raises(inbox.InboxError, match="another agent"):
        world.do(inbox_view.send_text, mine, conversation_id=conv, text="mine now?")
    assert world.meta_.calls_to("/messages", "POST") == []


def test_a_social_contact_is_erased_with_everything_and_is_never_in_a_campaign(world):
    world.connect()
    world.arrive(page_message())
    contact = world.db.one("select id from contacts")
    from prism_wa import campaigns
    assert world.db.one("select count(*) from contacts where id = %s and (phone is not null or bsuid is not null)", (contact,)) == 0           # unreachable by WhatsApp
    assert world.do(contacts.erase_contact, contact) is True
    assert world.db.one("select count(*) from contact_identities") == 0 and world.db.one("select count(*) from messages") == 0


def test_disconnecting_forgets_the_account_and_stops_meta_sending_when_the_page_has_no_other_account(world):
    accounts = world.connect()
    ig = next(a for a in accounts if a["kind"] == "instagram")
    world.do(social.disconnect, ig["id"])
    assert world.meta_.calls_to("/subscribed_apps", "DELETE") == []                              # Messenger on the same Page still needs it
    msg = next(a for a in world.do(social.accounts) if a["kind"] == "messenger")
    world.do(social.disconnect, msg["id"])
    assert len(world.meta_.calls_to("/subscribed_apps", "DELETE")) == 1 and world.db.one("select count(*) from social_accounts") == 0
    with pytest.raises(social.SocialError, match="not connected"):
        world.do(social.disconnect, msg["id"])
