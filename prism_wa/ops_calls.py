"""Routes for WhatsApp calling (calls.py).

    calls   incoming  accept  reject  hangup  get  history  permission  ask_permission  start  settings_get  settings_save
"""
from __future__ import annotations

from prism_wa import calls, inbox
from prism_wa.ops_common import jsonable, managers_only, need


def _caller(cur, t, d) -> dict:
    who = d.get("by_agent_id") or d.get("agent_id")
    if not who:
        raise ValueError("missing: agent_id")
    return inbox._agent(cur, t, who)


def incoming(cur, t, d):
    return {"calls": jsonable(calls.incoming(cur, t))}


def accept(cur, t, d):
    need(d, "call_id", "sdp")
    return calls.accept(cur, t, _caller(cur, t, d), d["call_id"], str(d["sdp"]))


def reject(cur, t, d):
    need(d, "call_id")
    return calls.reject(cur, t, _caller(cur, t, d), d["call_id"])


def hangup(cur, t, d):
    need(d, "call_id")
    return calls.hangup(cur, t, _caller(cur, t, d), d["call_id"])


def get(cur, t, d):
    need(d, "call_id")
    return {"call": jsonable(calls.get(cur, t, d["call_id"]))}


def history(cur, t, d):
    return {"calls": jsonable(calls.history(cur, t, d.get("conversation_id") or None, int(d.get("limit") or 50)))}


def permission(cur, t, d):
    need(d, "conversation_id")
    return jsonable(calls.permission(cur, t, d["conversation_id"]))


def ask_permission(cur, t, d):
    need(d, "conversation_id")
    return calls.ask_permission(cur, t, _caller(cur, t, d), d["conversation_id"], str(d.get("text") or ""))


def start(cur, t, d):
    need(d, "conversation_id", "sdp")
    return jsonable(calls.start(cur, t, _caller(cur, t, d), d["conversation_id"], str(d["sdp"])))


def settings_get(cur, t, d):
    managers_only(cur, t, d, "see the calling settings")
    return jsonable(calls.settings_get(cur, t))


def settings_save(cur, t, d):
    managers_only(cur, t, d, "change the calling settings")
    return jsonable(calls.settings_save(cur, t, d.get("settings") or {}))


OPS = {"/internal/calls/" + n: f for n, f in (("incoming", incoming), ("accept", accept), ("reject", reject), ("hangup", hangup), ("get", get), ("history", history),
                                                ("permission", permission), ("ask_permission", ask_permission), ("start", start), ("settings_get", settings_get),
                                                ("settings_save", settings_save))}
