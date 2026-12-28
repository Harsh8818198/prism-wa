"""Scheduling an Instagram post, reel or story (social_posts.py). Against the same fake Meta as test_social.py plus the publishing endpoints; nothing here has run against Meta."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from prism_wa import media, ops, ops_posts, social, social_posts as sp
from prism_wa.graph import Graph
from prism_wa.media_store import LocalStore
from test_social import FakeMeta, IG, PAGE, world   # noqa: F401  (world is the fixture)

T0 = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)
JPEG = b"\xff\xd8\xff\xe0jpeg-bytes"
MP4 = b"\x00\x00\x00\x18ftypmp42video-bytes"


class Publishing:
    """Instagram's container and publish endpoints, which the shared fake does not know."""

    def __init__(self, inner):
        self.inner, self.calls, self.fail, self.status = inner, [], None, ["IN_PROGRESS", "FINISHED"]
        self.n = 0

    def __call__(self, method, url, body, headers):
        path = url.split("/v", 1)[1].split("/", 1)[1].split("?")[0] if "/v" in url else url
        data = json.loads(body) if body else None
        if path.endswith("/media") and method == "POST" or path.endswith("/media_publish") or path.startswith("17900") or path.startswith("18000"):
            self.calls.append((method, path, data, url, headers.get("Authorization", "")))
            if self.fail and path.endswith(self.fail):
                return 400, json.dumps({"error": {"message": "(#10) Application does not have permission", "code": 10}}).encode()
            if path.endswith("/media") and method == "POST":
                self.n += 1
                return 200, json.dumps({"id": "17900000000000%d" % self.n}).encode()
            if path.endswith("/media_publish"):
                return 200, json.dumps({"id": "18000000000001"}).encode()
            if path.startswith("17900"):
                return 200, json.dumps({"status_code": self.status.pop(0) if len(self.status) > 1 else self.status[0]}).encode()
            if path.startswith("18000"):
                return 200, json.dumps({"permalink": "https://www.instagram.com/p/ABC123/"}).encode()
        return self.inner(method, url, body, headers)


@pytest.fixture
def w(world, tmp_path, monkeypatch):
    pub = Publishing(world.meta_)
    social.configure(graph=Graph(pub), vault=social.VAULT)
    media.configure(store=LocalStore(str(tmp_path / "media")))
    monkeypatch.setenv("PUBLIC_URL", "https://wa.example.in")
    world.pub = pub
    world.accounts = {a["kind"]: a for a in world.connect()}

    def asset(name, mime, data):
        return world.do(lambda cur, t: media.upload(cur, t, filename=name, mime=mime, data=data))["id"]
    world.asset = asset
    world.agent_row = world.agent()
    yield world
    media.configure(store=None)


def schedule(w, kind="image", mime="image/jpeg", data=JPEG, caption="Diwali gift boxes are here #diwali", at=None, account="instagram", now=T0):
    a = w.asset("p.jpg" if mime == "image/jpeg" else "r.mp4", mime, data)
    return w.do(lambda cur, t: sp.schedule(cur, t, w.agent_row, account_id=w.accounts[account]["id"], kind=kind, asset_id=a, caption=caption, at=at or T0 + timedelta(hours=1), now=now))


def sweep(w, now):
    return sp.run_due(w.conn, social.GRAPH, social.VAULT, now=now)


def test_a_post_is_checked_when_it_is_scheduled(w):
    with pytest.raises(sp.PostError, match="JPEG"):
        schedule(w, mime="image/png", data=b"\x89PNG")
    with pytest.raises(sp.PostError, match="MP4 or MOV"):
        schedule(w, kind="reel", mime="image/jpeg")
    with pytest.raises(sp.PostError, match="Instagram accounts"):
        schedule(w, account="messenger")
    for bad, reason in (({"caption": "x" * 2201}, "caption_too_long"), ({"caption": " ".join("#t%d" % i for i in range(31))}, "too_many_hashtags"),
                        ({"at": T0 + timedelta(days=80)}, "too_far"), ({"at": T0.replace(tzinfo=None)}, "bad_time"), ({"kind": "carousel"}, "bad_kind")):
        with pytest.raises(sp.PostError) as e:
            schedule(w, **bad)
        assert e.value.reason == reason
    post = schedule(w, caption="  Hello  ")
    assert post["state"] == "scheduled" and post["caption"] == "Hello" and post["username"] == "asha_sweets"
    assert schedule(w, kind="story", caption="ignored")["caption"] == ""                          # a story takes no caption
    assert schedule(w, at=T0 - timedelta(hours=3))["scheduled_at"] == T0                          # a time that has passed means now


def test_a_picture_is_published_when_its_time_comes_through_a_public_address(w):
    post = schedule(w, at=T0 + timedelta(hours=1))
    assert sweep(w, T0 + timedelta(minutes=30)) == 0 and w.pub.calls == []                          # not yet
    assert sweep(w, T0 + timedelta(hours=1, minutes=1)) == 1
    [create, publish, link] = [c for c in w.pub.calls if c[0] in ("POST", "GET")][:3]
    assert create[1] == IG + "/media" and create[4] == "Bearer " + w.meta_.page_token
    assert create[2]["caption"] == "Diwali gift boxes are here #diwali" and create[2]["image_url"].startswith("https://wa.example.in/m/") and create[2]["image_url"].endswith(".jpg")
    assert publish[1] == IG + "/media_publish" and publish[2] == {"creation_id": "179000000000001"}
    row = w.db.q("select state, media_id, permalink, error from social_posts")[0]
    assert row == {"state": "published", "media_id": "18000000000001", "permalink": "https://www.instagram.com/p/ABC123/", "error": None}
    assert sweep(w, T0 + timedelta(hours=3)) == 0                                                    # done: not published twice


