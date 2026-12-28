"""Sound for the AI voice agent. 16-bit mono PCM everywhere inside; the only other things in here are the cutter that finds where a sentence starts and ends, and
the track that carries the agent's voice to the caller.

    Segmenter   listens to the caller: "a sentence began", "a sentence ended" (an energy gate that follows the room's noise; no model, no extra install)
    AgentTrack  an outgoing WebRTC audio track the agent speaks into; `clear()` is how a caller interrupts it
    to_mono16k  an incoming WebRTC frame as 16 kHz mono PCM for the speech-to-text service
"""
from __future__ import annotations

import asyncio
import io
import math
import sys
import time
import wave
from array import array
from collections import deque
from fractions import Fraction
from typing import Optional

STT_RATE = 16000            # what the speech-to-text service is sent
RTC_RATE = 48000            # what WhatsApp's Opus carries
FRAME_MS = 20
RTC_SAMPLES = RTC_RATE * FRAME_MS // 1000          # 960 samples per 20 ms


def _samples(pcm: bytes) -> array:
    a = array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    if sys.byteorder == "big":
        a.byteswap()
    return a


def _bytes(a: array) -> bytes:
    if sys.byteorder == "big":
        a = array("h", a)
        a.byteswap()
    return a.tobytes()


def rms(pcm: bytes) -> float:
    a = _samples(pcm)
    return math.sqrt(sum(x * x for x in a) / len(a)) if len(a) else 0.0


def resample(pcm: bytes, src: int, dst: int) -> bytes:
    """Linear resampling of 16-bit mono PCM. Used on the agent's own voice (24 kHz -> 48 kHz), where it is plenty; the caller's voice goes through PyAV's resampler."""
    if not pcm or src == dst:
        return pcm
    a = _samples(pcm)
    n = int(len(a) * dst / src)
    ratio, last = src / dst, len(a) - 1
    out = array("h", bytes(2 * n))
    for i in range(n):
        pos = i * ratio
        j = int(pos)
        s0 = a[j]
        s1 = a[j + 1] if j < last else s0
        out[i] = int(s0 + (s1 - s0) * (pos - j))
    return _bytes(out)


