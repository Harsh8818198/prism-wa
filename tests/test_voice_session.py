"""One call with the voice agent, over a real WebRTC connection between two aiortc peers on this machine: the caller's microphone is a tone, the agent's speech
service, language model and voice are fakes. What it proves is the media path and the conversation logic; it does not prove WhatsApp's own session description
is accepted (that needs a real call)."""
import asyncio
import math
import time
from array import array

import pytest

aiortc = pytest.importorskip("aiortc", reason="the voice agent's media needs aiortc (pip install -r requirements-voice.txt); the gateway does not")

from prism_wa.voice import audio, providers, session as S


def tone(seconds, rate=48000, hz=300, amp=6000):
    return array("h", (int(amp * math.sin(2 * math.pi * hz * i / rate)) for i in range(int(seconds * rate)))).tobytes()


class FakeSTT:
    def __init__(self, *texts, language="en-IN"):
        self.texts, self.language, self.calls = list(texts), language, 0

    def transcribe(self, pcm, language="unknown"):
        self.calls += 1
        if isinstance(self.texts[0] if self.texts else None, Exception):
            raise self.texts.pop(0)
        return {"text": self.texts.pop(0) if self.texts else "ok", "language": self.language}


class FakeTTS:
    def __init__(self):
        self.said = []

    def synth(self, text, language="en-IN", voice="priya"):
        self.said.append((text, language))
        return tone(0.5)


class FakeBrain:
    def __init__(self, *replies):
        self.replies, self.seen = list(replies), []

    def reply(self, text, history):
        self.seen.append((text, [dict(h) for h in history]))
        r = self.replies.pop(0) if self.replies else {"reply": "ok", "handoff": False}
        if isinstance(r, Exception):
            raise r
        return r


async def call(session, *, speak=(), after=1.0, timeout=40):
    """Ring the session from a 'customer' peer. `speak` is a list of (seconds from connection, seconds of tone). Returns (result, seconds of agent audio heard)."""
    from aiortc import RTCPeerConnection, RTCSessionDescription
    customer, mic = RTCPeerConnection(), audio.make_agent_track()
    customer.addTrack(mic)
    heard = {"loud": 0}

    @customer.on("track")
    def _t(track):
        async def drain():
            try:
                while True:
                    f = await track.recv()
                    if audio.rms(bytes(f.planes[0])[: f.samples * 2 * len(f.layout.channels)]) > 800:
                        heard["loud"] += 1
            except Exception:                                                  # noqa: BLE001
                pass
        asyncio.ensure_future(drain())

    await customer.setLocalDescription(await customer.createOffer())
    answer = await session.answer(customer.localDescription.sdp)
    await customer.setRemoteDescription(RTCSessionDescription(sdp=answer, type="answer"))
    run = asyncio.ensure_future(session.run())
    t0 = time.monotonic()

    async def talk():
        for start, length in speak:
            await asyncio.sleep(max(0, start - (time.monotonic() - t0)))
            mic.speak(tone(length))
    asyncio.ensure_future(talk())
    try:
        result = await asyncio.wait_for(run, timeout)
    finally:
        await customer.close()
    return result, heard["loud"] * 0.02


def run(coro):
    return asyncio.run(coro)


def make(stt=None, brain=None, **kw):
    kw.setdefault("greeting", "Hello, how can I help?")
    kw.setdefault("idle_seconds", 6)
    return S.VoiceSession(stt=stt or FakeSTT("what is the price"), tts=FakeTTS(), brain=brain or FakeBrain({"reply": "It starts at ten rupees.", "handoff": False}), **kw)


def test_a_call_greets_listens_answers_and_hands_over_when_the_agent_says_so():
    brain = FakeBrain({"reply": "It starts at ten rupees.", "handoff": False}, {"reply": "Let me get a colleague.", "handoff": True, "reason": "asked for a person"})
    s = make(stt=FakeSTT("what is the price", "give me a person"), brain=brain, handoff_text="Someone will call you back.")
    result, loud = run(call(s, speak=[(2.5, 1.0), (7.5, 1.0)]))
    who = [(t["who"], t["text"]) for t in result["transcript"]]
    assert who[0] == ("agent", "Hello, how can I help?")
    assert ("customer", "what is the price") in who and ("agent", "It starts at ten rupees.") in who
    assert ("customer", "give me a person") in who and who[-1] == ("agent", "Someone will call you back.")
    assert result["handoff"] and result["reason"] == "asked for a person" and result["ended_by"] == "handoff" and result["connected"]
    assert loud > 1.0                                                                      # the caller really heard the agent's voice
    assert brain.seen[1][1] == [{"from": "bot", "text": "Hello, how can I help?"}, {"from": "customer", "text": "what is the price"}, {"from": "bot", "text": "It starts at ten rupees."}]


