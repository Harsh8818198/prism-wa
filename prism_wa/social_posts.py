"""Schedule an Instagram post, reel or story (Meta "Content Publishing", read 28-Dec-2026).

The owner picks a picture or video from the Media Library, writes the caption and chooses a time. When the time comes the worker (worker.cycle -> run_due) does what Meta documents:

    1. POST /<IG_ID>/media           make a container: `image_url` (JPEG only) or `video_url` with `media_type` REELS / STORIES, and the caption
    2. GET  /<container>?fields=status_code   a video is polled about once a minute, for up to 8 checks, until FINISHED
    3. POST /<IG_ID>/media_publish   `creation_id` = the container: the post goes live
    4. GET  /<media>?fields=permalink          kept, so the app can link to it

Instagram fetches the file itself, so it needs a PUBLIC address: a short-lived one (`public_media_links`, served at /m/<token> by `mount`) is made for the file when its turn comes and expires in two hours.
Rules kept here: a picture must be a JPEG, a video an MP4 or MOV; a caption is at most 2,200 characters and 30 hashtags; at most 100 posts a day per account (Meta's cap; Meta enforces its own too).
A post whose time passed more than 12 hours ago because the worker was down is failed, not published at a surprising moment. NOT RUN AGAINST META LIVE: tested against a fake Graph server. The account must be
signed in with `instagram_content_publish` (older connections sign in again), and its Page must not still need Page Publishing Authorization.
"""
from __future__ import annotations

import logging
import re
import secrets
from datetime import datetime, timedelta
from typing import Callable, Optional

from prism_wa import email_out, media, social
from prism_wa.graph import Graph, GraphError
from prism_wa.jobs import utcnow
from prism_wa.vault import Vault

log = logging.getLogger("prism_wa.social_posts")

KINDS = ("image", "reel", "story")
MAX_CAPTION = 2200
MAX_HASHTAGS = 30
MAX_DAILY = 100
LATE = timedelta(hours=12)
LINK_LIFE = timedelta(hours=2)
CHECK_EVERY = timedelta(seconds=60)
MAX_CHECKS = 8
HORIZON = timedelta(days=75)
IMAGE_MIMES = ("image/jpeg",)
VIDEO_MIMES = ("video/mp4", "video/quicktime")


