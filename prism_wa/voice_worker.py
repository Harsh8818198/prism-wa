"""The process that answers WhatsApp calls with the AI voice agent (voice_agent.py): `python -m prism_wa.voice_worker`.

It is a SEPARATE process from the gateway and the ordinary worker because carrying a phone call needs what a web host usually cannot give: open UDP ports, a steady CPU, and
a public address WhatsApp's media can reach. It can run anywhere that has those (a small VPS, a container host that allows UDP). It needs only the database, the WhatsApp token vault
and two keys; it has no address of its own and nothing calls it. If it is not running, calls simply keep ringing for a person, exactly as before, and the settings screen says so.

    DATABASE_URL, WA_VAULT_KEY (as for the worker)   WA_LLM_API_KEY (the AI agent's model)   WA_VOICE_SARVAM_KEY (speech)
    WA_VOICE_MAX_CALLS   calls at once on this process (default 5)

Each pass: take one ringing call that belongs to a workspace with the agent switched on (voice_agent.claim), answer it, hold the conversation, hang up, write the transcript.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import threading
from typing import Callable, Optional

from prism_wa import ai_agent, calls, llm as llm_mod, voice_agent
from prism_wa.graph import Graph
from prism_wa.vault import Vault
from prism_wa.voice import providers
from prism_wa.voice.session import VoiceSession

log = logging.getLogger("prism_wa.voice_worker")

POLL_SECONDS = 1.0
BEAT_SECONDS = 30.0


def _claim(connect: Callable) -> Optional[dict]:
    conn = connect()
    try:
        with conn.cursor() as cur:
            call = voice_agent.claim(cur)
        conn.commit()
        return call
    finally:
        conn.close()


def _write(connect: Callable, fn: Callable, *args) -> None:
    conn = connect()
    try:
        with conn.cursor() as cur:
            fn(cur, *args)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


async def handle(call: dict, *, connect: Callable, stt, tts, llm, session_class=VoiceSession) -> dict:
    """One claimed call, start to finish. Never raises: whatever goes wrong is written on the call and the chat is handed to a person."""
    loop = asyncio.get_running_loop()

    def blocking(fn, *args):
        return loop.run_in_executor(None, fn, *args)
    session = session_class(stt=stt, tts=tts, brain=voice_agent.Brain(connect, call, llm=llm), greeting=call["greeting"], handoff_text=call["handoff_text"],
                            language=call["language"], voice=call["voice"], max_seconds=call["max_call_s"])
    try:
        answer = await session.answer(call["offer_sdp"])
        await blocking(voice_agent.meta_action, connect, call, {"action": "accept", "session": {"sdp_type": "answer", "sdp": answer}})
    except Exception as exc:                                                          # noqa: BLE001
        log.warning("could not take call %s: %s", call["wa_call_id"], exc)
        await session.close()
        try:
            await blocking(_write, connect, voice_agent.release, call, "the voice agent could not take the call: %s" % exc)
        except Exception:                                                             # noqa: BLE001
            log.exception("could not record a refused call")
        return {"connected": False}
    result = await session.run()
    if result["ended_by"] != "hung_up":                                               # the caller did not hang up: we do
        try:
            await blocking(voice_agent.meta_action, connect, call, {"action": "terminate"})
        except Exception as exc:                                                      # noqa: BLE001
            log.info("could not hang up call %s (it may already be over): %s", call["wa_call_id"], exc)
    summary = await blocking(voice_agent.summarise, llm, result["transcript"])
    try:
        await blocking(_write, connect, voice_agent.finish, call, result, summary)
    except Exception:                                                                 # noqa: BLE001
        log.exception("could not write the voice agent's call %s", call["wa_call_id"])
    return result


async def serve(connect: Callable, *, stt, tts, llm, stop: threading.Event, max_calls: int = 5, session_class=VoiceSession) -> None:
    loop = asyncio.get_running_loop()
    active: set = set()
    voice_agent.beat(connect)
    beat_at = loop.time()
    log.info("voice worker started (up to %d calls at once)", max_calls)
    while not stop.is_set():
        if loop.time() - beat_at >= BEAT_SECONDS:
            await loop.run_in_executor(None, voice_agent.beat, connect)
            beat_at = loop.time()
        active = {t for t in active if not t.done()}
        call = None
        if len(active) < max_calls:
            try:
                call = await loop.run_in_executor(None, _claim, connect)
            except Exception:                                                         # noqa: BLE001
                log.exception("could not look for calls")
        if call is None:
            await asyncio.sleep(POLL_SECONDS)
            continue
        active.add(asyncio.ensure_future(handle(call, connect=connect, stt=stt, tts=tts, llm=llm, session_class=session_class)))
    if active:
        await asyncio.gather(*active, return_exceptions=True)
    log.info("voice worker stopped")


def main() -> None:
    from prism_wa.main import configure_logging, connector
    configure_logging()
    dsn = os.environ.get("DATABASE_URL", "").strip()
    if not dsn:
        raise SystemExit("missing environment: DATABASE_URL")
    speech = providers.from_env(os.environ)
    if speech is None:
        raise SystemExit("missing environment: WA_VOICE_SARVAM_KEY (the speech service key)")
    model = llm_mod.from_env(os.environ)
    if model is None:
        raise SystemExit("missing environment: WA_LLM_API_KEY (the AI agent's model)")
    ai_agent.configure(model)
    calls.configure(graph=Graph(), vault=Vault.from_env())
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, lambda *_: stop.set())
        except (ValueError, OSError):
            pass
    asyncio.run(serve(connector(dsn), stt=speech[0], tts=speech[1], llm=model, stop=stop, max_calls=int(os.environ.get("WA_VOICE_MAX_CALLS") or 5)))


if __name__ == "__main__":
    main()