def wav_to_pcm(data: bytes) -> tuple:
    """(16-bit mono PCM, sample rate) from WAV bytes. Two channels are averaged. Raises ValueError for anything that is not 16-bit WAV."""
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            if w.getsampwidth() != 2:
                raise ValueError("the audio is not 16-bit")
            rate, channels, raw = w.getframerate(), w.getnchannels(), w.readframes(w.getnframes())
    except (wave.Error, EOFError) as exc:
        raise ValueError("the audio is not a WAV file: %s" % exc) from exc
    if channels == 2:
        a = _samples(raw)
        raw = _bytes(array("h", ((a[i] + a[i + 1]) // 2 for i in range(0, len(a) - 1, 2))))
    elif channels != 1:
        raise ValueError("the audio has %d channels" % channels)
    return raw, rate


def pcm_to_wav(pcm: bytes, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


class Segmenter:
    """Cuts the caller's audio into sentences. Feed it PCM (any chunk size); it hands back each finished sentence.

    A frame is "voiced" when it is clearly louder than the room: three times the running noise level, and never below `floor`. A sentence starts after `start_ms` of
    voiced frames (a cough is not one), keeps `preroll_ms` of what came before so the first word is not clipped, and ends after `silence_ms` of quiet. One with
    less than `min_ms` of actual sound in it is dropped; one that reaches `max_ms` is cut there."""

    def __init__(self, rate: int = STT_RATE, *, frame_ms: int = FRAME_MS, silence_ms: int = 700, start_ms: int = 120, preroll_ms: int = 240,
                 min_ms: int = 300, max_ms: int = 20000, floor: float = 250.0):
        self.rate, self.frame_ms = rate, frame_ms
        self._frame_bytes = rate * frame_ms // 1000 * 2
        self._silence_frames = max(1, silence_ms // frame_ms)
        self._start_frames = max(1, start_ms // frame_ms)
        self._min_frames = max(1, min_ms // frame_ms)
        self._max_frames = max(1, max_ms // frame_ms)
        self._preroll = deque(maxlen=max(0, preroll_ms // frame_ms))
        self.floor, self.noise = floor, floor / 3
        self._pending = bytearray()
        self._frames: list = []
        self._voiced_run = 0
        self._quiet_run = 0
        self._voiced_total = 0
        self.in_speech = False

    @property
    def run_ms(self) -> int:
        """How long the caller has been making sound without a break right now (0 when quiet). The agent is interrupted when this passes a few hundred ms."""
        return self._voiced_run * self.frame_ms

    def reset(self) -> None:
        self._pending.clear()
        self._frames, self._voiced_run, self._quiet_run, self._voiced_total, self.in_speech = [], 0, 0, 0, False
        self._preroll.clear()

    def feed(self, pcm: bytes) -> list:
        self._pending += pcm
        done = []
        while len(self._pending) >= self._frame_bytes:
            frame = bytes(self._pending[: self._frame_bytes])
            del self._pending[: self._frame_bytes]
            out = self._frame(frame)
            if out is not None:
                done.append(out)
        return done

    def _frame(self, frame: bytes) -> Optional[bytes]:
        level = rms(frame)
        voiced = level > max(self.floor, self.noise * 3.0)
        if not voiced:
            self.noise = min(self.noise * 0.95 + level * 0.05, self.floor * 4)
        if not self.in_speech:
            self._voiced_run = self._voiced_run + 1 if voiced else 0
            self._preroll.append(frame)
            if self._voiced_run >= self._start_frames:
                self.in_speech, self._quiet_run, self._voiced_total = True, 0, self._voiced_run
                self._frames = list(self._preroll)
            return None
        self._frames.append(frame)
        self._voiced_total += 1 if voiced else 0
        self._voiced_run = self._voiced_run + 1 if voiced else 0
        self._quiet_run = 0 if voiced else self._quiet_run + 1
        if self._quiet_run >= self._silence_frames or len(self._frames) >= self._max_frames:
            kept = self._frames[: len(self._frames) - self._quiet_run] if self._quiet_run else self._frames
            heard, self._voiced_total = self._voiced_total, 0
            self._frames, self.in_speech, self._voiced_run, self._quiet_run = [], False, 0, 0
            self._preroll.clear()
            return b"".join(kept) if heard >= self._min_frames else None
        return None


def to_mono16k(resampler, frame) -> bytes:
    """An incoming WebRTC audio frame (any layout, any rate) as 16 kHz mono 16-bit PCM. `resampler` is av.AudioResampler(format="s16", layout="mono", rate=16000)."""
    out = []
    for f in resampler.resample(frame) or []:
        out.append(bytes(f.planes[0])[: f.samples * 2])
    return b"".join(out)


def make_agent_track():
    """The outgoing track. Built here so importing this module does not need aiortc (the app and the tests of everything else never install it)."""
    import av
    from aiortc import MediaStreamTrack
    from aiortc.mediastreams import MediaStreamError

    class AgentTrack(MediaStreamTrack):
        kind = "audio"

        def __init__(self):
            super().__init__()
            self._buf = bytearray()
            self._start: Optional[float] = None
            self._ts = 0

        def speak(self, pcm48: bytes) -> None:
            """Queue the agent's voice (16-bit mono PCM at 48 kHz)."""
            self._buf += pcm48

        def clear(self) -> None:
            """Stop talking at once (the caller spoke over the agent)."""
            self._buf.clear()

        @property
        def speaking(self) -> bool:
            return bool(self._buf)

        async def wait_idle(self, timeout: float = 120.0) -> None:
            end = time.monotonic() + timeout
            while self._buf and time.monotonic() < end and self.readyState == "live":
                await asyncio.sleep(0.02)

        async def recv(self):
            if self.readyState != "live":
                raise MediaStreamError
            if self._start is None:
                self._start = time.monotonic()
            else:
                self._ts += RTC_SAMPLES
                wait = self._start + self._ts / RTC_RATE - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
            size = RTC_SAMPLES * 2
            chunk = bytes(self._buf[:size]).ljust(size, b"\0")
            del self._buf[:size]
            frame = av.AudioFrame(format="s16", layout="mono", samples=RTC_SAMPLES)
            plane = frame.planes[0]
            plane.update(chunk.ljust(plane.buffer_size, b"\0"))
            frame.pts, frame.sample_rate, frame.time_base = self._ts, RTC_RATE, Fraction(1, RTC_RATE)
            return frame

    return AgentTrack()