class PostError(Exception):
    def __init__(self, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.reason = reason


def _view(r) -> dict:
    cols = ("id", "account_id", "kind", "asset_id", "caption", "scheduled_at", "state", "permalink", "error", "published_at", "created_at", "username", "name")
    return dict(zip(cols, r))


_SELECT = ("select p.id, p.account_id, p.kind, p.asset_id, p.caption, p.scheduled_at, p.state, p.permalink, p.error, p.published_at, p.created_at, a.username, a.name"
           " from social_posts p join social_accounts a on a.id = p.account_id")


def list_posts(cur, tenant_id, state: str = "", limit: int = 100) -> list:
    cur.execute(_SELECT + " where p.tenant_id = %s" + (" and p.state = %s" if state else "") + " order by p.scheduled_at desc limit %s",
                (tenant_id, state, limit) if state else (tenant_id, limit))
    return [_view(r) for r in cur.fetchall()]


def schedule(cur, tenant_id, agent: dict, *, account_id, kind: str, asset_id, caption: str, at: datetime, now: Optional[datetime] = None) -> dict:
    now = now or utcnow()
    if kind not in KINDS:
        raise PostError("bad_kind", "a post is a picture, a reel or a story")
    cur.execute("select kind, status from social_accounts where id = %s and tenant_id = %s", (account_id, tenant_id))
    acct = cur.fetchone()
    if acct is None or acct[0] != "instagram":
        raise PostError("unknown_account", "choose one of your connected Instagram accounts")
    if acct[1] != "active":
        raise PostError("needs_sign_in", "this Instagram account needs signing in again (Settings, Instagram and Messenger)")
    try:
        asset = media.get(cur, tenant_id, asset_id)
    except media.MediaError as exc:
        raise PostError("unknown_asset", "that file is not in your Media Library") from exc
    mime = (asset.get("mime") or "").lower()
    if kind == "image" and mime not in IMAGE_MIMES:
        raise PostError("bad_media", "Instagram takes only JPEG pictures. Save the picture as .jpg and add it to the Media Library again.")
    if kind == "story" and mime not in IMAGE_MIMES + VIDEO_MIMES:
        raise PostError("bad_media", "a story is a JPEG picture or an MP4 or MOV video")
    if kind == "reel" and mime not in VIDEO_MIMES:
        raise PostError("bad_media", "a reel is an MP4 or MOV video")
    caption = (caption or "").strip()
    if len(caption) > MAX_CAPTION:
        raise PostError("caption_too_long", "a caption is at most %d characters" % MAX_CAPTION)
    if len(re.findall(r"#\w+", caption)) > MAX_HASHTAGS:
        raise PostError("too_many_hashtags", "Instagram allows at most %d hashtags in a caption" % MAX_HASHTAGS)
    if kind == "story":
        caption = ""                                                                  # stories take no caption
    if not isinstance(at, datetime) or at.tzinfo is None:
        raise PostError("bad_time", "choose a date and time")
    if at > now + HORIZON:
        raise PostError("too_far", "choose a time within the next 75 days")
    at = max(at, now)                                                                 # a time that has just passed means now
    cur.execute("select count(*) from social_posts where tenant_id = %s and account_id = %s and state in ('scheduled', 'processing')"
                " and scheduled_at >= %s::timestamptz - interval '24 hours' and scheduled_at < %s::timestamptz + interval '24 hours'", (tenant_id, account_id, at, at))
    if cur.fetchone()[0] >= MAX_DAILY:
        raise PostError("daily_cap", "Instagram lets an account publish %d posts a day: choose another day" % MAX_DAILY)
    cur.execute("insert into social_posts (tenant_id, account_id, kind, asset_id, caption, scheduled_at, created_by) values (%s, %s, %s, %s, %s, %s, %s) returning id",
                (tenant_id, account_id, kind, asset_id, caption, at, (agent or {}).get("id")))
    pid = cur.fetchone()[0]
    cur.execute(_SELECT + " where p.id = %s", (pid,))
    return _view(cur.fetchone())


def cancel(cur, tenant_id, post_id) -> dict:
    cur.execute("update social_posts set state = 'cancelled' where id = %s and tenant_id = %s and state = 'scheduled' returning id", (post_id, tenant_id))
    if cur.fetchone() is None:
        raise PostError("not_scheduled", "only a post that has not started publishing can be cancelled")
    cur.execute(_SELECT + " where p.id = %s", (post_id,))
    return _view(cur.fetchone())


# ── the public address Instagram fetches the file from ───────────────────────

def public_link(cur, tenant_id, asset_id, now: Optional[datetime] = None) -> str:
    base = email_out.public_url()
    if not base:
        raise PostError("no_public_url", "this server has no public https address to give Instagram (set PUBLIC_URL)")
    token = secrets.token_urlsafe(24)
    now = now or utcnow()
    cur.execute("insert into public_media_links (token, tenant_id, asset_id, expires_at) values (%s, %s, %s, %s)", (token, tenant_id, asset_id, now + LINK_LIFE))
    cur.execute("delete from public_media_links where expires_at < %s", (now - timedelta(days=1),))
    cur.execute("select mime from media_assets where id = %s", (asset_id,))
    mime = (cur.fetchone() or [""])[0]
    ext = {"image/jpeg": ".jpg", "video/mp4": ".mp4", "video/quicktime": ".mov"}.get(mime, "")
    return "%s/m/%s%s" % (base, token, ext)


def mount(app, *, connect: Callable) -> None:
    from fastapi import Response
    from fastapi.concurrency import run_in_threadpool

    def _read(token: str):
        conn = connect()
        try:
            with conn.cursor() as cur:
                cur.execute("select tenant_id, asset_id from public_media_links where token = %s and expires_at > now()", (token[:80],))
                row = cur.fetchone()
                if row is None:
                    return None
                asset, data = media.read(cur, row[0], row[1])
                return asset["mime"], data
        except media.MediaError:
            return None
        finally:
            conn.close()

    @app.get("/m/{token}")
    async def public_file(token: str):
        token = token.rsplit(".", 1)[0] if "." in token else token
        got = await run_in_threadpool(_read, token)
        if got is None:
            return Response(status_code=404)
        return Response(content=got[1], media_type=got[0], headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})


# ── the worker's sweep ───────────────────────────────────────────────────────

