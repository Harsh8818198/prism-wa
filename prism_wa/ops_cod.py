"""Routes for cash-on-delivery auto-cancel (cod.py):  cod/settings_get  cod/settings_save  cod/recent"""
from __future__ import annotations

from prism_wa import cod
from prism_wa.ops_common import jsonable, managers_only


def settings_get(cur, t, d):
    managers_only(cur, t, d, "see the COD settings")
    return {"settings": cod.get(cur, t), "recent": jsonable(cod.recent(cur, t, 20))}


def settings_save(cur, t, d):
    managers_only(cur, t, d, "change the COD settings")
    return {"settings": cod.save(cur, t, d.get("settings") or {})}


OPS = {"/internal/cod/settings_get": settings_get, "/internal/cod/settings_save": settings_save}