def test_the_public_address_serves_the_file_once_and_expires(w):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    sp.mount(app, connect=w.conn)
    schedule(w)
    sweep(w, T0 + timedelta(hours=2))
    url = [c for c in w.pub.calls if c[2] and c[2].get("image_url")][0][2]["image_url"]
    path = url.replace("https://wa.example.in", "")
    client = TestClient(app)
    r = client.get(path)
    assert r.status_code == 200 and r.content == JPEG and r.headers["content-type"] == "image/jpeg" and r.headers["cache-control"] == "no-store"
    assert client.get("/m/not-a-token.jpg").status_code == 404
    w.db.q("update public_media_links set expires_at = now() - interval '1 minute'")
    assert client.get(path).status_code == 404


def test_a_reel_waits_while_instagram_prepares_it_then_publishes(w):
    schedule(w, kind="reel", mime="video/mp4", data=MP4, caption="Watch")
    assert sweep(w, T0 + timedelta(hours=1, minutes=1)) == 1
    create = [c for c in w.pub.calls if c[0] == "POST" and c[1].endswith("/media")][0]
    assert create[2]["media_type"] == "REELS" and create[2]["video_url"].endswith(".mp4") and "image_url" not in create[2]
    assert w.db.one("select state from social_posts") == "processing" and w.db.one("select checks from social_posts") == 1
    assert sweep(w, T0 + timedelta(hours=1, minutes=1, seconds=30)) == 0                           # asked a minute ago? not yet
    assert sweep(w, T0 + timedelta(hours=1, minutes=3)) == 1
    assert w.db.one("select state from social_posts") == "published"


def test_a_video_instagram_never_finishes_fails_after_eight_looks(w):
    w.pub.status = ["IN_PROGRESS"]
    schedule(w, kind="reel", mime="video/mp4", data=MP4)
    t = T0 + timedelta(hours=1, minutes=1)
    for i in range(10):
        sweep(w, t + timedelta(minutes=2 * i))
    row = w.db.q("select state, error from social_posts")[0]
    assert row["state"] == "failed" and "still preparing the video" in row["error"]


def test_a_refusal_fails_the_post_in_meta_words_and_a_late_one_is_not_published(w):
    w.pub.fail = "/media_publish"
    schedule(w)
    sweep(w, T0 + timedelta(hours=1, minutes=1))
    row = w.db.q("select state, error from social_posts")[0]
    assert row["state"] == "failed" and "does not have permission" in row["error"]
    w.db.q("delete from social_posts")
    w.pub.fail, w.pub.calls = None, []
    schedule(w)
    assert sweep(w, T0 + timedelta(hours=20)) == 1 and w.pub.calls == []
    assert "more than 12 hours ago" in w.db.one("select error from social_posts")


def test_a_scheduled_post_can_be_cancelled_but_not_one_that_has_started(w):
    first = schedule(w)
    assert w.do(sp.cancel, first["id"])["state"] == "cancelled"
    assert sweep(w, T0 + timedelta(hours=2)) == 0
    second = schedule(w, kind="reel", mime="video/mp4", data=MP4)
    sweep(w, T0 + timedelta(hours=1, minutes=1))
    with pytest.raises(sp.PostError, match="not started"):
        w.do(sp.cancel, second["id"])


def test_without_a_public_address_the_post_fails_in_words(w, monkeypatch):
    monkeypatch.delenv("PUBLIC_URL", raising=False)
    monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    schedule(w)
    sweep(w, T0 + timedelta(hours=2))
    assert "public https address" in w.db.one("select error from social_posts")


def test_the_routes_list_schedule_and_cancel(w):
    assert set(ops_posts.OPS) <= set(ops.CURSOR_OPS) and "instagram_content_publish" in social.SCOPES
    a = w.asset("p.jpg", "image/jpeg", JPEG)
    made = w.do(ops_posts.OPS["/internal/posts/schedule"], {"account_id": str(w.accounts["instagram"]["id"]), "kind": "image", "asset_id": str(a), "caption": "Hi",
                                                              "at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(), "by_agent_id": str(w.agent_row["id"])})
    assert made["post"]["state"] == "scheduled"
    assert [p["id"] for p in w.do(ops_posts.OPS["/internal/posts/list"], {})["posts"]] == [made["post"]["id"]]
    assert w.do(ops_posts.OPS["/internal/posts/cancel"], {"post_id": made["post"]["id"]})["post"]["state"] == "cancelled"
    with pytest.raises(sp.PostError, match="choose a date"):
        w.do(ops_posts.OPS["/internal/posts/schedule"], {"account_id": str(w.accounts["instagram"]["id"]), "kind": "image", "asset_id": str(a), "at": "tomorrow"})
    assert ops._answer_for(sp.PostError("unknown_account", "x"))[0] == 404 and ops._answer_for(sp.PostError("not_scheduled", "x"))[0] == 409
