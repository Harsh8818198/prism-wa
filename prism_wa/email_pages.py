"""The one public page e-mail from the server needs: the unsubscribe link (29-Nov-2026).

    GET  /u/{token}   "Unsubscribe <address> from <sender>'s e-mails?" with one button (a mail scanner that follows links must not
                      unsubscribe anybody, so a GET never changes anything)
    POST /u/{token}   unsubscribes: that person is never mailed again by that workspace and gets no more follow-ups. This is also the
                      RFC 8058 one-click request Gmail and Outlook send from their own Unsubscribe button ("List-Unsubscribe=One-Click").

The token is the person's own random one (email_enrolments.unsub_token); it names nobody else. An unknown token gets the same calm page,
so the link cannot be used to find out who is on a list.
"""
from __future__ import annotations

import html
from typing import Callable

from fastapi import FastAPI
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse

from prism_wa import email_out as EO

_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Unsubscribe</title><style>body{{font-family:system-ui,sans-serif;max-width:34rem;margin:4rem auto;padding:0 1rem;color:#222}}
button{{font:inherit;padding:.6rem 1.2rem;border-radius:.5rem;border:1px solid #222;background:#222;color:#fff;cursor:pointer}}</style>
</head><body>{body}</body></html>"""


def _page(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(_PAGE.format(body=body), status_code=status, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})


def _who(connect: Callable, token: str):
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("select e.to_email, m.address, e.stop_reason from email_enrolments e join email_mailboxes m on m.id = e.mailbox_id"
                        " where e.unsub_token = %s", (token,))
            return cur.fetchone()
    finally:
        conn.close()


def _unsubscribe(connect: Callable, token: str):
    conn = connect()
    try:
        with conn.cursor() as cur:
            out = EO.unsubscribe(cur, token)
        conn.commit()
        return out
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def mount(app: FastAPI, *, connect: Callable) -> None:
    @app.get("/u/{token}")
    async def ask(token: str):
        row = await run_in_threadpool(_who, connect, token[:64])
        if not row:
            return _page("<p>This link is not valid any more. You will not get further e-mails from it.</p>")
        email, sender, reason = (html.escape(str(x or "")) for x in row)
        if reason == "said_stop":
            return _page("<p>%s is unsubscribed from %s's e-mails.</p>" % (email, sender))
        return _page('<p>Stop e-mails from <b>%s</b> to <b>%s</b>?</p><form method="post"><button type="submit">Unsubscribe</button></form>'
                     % (sender, email))

    @app.post("/u/{token}")
    async def confirm(token: str):
        out = await run_in_threadpool(_unsubscribe, connect, token[:64])
        if not out:
            return _page("<p>This link is not valid any more. You will not get further e-mails from it.</p>")
        return _page("<p>Done. %s will not get further e-mails from %s.</p>"
                     % (html.escape(out["email"]), html.escape(out["sender"])))