def _fail(cur, post_id, message: str) -> None:
    cur.execute("update social_posts set state = 'failed', error = %s where id = %s", (message[:500], post_id))


def _step(cur, graph: Graph, vault: Vault, row: dict, now) -> str:
    """Move one post forward. -> a word for the log. Never raises Graph errors: they fail the post with Meta's words."""
    cur.execute("select kind, external_id, token_enc from social_accounts where id = %s", (row["account_id"],))
    acct = cur.fetchone()
    if acct is None:
        _fail(cur, row["id"], "the Instagram account was disconnected")
        return "no account"
    token = vault.decrypt(bytes(acct[2]), context="social:%s:%s" % (acct[0], acct[1]))
    ig = acct[1]
    try:
        if row["container_id"] is None:
            if now - row["scheduled_at"] > LATE:
                _fail(cur, row["id"], "it was due more than 12 hours ago and could not be published then")
                return "late"
            url = public_link(cur, row["tenant_id"], row["asset_id"], now)
            body = {"caption": row["caption"]} if row["caption"] else {}
            if row["kind"] == "image":
                body["image_url"] = url
            elif row["mime"] in VIDEO_MIMES:
                body.update(media_type="REELS" if row["kind"] == "reel" else "STORIES", video_url=url)
            else:
                body.update(media_type="STORIES", image_url=url)
            made = graph._call("POST", "%s/media" % ig, token=token, body=body)
            cur.execute("update social_posts set container_id = %s, state = 'processing', next_check_at = %s where id = %s", (made["id"], now, row["id"]))
            row["container_id"] = made["id"]
        video = row["mime"] in VIDEO_MIMES
        if video:
            got = graph._call("GET", row["container_id"], token=token, query={"fields": "status_code"})
            status = got.get("status_code")
            if status == "IN_PROGRESS":
                if row["checks"] + 1 >= MAX_CHECKS:
                    _fail(cur, row["id"], "Instagram is still preparing the video: schedule it again later")
                    return "slow"
                cur.execute("update social_posts set checks = checks + 1, next_check_at = %s where id = %s", (now + CHECK_EVERY, row["id"]))
                return "waiting"
            if status != "FINISHED":
                _fail(cur, row["id"], "Instagram could not prepare the video (%s)" % (status or "no answer"))
                return "refused"
        done = graph._call("POST", "%s/media_publish" % ig, token=token, body={"creation_id": row["container_id"]})
        link = ""
        try:
            link = graph._call("GET", done["id"], token=token, query={"fields": "permalink"}).get("permalink") or ""
        except GraphError:
            pass
        cur.execute("update social_posts set state = 'published', media_id = %s, permalink = %s, published_at = %s, error = null where id = %s", (done["id"], link, now, row["id"]))
        return "published"
    except GraphError as exc:
        _fail(cur, row["id"], "Instagram said: %s" % (exc.details or exc.message))
        return "refused"
    except PostError as exc:
        _fail(cur, row["id"], str(exc))
        return "failed"


def run_due(connect: Callable, graph: Graph, vault: Vault, *, now: Optional[datetime] = None, limit: int = 10) -> int:
    """Publish every post whose time has come, and look again at videos Instagram is still preparing. -> how many moved."""
    now = now or utcnow()
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("select p.id, p.tenant_id, p.account_id, p.kind, p.asset_id, p.caption, p.scheduled_at, p.container_id, p.checks, coalesce(m.mime, '') from social_posts p left join media_assets m on m.id = p.asset_id"
                        " where (p.state = 'scheduled' and p.scheduled_at <= %s) or (p.state = 'processing' and coalesce(p.next_check_at, %s) <= %s)"
                        " order by p.scheduled_at limit %s for update of p skip locked", (now, now, now, limit))
            rows = [dict(zip(("id", "tenant_id", "account_id", "kind", "asset_id", "caption", "scheduled_at", "container_id", "checks", "mime"), r)) for r in cur.fetchall()]
            for row in rows:
                cur.execute("savepoint post_step")
                try:
                    _step(cur, graph, vault, row, now)
                    cur.execute("release savepoint post_step")
                except Exception:                                                     # noqa: BLE001
                    cur.execute("rollback to savepoint post_step")
                    log.exception("could not publish a post")
                    _fail(cur, row["id"], "something went wrong on our side")
        conn.commit()
        return len(rows)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
