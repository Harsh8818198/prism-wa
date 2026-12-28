"""Routes for the AI voice agent (voice_agent.py).

    calls/voice/get      the settings, this month's minutes, whether a voice worker is running, and the AI agents it could speak from
    calls/voice/save     change settings (owners and managers; the add-on must be bought)
    calls/voice/recent   the last AI-answered calls: who, how long, the summary and the transcript
    calls/voice/test     type what a caller might say, see what the agent would answer and whether it would hand over (no sound, no cost beyond one model call)
"""
from __future__ import annotations

from prism_wa import ai_agent, plans, voice_agent
from prism_wa.ops_common import jsonable, managers_only, need


def get(cur, t, d):
    managers_only(cur, t, d, "see the voice agent settings")
    settings = voice_agent.get(cur, t)
    return jsonable({"settings": settings, "usage": voice_agent.usage(cur, t, settings=settings), "worker": voice_agent.worker_status(cur), "bought": plans.allows(cur, t, voice_agent.FEATURE),
                     "agents": [{"id": a["id"], "name": a["name"], "status": a["status"], "is_default": a["is_default"]} for a in ai_agent.list_agents(cur, t)],
                     "ready": voice_agent.agent_for(cur, t, settings["agent_id"]) is not None})


def save(cur, t, d):
    managers_only(cur, t, d, "change the voice agent settings")
    return jsonable({"settings": voice_agent.save(cur, t, d.get("settings") or {})})


def recent(cur, t, d):
    return {"calls": jsonable(voice_agent.recent(cur, t, int(d.get("limit") or 20)))}


def test(cur, t, d):
    managers_only(cur, t, d, "try the voice agent")
    need(d, "text")
    plans.require(cur, t, voice_agent.FEATURE, "The AI voice agent")
    settings = voice_agent.get(cur, t)
    agent = voice_agent.agent_for(cur, t, settings["agent_id"])
    if agent is None:
        raise voice_agent.VoiceError("no_agent", "Publish an AI agent first: the voice agent speaks from its knowledge and rules.")
    agent = {**agent, "instructions": (agent.get("instructions") or "") + voice_agent.VOICE_RULES}
    history = [{"from": "bot" if h.get("from") == "bot" else "customer", "text": str(h.get("text") or "")[:500]} for h in (d.get("history") or [])][-10:]
    out = ai_agent.respond(cur, t, agent, str(d["text"])[:500], history, allow_changes=False)
    ai_agent.record_usage(cur, t, agent["id"], None, "test", out.get("tokens") or {})
    return {"reply": out["reply"], "handoff": bool(out["handoff"]), "reason": out.get("reason") or ""}


OPS = {"/internal/calls/voice/" + n: f for n, f in (("get", get), ("save", save), ("recent", recent), ("test", test))}
