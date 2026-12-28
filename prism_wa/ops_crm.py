"""Routes for the CRM connection (crm.py):  crm/get  crm/connect  crm/set_enabled  crm/disconnect"""
from __future__ import annotations

from prism_wa import crm
from prism_wa.ops_common import jsonable, managers_only, need

VAULT = None


def configure(vault) -> None:
    global VAULT
    VAULT = vault


def get(cur, t, d):
    managers_only(cur, t, d, "see the CRM connection")
    return jsonable(crm.get(cur, t))


def connect(cur, t, d):
    need(d, "provider", "token")
    managers_only(cur, t, d, "connect a CRM")
    if VAULT is None:
        raise crm.CrmError("not_set_up", "Connecting a CRM is not switched on for this server yet.")
    return jsonable(crm.connect(cur, t, VAULT, d["provider"], d["token"]))


def set_enabled(cur, t, d):
    need(d, "provider")
    managers_only(cur, t, d, "change the CRM connection")
    return jsonable(crm.set_enabled(cur, t, d["provider"], bool(d.get("enabled"))))


def disconnect(cur, t, d):
    need(d, "provider")
    managers_only(cur, t, d, "disconnect a CRM")
    return jsonable(crm.disconnect(cur, t, d["provider"]))


OPS = {"/internal/crm/get": get, "/internal/crm/connect": connect, "/internal/crm/set_enabled": set_enabled, "/internal/crm/disconnect": disconnect}
