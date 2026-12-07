"""Copying a business's approved templates from its old account into the connected one, through the internal route."""
import json
import os
from urllib.parse import parse_qs, urlsplit

import helpers as H
import payloads as P
import psycopg2
import pytest
from fastapi.testclient import TestClient

from prism_wa import template_copy
from prism_wa.graph import Graph
from prism_wa.main import create_app
from prism_wa.vault import Vault

TOKEN = "EAAB-stored-token"
TYPED = "EAAB-typed-system-user-token"
OLD = "555000111222"
INTERNAL = "internal-shared-secret"
AUTH = {"X-Internal-Token": INTERNAL}
BODY = [{"type": "BODY", "text": "Hello, your order is packed and leaves our warehouse tomorrow morning."}]


class Meta:
    def __init__(self):
        self.calls = []
        self.old = [{"id": "11", "name": "order_ready", "language": "en_US", "status": "APPROVED"},
                    {"id": "12", "name": "old_offer", "language": "en_US", "status": "APPROVED"},
                    {"id": "13", "name": "refused_one", "language": "en_US", "status": "REJECTED"}]
        self.refuse_read = self.refuse_copy = None
        self.answer = {"migrated_templates": ["901"], "failed_templates": {"12": "Incorrect category"}}

    def __call__(self, method, url, data, headers):
        self.calls.append({"method": method, "url": url, "auth": headers.get("Authorization")})
        path = urlsplit(url).path
        if method == "GET" and path.endswith("/%s/message_templates" % OLD):
            if self.refuse_read:
                return 400, json.dumps({"error": {"message": self.refuse_read, "code": 100}}).encode()
            return 200, json.dumps({"data": self.old}).encode()
        if method == "POST" and path.endswith("/%s/migrate_message_templates" % P.WABA):
            if self.refuse_copy:
                return 400, json.dumps({"error": {"message": self.refuse_copy, "code": 100}}).encode()
            return 200, json.dumps(self.answer).encode()
        if method == "GET" and path.endswith("/%s/message_templates" % P.WABA):
            return 200, json.dumps({"data": [{"id": "901", "name": "order_ready", "language": "en_US", "status": "APPROVED",
                                              "category": "UTILITY", "components": BODY}]}).encode()
        return 404, b"{}"


@pytest.fixture
def world(migrated):
    vault = Vault({1: os.urandom(32)})
    tenant_id, _number = H.onboard(migrated)
    blob, ver = vault.encrypt(TOKEN, context=P.WABA)
    migrated.q("update wabas set token_enc = %s, key_ver = %s", (psycopg2.Binary(blob), ver))
    meta = Meta()
    client = TestClient(create_app(app_secrets="s", verify_token="v", connect=lambda: psycopg2.connect(migrated.dsn),
                                   internal_token=INTERNAL, graph=Graph(meta), vault=vault, app_id="APP1"))

    class W:
        db, tid, meta_ = migrated, tenant_id, meta

        @staticmethod
        def copy(**body):
            body.setdefault("tenant_id", str(tenant_id))
            body.setdefault("source_waba_id", OLD)
            return client.post("/internal/templates/copy", json=body, headers=AUTH)
    return W


def test_approved_templates_are_copied_listed_and_a_refusal_is_named(world):
    r = world.copy(access_token=TYPED)
    assert r.status_code == 200, r.text
    out = r.json()
    assert (out["copied"], out["approved"], out["more"]) == (1, 2, False)
    assert out["not_copied"] == [{"name": "old_offer", "reason": "Incorrect category"}]
    assert world.db.one("select name from templates") == "order_ready"      # listed at once, no second button
    post = next(c for c in world.meta_.calls if c["method"] == "POST")
    query = parse_qs(urlsplit(post["url"]).query)
    assert query["source_waba_id"] == [OLD] and query["page_number"] == ["0"] and post["auth"] == "Bearer " + TYPED


def test_the_typed_token_is_never_stored_or_returned(world):
    r = world.copy(access_token=TYPED)
    assert TYPED not in r.text
    for row in world.db.q("select table_name from information_schema.tables where table_schema = 'public'"
                          " and table_type = 'BASE TABLE'"):
        table = row["table_name"] if isinstance(row, dict) else row[0]
        assert world.db.one('select count(*) from "%s" t where t::text like %%s' % table, ("%" + TYPED + "%",)) == 0, table


def test_without_a_typed_token_the_connected_accounts_own_is_used(world):
    assert world.copy().status_code == 200
    assert {c["auth"] for c in world.meta_.calls} == {"Bearer " + TOKEN}


@pytest.mark.parametrize("bad", ["", "abc", "12/../me", "555?x=1", "1234"])
def test_only_a_plain_account_number_reaches_meta(world, bad):
    r = world.copy(source_waba_id=bad)
    assert r.status_code in (400, 422), r.text
    assert world.meta_.calls == []


def test_the_connected_account_itself_and_another_workspaces_are_refused(world, monkeypatch):
    monkeypatch.setattr(template_copy, "_ID", __import__("re").compile(r"[\w-]+"))
    assert "connected here" in world.copy(source_waba_id=P.WABA).json()["message"]
    other = world.db.one("insert into tenants (slug, name) values ('other-co', 'Other') returning id")
    world.db.q("insert into wabas (tenant_id, waba_id) values (%s, %s)", (other, OLD))
    assert "another workspace" in world.copy().json()["message"]
    assert world.meta_.calls == []


def test_a_token_that_cannot_open_the_old_account_says_so(world):
    world.meta_.refuse_read = "Unsupported get request."
    r = world.copy()
    assert r.status_code == 400 and "would not open the old account" in r.json()["message"]
    assert not any(c["method"] == "POST" for c in world.meta_.calls)


def test_metas_refusal_to_copy_is_passed_on_in_words(world):
    world.meta_.refuse_copy = "Accounts are not owned by the same business."
    r = world.copy()
    assert r.status_code == 400 and "same business" in r.json()["message"]


def test_nothing_approved_means_nothing_is_asked_of_meta(world):
    world.meta_.old = [{"id": "13", "name": "refused_one", "language": "en_US", "status": "REJECTED"}]
    out = world.copy().json()
    assert (out["copied"], out["approved"], out["more"]) == (0, 0, False)
    assert not any(c["method"] == "POST" for c in world.meta_.calls)


def test_a_full_page_says_there_is_more(world):
    world.meta_.answer = {"migrated_templates": [str(n) for n in range(template_copy.PAGE)], "failed_templates": {}}
    assert world.copy(page=0).json()["more"] is True
    world.copy(page=1)
    post = [c for c in world.meta_.calls if c["method"] == "POST"][-1]
    assert parse_qs(urlsplit(post["url"]).query)["page_number"] == ["1"]


def test_a_workspace_with_no_number_is_told_to_connect_first(world):
    other = world.db.one("insert into tenants (slug, name) values ('fresh-co', 'Fresh') returning id")
    r = world.copy(tenant_id=str(other))
    assert r.status_code == 409 and "Connect your number first" in r.json()["message"]
