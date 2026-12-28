"""One phone call with the AI voice agent: answer WhatsApp's offer, listen, think, speak, hand over, hang up.

How a call runs (everything in one asyncio loop; the slow parts — speech to text, the language model, text to speech — run on a small thread pool):

    answer(offer)   WhatsApp's session description in, ours out (WebRTC, through aiortc). The caller sends Opus; we send Opus.
    listen          the caller's audio is cut into sentences (audio.Segmenter). If the caller talks over the agent, the agent stops at once.
    converse        greeting -> [sentence -> text -> the AI agent's answer -> speech] until: the AI hands over, the caller goes quiet twice, the time limit, or a hang-up
    result          the transcript, how long it lasted, whether it handed over and why — what voice_agent.finish() writes to the database

The session knows nothing about the database or Meta: `stt`, `tts` and `brain` are passed in (providers.py, and voice_agent.Brain), which is also how the tests drive it.
Nothing here has run against WhatsApp: the media path is tested between two aiortc peers on this machine."""
from __future__ import annotations

import asyncio
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from prism_wa.voice import audio
from prism_wa.voice.providers import LANGUAGES, SpeechError

log = logging.getLogger("prism_wa.voice")

CONNECT_TIMEOUT = 20.0
BARGE_IN_MS = 300
MAX_MISSES = 3                  # sentences the speech service could not read, in a row, before a person is asked to call back
MAX_FAULTS = 2                  # failures of the speech or language services, in a row, before the same

WORDS = {
    "still_there": {"en-IN": "Are you still there?", "hi-IN": "क्या आप अभी भी लाइन पर हैं?", "gu-IN": "શું તમે હજી લાઇન પર છો?"},
    "goodbye": {"en-IN": "Thank you for calling. Goodbye.", "hi-IN": "कॉल करने के लिए धन्यवाद। नमस्ते।", "gu-IN": "કૉલ કરવા બદલ આભાર. નમસ્તે."},
    "repeat": {"en-IN": "Sorry, I did not catch that. Could you say it again?", "hi-IN": "माफ़ कीजिए, मैं समझ नहीं पाई। क्या आप दोबारा बोल सकते हैं?",
               "gu-IN": "માફ કરશો, મને સમજાયું નહીં. શું તમે ફરીથી કહી શકો?"},
    "fault": {"en-IN": "Sorry, something went wrong on my side. A colleague will call you back.", "hi-IN": "माफ़ कीजिए, मेरी तरफ़ से कुछ गड़बड़ हो गई। हमारे सहकर्मी आपको वापस कॉल करेंगे।",
              "gu-IN": "માફ કરશો, મારી બાજુથી કંઈક ભૂલ થઈ. અમારા સહકર્મી તમને પાછો ફોન કરશે."},
    "time_up": {"en-IN": "I have to end this call now. A colleague will follow up with you on WhatsApp.", "hi-IN": "मुझे अभी यह कॉल समाप्त करना होगा। हमारे सहकर्मी व्हाट्सऐप पर आपसे संपर्क करेंगे।",
                "gu-IN": "મારે હવે આ કૉલ પૂરો કરવો પડશે. અમારા સહકર્મી વોટ્સએપ પર તમારો સંપર્ક કરશે."},
}


def word(key: str, language: str) -> str:
    table = WORDS[key]
    return table.get(language) or table["en-IN"]


