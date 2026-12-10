"""Copy a business's approved templates from another of its WhatsApp accounts into the one connected here.

For a business that moves to Prism from another provider: its templates stay in the Messaging account it used there, and the
one connected here starts empty. Meta recreates them (`migrate_message_templates`) when BOTH accounts belong to the same Meta
business and the token reaches both. Only APPROVED templates whose quality is not low are eligible, and Meta checks each copy
again, so some can be refused.

The token may be one the person types (from a system user of their business that has both accounts). It is used for this call
and nowhere else: never stored, never logged, never returned.
"""
from __future__ import annotations

import re

from prism_wa import templates
from prism_wa.graph import Graph, GraphError

PAGE = 200                                  # Meta allows 500, and says to ask for fewer if a request passes 30 seconds
MAX_PAGES = 30
_ID = re.compile(r"\d{5,32}")


def _destination(cur, tenant_id, waba_row_id):
    cur.execute("select id from wabas where tenant_id = %s order by created_at limit 2", (tenant_id,))
    rows = cur.fetchall()
    if not rows:
        raise LookupError("Connect your number first, then copy templates into it.")
    if waba_row_id:
        return waba_row_id
    if len(rows) != 1:
        raise ValueError("say which WhatsApp Business Account to copy into")
    return rows[0][0]


def _source_templates(graph: Graph, token: str, source: str) -> dict:
    """{template id: (name, status)} of the old account. Reading it first turns "this token cannot open that account" into a
    sentence a person can act on, and lets a refusal be reported by the template's name."""
    found, after = {}, ""
    for _ in range(20):
        page = graph.list_templates(token, source, after=after)
        for item in page.get("data") or []:
            if isinstance(item, dict) and item.get("id"):
                found[str(item["id"])] = (str(item.get("name") or item["id"]), str(item.get("status") or "").upper())
        paging = page.get("paging") or {}
        after = ((paging.get("cursors") or {}).get("after")) if paging.get("next") else ""
        if not after:
            break
    return found


def copy_templates(conn, *, graph: Graph, vault, tenant_id, source_waba_id, access_token: str = "", waba_row_id=None,
                   page: int = 0) -> dict:
    """One page of the copy. -> {copied, not_copied: [{name, reason}], approved, more, page}"""
    source = "".join(str(source_waba_id or "").split())
    if not _ID.fullmatch(source):                   # it goes into a URL: digits only, nothing else
        raise ValueError("That is not an account ID. It is the long number Meta shows for the old account.")
    page = int(page or 0)
    if not 0 <= page < MAX_PAGES:
        raise ValueError("there are no more templates to copy")
    with conn.cursor() as cur:
        row = _destination(cur, tenant_id, waba_row_id)
        destination, stored = templates._waba_token(cur, vault, tenant_id, row)
        if source == destination:
            raise ValueError("That is the account connected here. Enter the ID of the old one.")
        cur.execute("select 1 from wabas where waba_id = %s and tenant_id <> %s", (source, tenant_id))
        if cur.fetchone() is not None:
            raise ValueError("That account belongs to another workspace.")
    token = "".join(str(access_token or "").split()) or stored

    try:
        old = _source_templates(graph, token, source)
    except GraphError as exc:
        raise ValueError("Meta would not open the old account: %s. Use a token that has both the old account and the one "
                         "connected here." % (exc.details or exc.message).rstrip(".")) from exc
    approved = sum(1 for _name, status in old.values() if status == "APPROVED")
    if not approved:
        return {"copied": 0, "not_copied": [], "approved": 0, "more": False, "page": page}
    try:
        reply = graph.migrate_templates(token, destination, source, page=page, count=PAGE)
    except GraphError as exc:
        raise ValueError("Meta did not copy them: %s. Both accounts must belong to the same business, and the token must "
                         "have both." % (exc.details or exc.message).rstrip(".")) from exc

    migrated = list(reply.get("migrated_templates") or [])
    failed = dict(reply.get("failed_templates") or {})
    if migrated:
        try:
            templates.sync_templates(conn, graph=graph, vault=vault, tenant_id=tenant_id, waba_row_id=row)
        except GraphError:                          # they are copied; "Update from Meta" will list them
            pass
    return {"copied": len(migrated),
            "not_copied": [{"name": old.get(str(key), (str(key), ""))[0], "reason": str(why)[:200]} for key, why in failed.items()],
            "approved": approved, "more": len(migrated) + len(failed) >= PAGE, "page": page}
