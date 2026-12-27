"""The template pack (29-Nov-2026, the owner: "make a auto-submit thing"): when a customer connects a WhatsApp account,
Prism submits its whole ready-made library, plus Meta's pre-approved templates that need nothing filled in, to that
account by itself, so they are approved and ready without anyone clicking.

Meta approves templates per WhatsApp Business Account and allows 100 new ones an hour, so the pack goes out in batches:
one `template_pack` job submits up to BATCH, then queues the next round an hour later until nothing is left.

    start(cur, tenant_id, waba_row_id)   queue it (once per account unless `again`)
    handle_job(cur, tenant_id, payload)  one round (the worker runs it)
    status(cur, tenant_id)               what the Templates page shows: running / done, how many sent, failed, left

Rules held:
  - a name the account already has is never touched (the customer's own templates win);
  - the account is never filled past PACK_CAP templates (Meta's cap is 250 on an unverified business);
  - templates that need a sample file or an Android app are left out (they need the customer's own);
  - so are ours with a website or call button: the link and number in the library are placeholders;
  - one template failing does not stop the round; Meta saying "limit" ends the round and the next one tries again.
Progress lives in tenant_settings.settings.template_pack.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Optional

from psycopg2.extras import Json

from prism_wa import jobs, meta_library, template_library, templates
from prism_wa.graph import Graph, GraphError

log = logging.getLogger("prism_wa.template_pack")

KIND = "template_pack"
BATCH = 90                        # Meta: 100 new templates an hour per account; keep a margin for the customer's own
PACK_CAP = 240                    # Meta: 250 templates on an unverified business; leave room for the customer's own
ROUND_GAP = timedelta(minutes=61)
_CFG: dict = {"graph": None, "vault": None}


def configure(*, graph: Optional[Graph] = None, vault=None) -> None:
    """Called once by the worker / app on start."""
    _CFG.update(graph=graph, vault=vault)


# ── what is in the pack ──────────────────────────────────────────────────
def _has_placeholder_button(components: list) -> bool:
    """A website or call button: only the customer knows the real address or number."""
    return any(b.get("type") in ("URL", "PHONE_NUMBER") for c in components if c.get("type") == "BUTTONS" for b in c.get("buttons") or [])


def prism_items() -> list:
    """Prism's library as {name, language, category, components}: the ones that need nothing from the customer."""
    out = []
    for t in template_library.LIBRARY:
        if t.get("needs_media") or t.get("needs_app") or _has_placeholder_button(t["components"]):
            continue
        if templates.errors(templates.lint(name=t["key"], language=t["language"], category=t["category"], components=t["components"])):
            continue
        out.append({"name": t["key"], "language": t["language"], "category": t["category"], "components": t["components"], "source": "prism"})
    return out


def meta_items(graph: Graph, token: str) -> list:
    """Meta's pre-approved templates that need no website or phone number filled in."""
    try:
        page = meta_library.browse(graph, token, language="en_US")
    except GraphError as exc:
        log.warning("template pack: Meta's library could not be read: %s", exc)
        return []
    out = []
    for item in page["library"]:
        if item["button_inputs"]:
            continue
        name = "meta_" + item["name"]
        out.append({"name": name, "language": item["language"], "category": "UTILITY", "components": item["components"],
                    "library_template_name": item["name"], "source": "meta"})
    return out


# ── progress ─────────────────────────────────────────────────────────────
def _get(cur, tenant_id) -> dict:
    cur.execute("select settings->'template_pack' from tenant_settings where tenant_id = %s", (tenant_id,))
    row = cur.fetchone()
    return dict(row[0]) if row and row[0] else {}


def _put(cur, tenant_id, pack: dict) -> None:
    cur.execute("insert into tenant_settings (tenant_id, settings) values (%s, jsonb_build_object('template_pack', %s::jsonb))"
                " on conflict (tenant_id) do update set settings = tenant_settings.settings || jsonb_build_object('template_pack', %s::jsonb)",
                (tenant_id, Json(pack), Json(pack)))


def status(cur, tenant_id) -> dict:
    pack = _get(cur, tenant_id)
    return {"pack": pack or None}