class VoiceSession:
    """`stt`/`tts` are providers.py objects; `brain.reply(text, history) -> {"reply": str, "handoff": bool, "reason": str}` is called on a thread."""

    def __init__(self, *, stt, tts, brain, greeting: str = "", handoff_text: str = "", language: str = "en-IN", voice: str = "priya", max_seconds: float = 300,
                 idle_seconds: float = 15, connect_timeout: float = CONNECT_TIMEOUT, segmenter: Optional[audio.Segmenter] = None):
        self.stt, self.tts, self.brain = stt, tts, brain
        self.greeting, self.handoff_text, self.voice = greeting.strip(), handoff_text.strip(), voice
        self.language = language if language in LANGUAGES else "en-IN"
        self.max_seconds, self.idle_seconds, self.connect_timeout = max_seconds, idle_seconds, connect_timeout
        self.segmenter = segmenter or audio.Segmenter()
        self.transcript: list = []
        self.handoff, self.reason, self.ended_by, self.error = False, "", "", ""
        self.interrupted = False
        self.pc = None
        self.track = None
        self._pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="voice")
        self._heard: "asyncio.Queue" = None
        self._done: "asyncio.Event" = None
        self._connected: "asyncio.Event" = None
        self._tasks: list = []
        self._t0: Optional[float] = None
        self._t_end: Optional[float] = None
        self._faults = 0

    # ── the connection ───────────────────────────────────────────────────────
    async def answer(self, offer_sdp: str) -> str:
        """WhatsApp's offer in, our answer out. The call has not started carrying sound yet: the caller sends our answer to WhatsApp, then `run()`."""
        from aiortc import RTCPeerConnection, RTCSessionDescription
        self._heard, self._done, self._connected = asyncio.Queue(), asyncio.Event(), asyncio.Event()
        self.pc = RTCPeerConnection()
        self.track = audio.make_agent_track()

        @self.pc.on("connectionstatechange")
        async def _state():
            state = self.pc.connectionState
            if state == "connected":
                self._connected.set()
            elif state in ("failed", "closed"):
                self._finish("hung_up" if self._connected.is_set() else "no_media")

        @self.pc.on("track")
        def _track(track):
            if track.kind == "audio":
                self._tasks.append(asyncio.ensure_future(self._listen(track)))

        await self.pc.setRemoteDescription(RTCSessionDescription(sdp=offer_sdp, type="offer"))
        for transceiver in self.pc.getTransceivers():
            if transceiver.kind == "audio":
                self.pc.addTrack(self.track)
                break
        await self.pc.setLocalDescription(await self.pc.createAnswer())
        return self.pc.localDescription.sdp

    def _finish(self, why: str) -> None:
        if self._done is not None and not self._done.is_set():
            self.ended_by = self.ended_by or why
            self._t_end = time.monotonic()
            self._done.set()

    async def run(self) -> dict:
        """Carry the call until it ends. -> result()."""
        try:
            try:
                await asyncio.wait_for(self._connected.wait(), self.connect_timeout)
            except asyncio.TimeoutError:
                self._finish("no_media")
                return self.result()
            self._t0 = time.monotonic()
            conversation = asyncio.ensure_future(self._converse())
            self._tasks.append(conversation)
            try:
                await asyncio.wait_for(self._done.wait(), self.max_seconds)
            except asyncio.TimeoutError:
                conversation.cancel()
                self.track.clear()
                self.handoff, self.reason = True, self.reason or "the call reached its time limit"
                try:
                    await self._say(word("time_up", self.language))
                except Exception:                                                     # noqa: BLE001
                    pass
                self._finish("time")
        finally:
            await self.close()
        return self.result()

    async def close(self) -> None:
        self._finish("closed")
        for t in self._tasks:
            if not t.done() and t is not asyncio.current_task():
                t.cancel()
        if self.pc is not None:
            try:
                await self.pc.close()
            except Exception:                                                         # noqa: BLE001
                pass
        self._pool.shutdown(wait=False)

    def result(self) -> dict:
        end = self._t_end or time.monotonic()
        return {"transcript": list(self.transcript), "seconds": int(max(0.0, end - self._t0)) if self._t0 else 0, "handoff": self.handoff, "reason": self.reason,
                "ended_by": self.ended_by, "language": self.language, "connected": bool(self._t0)}

    # ── listening ────────────────────────────────────────────────────────────
    async def _listen(self, track) -> None:
        import av
        from aiortc.mediastreams import MediaStreamError
        resampler = av.AudioResampler(format="s16", layout="mono", rate=audio.STT_RATE)
        try:
            while not self._done.is_set():
                frame = await track.recv()
                sentences = self.segmenter.feed(audio.to_mono16k(resampler, frame))
                if self.track.speaking and self.segmenter.run_ms >= BARGE_IN_MS:
                    self.track.clear()                                                # the caller spoke over the agent: stop at once
                    self.interrupted = True
                for s in sentences:
                    self._heard.put_nowait(s)
        except MediaStreamError:
            pass
        except asyncio.CancelledError:
            raise
        except Exception:                                                             # noqa: BLE001
            log.exception("the caller's audio stopped being readable")
        finally:
            self._finish("hung_up")

    # ── talking ──────────────────────────────────────────────────────────────
    def _log(self, who: str, text: str, **extra) -> None:
        self.transcript.append({"who": who, "text": text, "at": int(time.monotonic() - self._t0) if self._t0 else 0, **extra})

    def _history(self) -> list:
        return [{"from": "bot" if t["who"] == "agent" else "customer", "text": t["text"]} for t in self.transcript[:-1]]       # the last line is the sentence being answered

    async def _run(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self._pool, fn, *args)

    async def _say(self, text: str) -> None:
        text = (text or "").strip()
        if not text or self._done.is_set():
            return
        try:
            pcm = await self._run(self.tts.synth, text, self.language, self.voice)
        except SpeechError as exc:
            log.warning("could not speak: %s", exc)
            raise
        if not pcm or self._done.is_set():
            return
        self.interrupted = False
        self._log("agent", text)
        self.track.speak(pcm)
        await self.track.wait_idle(timeout=len(pcm) / (2.0 * audio.RTC_RATE) + 5.0)
        if self.interrupted:
            self.transcript[-1]["interrupted"] = True

    async def _hand_over(self, reason: str, say: str = "") -> None:
        self.handoff, self.reason = True, reason
        for line in (say, self.handoff_text):
            if line:
                try:
                    await self._say(line)
                except SpeechError:
                    break
        self._finish("handoff")

    async def _converse(self) -> None:
        try:
            await self._converse_inner()
        except asyncio.CancelledError:
            raise
        except SpeechError:
            await self._hand_over("the speech service failed")
        except Exception:                                                             # noqa: BLE001
            log.exception("the voice agent's conversation failed")
            self.error = "the conversation failed"
            await self._hand_over("the voice agent hit an error")

    async def _converse_inner(self) -> None:
        if self.greeting:
            await self._say(self.greeting)
        prompted = misses = 0
        while not self._done.is_set():
            try:
                pcm = await asyncio.wait_for(self._heard.get(), self.idle_seconds)
            except asyncio.TimeoutError:
                if prompted == 0:
                    prompted = 1
                    await self._say(word("still_there", self.language))
                    continue
                await self._say(word("goodbye", self.language))
                self._finish("silence")
                return
            prompted = 0
            try:
                heard = await self._run(self.stt.transcribe, pcm, "unknown")
            except SpeechError as exc:
                log.warning("could not understand the caller: %s", exc)
                self._faults += 1
                if self._faults >= MAX_FAULTS:
                    return await self._hand_over("the speech-to-text service failed", word("fault", self.language))
                continue
            if heard.get("language") in LANGUAGES:
                self.language = heard["language"]
            text = (heard.get("text") or "").strip()
            if not text:
                misses += 1
                if misses >= MAX_MISSES:
                    return await self._hand_over("the agent could not make out what was said", word("fault", self.language))
                await self._say(word("repeat", self.language))
                continue
            misses = self._faults = 0
            self._log("customer", text)
            try:
                out = await self._run(self.brain.reply, text, self._history())
            except Exception:                                                         # noqa: BLE001
                log.exception("the AI agent could not answer")
                self._faults += 1
                if self._faults >= MAX_FAULTS:
                    return await self._hand_over("the AI agent could not answer", word("fault", self.language))
                continue
            if out.get("reply"):
                await self._say(out["reply"])
            if out.get("handoff"):
                return await self._hand_over(out.get("reason") or "the AI agent asked for a person")
