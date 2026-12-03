"""Routes for Email Outreach's "Send from the server" (email_out.py, email_in.py). The licence server reaches them through
/v1/outreach/<area>/<action> for a licence with Email Outreach (prism-license-server app/routes/outreach.py).

    email/presets                         the usual SMTP / IMAP settings for an address
    email/mailboxes   list  connect  update  delete
    email/blasts      create  list  get  people  pause  resume  stop  test
    email/payments    sync  list      (Email inquiry automation's payment reminders, email_pay.py)
    email/payments    whatsapp  whatsapp_setup   (can they go on WhatsApp; submit the reminder template to Meta: ladder_wa.py)
    email/reminders   sync  list      (Email Outreach's deadline reminders, the same engine)
"""
from __future__ import annotations

from prism_wa import email_out as EO
from prism_wa import ladder_wa as LW
from prism_wa import email_pay as EP
from prism_wa.ops_common import jsonable, need


def presets(cur, t, d):
    return {"preset": EO.preset_for(str(d.get("address") or ""), str(d.get("provider") or ""))}


def mailboxes_list(cur, t, d):
    return {"mailboxes": jsonable(EO.list_mailboxes(cur, t))}


def mailboxes_update(cur, t, d):
    need(d, "mailbox_id")
    return {"mailbox": jsonable(EO.update_mailbox(cur, t, d))}


def mailboxes_delete(cur, t, d):
    need(d, "mailbox_id")
    return {"waiting": EO.delete_mailbox(cur, t, d["mailbox_id"])}


def blasts_create(cur, t, d):
    need(d, "mailbox_id", "subject", "body")
    return jsonable(EO.create_blast(cur, t, d))


def blasts_list(cur, t, d):
    return {"blasts": jsonable(EO.list_blasts(cur, t, d))}


def blasts_get(cur, t, d):
    need(d, "blast_id")
    return {"blast": jsonable(EO.get_blast(cur, t, d["blast_id"]))}


def blasts_people(cur, t, d):
    need(d, "blast_id")
    return {"people": jsonable(EO.blast_people(cur, t, d))}


def payments_sync(cur, t, d):
    need(d, "invoices")
    return jsonable(EP.sync(cur, t, d))


def payments_list(cur, t, d):
    return {"ladders": jsonable(EP.list_ladders(cur, t, d))}


def payments_whatsapp(cur, t, d):
    return {"whatsapp": LW.status(cur, t)}


def reminders_sync(cur, t, d):
    need(d, "invoices")
    return jsonable(EP.sync(cur, t, d, kind="reminder"))


def reminders_list(cur, t, d):
    return {"ladders": jsonable(EP.list_ladders(cur, t, d, kind="reminder"))}


def _state(state):
    def change(cur, t, d):
        need(d, "blast_id")
        return {"blast": jsonable(EO.set_blast_state(cur, t, d, state))}
    return change


OPS = {
    "/internal/email/presets": presets,
    "/internal/email/mailboxes/list": mailboxes_list,
    "/internal/email/mailboxes/update": mailboxes_update,
    "/internal/email/mailboxes/delete": mailboxes_delete,
    "/internal/email/blasts/create": blasts_create,
    "/internal/email/blasts/list": blasts_list,
    "/internal/email/blasts/get": blasts_get,
    "/internal/email/blasts/people": blasts_people,
    "/internal/email/blasts/pause": _state("paused"),
    "/internal/email/blasts/resume": _state("sending"),
    "/internal/email/blasts/stop": _state("stopped"),
    "/internal/email/payments/sync": payments_sync,
    "/internal/email/payments/list": payments_list,
    "/internal/email/payments/whatsapp": payments_whatsapp,
    "/internal/email/reminders/sync": reminders_sync,
    "/internal/email/reminders/list": reminders_list,
}


def make_conn_ops(vault, *, test=None, smtp_factory=None) -> dict:
    """The routes that need the vault: connecting a mailbox encrypts its password; a test mail decrypts it."""

    def connect(conn, t, d):
        need(d, "address", "password")
        with conn.cursor() as cur:
            kwargs = {"test": test} if test else {}
            return {"mailbox": jsonable(EO.connect_mailbox(cur, t, vault, d, **kwargs))}

    def send_test(conn, t, d):
        need(d, "mailbox_id", "to")
        if vault is None:
            raise LookupError("sending e-mail is not set up on this server (no token key)")
        with conn.cursor() as cur:
            return EO.send_test(cur, t, vault, d, **({"smtp_factory": smtp_factory} if smtp_factory else {}))
    return {"/internal/email/mailboxes/connect": connect, "/internal/email/blasts/test": send_test}


def make_wa_ops(graph, vault, app_id: str = "") -> dict:
    """Submitting the payment reminder template needs Meta: the graph client, the token key and the app."""
    def whatsapp_setup(conn, t, d):
        return {"whatsapp": LW.setup(conn, graph=graph, vault=vault, app_id=app_id, tenant_id=t)}
    return {"/internal/email/payments/whatsapp_setup": whatsapp_setup}