def start(cur, tenant_id, waba_row_id, *, again: bool = False) -> bool:
    """Queue the pack for this account. False when it already ran or is running (unless `again`)."""
    pack = _get(cur, tenant_id)
    if pack and not again and str(pack.get("waba")) == str(waba_row_id):
        return False
    now = jobs.utcnow()
    _put(cur, tenant_id, {"state": "running", "waba": str(waba_row_id), "started_at": now.isoformat(), "round": 0,
                          "submitted": 0, "failed": 0, "already_there": 0, "left": None, "errors": []})
    jobs.enqueue(cur, tenant_id, KIND, {"waba_row_id": str(waba_row_id), "round": 0}, "%s:%s:%s" % (KIND, waba_row_id, now.timestamp()))
    return True


# ── one round ────────────────────────────────────────────────────────────
def _submit(cur, graph: Graph, token: str, meta_waba: str, tenant_id, waba_row_id, item: dict) -> str:
    """Record the template and send it to Meta; returns Meta's status. Raises GraphError (the row stays a DRAFT)."""
    cur.execute("insert into templates (tenant_id, waba_id, name, language, category, components) values (%s, %s, %s, %s, %s, %s)"
                " returning id", (tenant_id, waba_row_id, item["name"], item["language"], item["category"], Json(item["components"])))
    template_id = cur.fetchone()[0]
    payload = {"name": item["name"], "language": item["language"], "category": item["category"]}
    if item.get("library_template_name"):
        payload["library_template_name"] = item["library_template_name"]
    else:
        payload["components"] = item["components"]
    try:
        reply = graph.create_template(token, meta_waba, payload)
    except GraphError as exc:
        cur.execute("update templates set last_error = %s where id = %s", (Json(exc.as_dict()), template_id))
        raise
    state = str(reply.get("status") or "PENDING").upper()
    cur.execute("update templates set meta_id = %s, status = %s, category = coalesce(%s, category), last_error = null where id = %s",
                (str(reply.get("id") or "") or None, state, reply.get("category"), template_id))
    return state


def handle_job(cur, tenant_id, payload: dict) -> None:
    graph, vault = _CFG["graph"], _CFG["vault"]
    if graph is None or vault is None:
        raise RuntimeError("template pack is not configured on this worker")
    waba_row_id, rnd = payload["waba_row_id"], int(payload.get("round") or 0)
    pack = _get(cur, tenant_id)
    if pack.get("state") == "stopped":
        return
    meta_waba, token = templates._waba_token(cur, vault, tenant_id, waba_row_id)
    cur.execute("select name, language from templates where waba_id = %s", (waba_row_id,))
    have = {(n, l) for n, l in cur.fetchall()}
    cur.execute("select count(*) from templates where waba_id = %s and created_at > %s", (waba_row_id, jobs.utcnow() - timedelta(hours=1)))
    room_this_hour = max(0, BATCH - cur.fetchone()[0])
    room_total = max(0, PACK_CAP - len(have))
    wanted = prism_items() + meta_items(graph, token)
    todo = [i for i in wanted if (i["name"], i["language"]) not in have]
    pack["already_there"] = len(wanted) - len(todo)
    sent = 0
    for item in todo[:min(room_this_hour, room_total)]:
        cur.execute("savepoint one")
        try:
            _submit(cur, graph, token, meta_waba, tenant_id, waba_row_id, item)
            cur.execute("release savepoint one")
            pack["submitted"] = int(pack.get("submitted") or 0) + 1
            sent += 1
        except GraphError as exc:
            cur.execute("release savepoint one")              # keep the DRAFT row with Meta's reason
            pack["failed"] = int(pack.get("failed") or 0) + 1
            pack["errors"] = (list(pack.get("errors") or []) + [{"name": item["name"], "error": str(exc)[:200]}])[-20:]
            sent += 1
            if "limit" in str(exc).lower():
                break
    left = len(todo) - sent
    capped = len(have) + sent >= PACK_CAP
    pack.update(round=rnd, left=0 if capped else left, last_round_at=jobs.utcnow().isoformat())
    if left > 0 and not capped:
        pack["state"] = "running"
        jobs.enqueue(cur, tenant_id, KIND, {"waba_row_id": str(waba_row_id), "round": rnd + 1},
                     "%s:%s:%s:r%d" % (KIND, waba_row_id, pack.get("started_at"), rnd + 1), run_at=jobs.utcnow() + ROUND_GAP)
    else:
        pack["state"] = "full" if capped and left > 0 else "done"
    _put(cur, tenant_id, pack)