def test_a_silent_caller_is_asked_once_then_the_call_ends_politely():
    s = make(idle_seconds=2)
    result, _ = run(call(s))
    texts = [t["text"] for t in result["transcript"] if t["who"] == "agent"]
    assert texts == ["Hello, how can I help?", "Are you still there?", "Thank you for calling. Goodbye."]
    assert result["ended_by"] == "silence" and not result["handoff"]


def test_the_agent_answers_in_the_language_the_caller_used_and_speaks_it():
    tts = FakeTTS()
    s = S.VoiceSession(stt=FakeSTT("ભાવ શું છે", language="gu-IN"), tts=tts, brain=FakeBrain({"reply": "દસ રૂપિયા.", "handoff": False}), greeting="Hello", idle_seconds=2)
    result, _ = run(call(s, speak=[(2.0, 1.0)]))
    assert ("દસ રૂપિયા.", "gu-IN") in tts.said and result["language"] == "gu-IN"
    assert ("Thank you for calling. Goodbye.", "gu-IN") not in tts.said and ("કૉલ કરવા બદલ આભાર. નમસ્તે.", "gu-IN") in tts.said


def test_a_call_over_its_time_limit_ends_with_a_hand_over():
    s = make(max_seconds=4, idle_seconds=30)
    result, _ = run(call(s))
    assert result["ended_by"] == "time" and result["handoff"] and "time limit" in result["reason"]
    assert any("I have to end this call now" in t["text"] for t in result["transcript"])


def test_a_speech_service_that_keeps_failing_hands_the_call_to_a_person():
    s = make(stt=FakeSTT(providers.SpeechError("down"), providers.SpeechError("down")), idle_seconds=10)
    result, _ = run(call(s, speak=[(2.0, 1.0), (5.0, 1.0)]))
    assert result["handoff"] and "speech-to-text" in result["reason"]


def test_a_caller_who_cannot_be_understood_three_times_is_handed_over():
    s = make(stt=FakeSTT("", "", ""), idle_seconds=10)
    result, _ = run(call(s, speak=[(2.0, 1.0), (4.5, 1.0), (7.0, 1.0)]))
    assert result["handoff"] and "make out" in result["reason"]
    assert [t["text"] for t in result["transcript"] if t["who"] == "agent"].count("Sorry, I did not catch that. Could you say it again?") == 2


def test_the_caller_talking_over_the_agent_stops_it_at_once():
    class Long(FakeTTS):
        def synth(self, text, language="en-IN", voice="priya"):
            self.said.append((text, language))
            return tone(6.0)
    s = S.VoiceSession(stt=FakeSTT("stop"), tts=Long(), brain=FakeBrain({"reply": "ok", "handoff": False}), greeting="A very long greeting", idle_seconds=2)
    t0 = time.monotonic()
    result, _ = run(call(s, speak=[(1.5, 1.0)]))
    greeting = result["transcript"][0]
    assert greeting["who"] == "agent" and greeting.get("interrupted") is True
    assert ("customer", "stop") in [(t["who"], t["text"]) for t in result["transcript"]]


def test_a_call_that_never_connects_ends_as_no_media():
    s = make(connect_timeout=1.0)

    async def never():
        from aiortc import RTCPeerConnection
        c = RTCPeerConnection()
        c.addTrack(audio.make_agent_track())
        await c.setLocalDescription(await c.createOffer())
        await s.answer(c.localDescription.sdp)                       # the caller never applies our answer
        result = await s.run()
        await c.close()
        return result
    result = run(never())
    assert result["ended_by"] == "no_media" and not result["connected"] and result["transcript"] == []
