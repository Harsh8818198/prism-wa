"""Speech to text and text to speech for the voice agent. Sarvam, because it speaks Gujarati, Hindi and Indian English (docs.sarvam.ai, read 28-Dec-2026).

    stt.transcribe(pcm16k, language)   -> {"text": str, "language": "gu-IN"}       POST api.sarvam.ai/speech-to-text   (a sentence of up to 30 s, sent as raw PCM)
    tts.synth(text, language, voice)   -> 16-bit mono PCM at 48 kHz              POST api.sarvam.ai/text-to-speech   (JSON with base64 WAV)

Both are plain request-and-answer calls made on a worker thread, so a sentence is heard a moment after it is said (about a second or two) rather than word by word.
Another provider is one more class with the same two methods. The HTTP is injectable (the same shape as llm.py's) so tests never touch the network.
Configuration, in the voice worker's environment:   WA_VOICE_SARVAM_KEY   (without it the voice worker refuses to start)
Nothing here has run against Sarvam: it is tested against a fake that answers in the documented shapes."""
from __future__ import annotations

import base64
import json
import os
import uuid
from typing import Callable, Optional

from prism_wa.llm import urllib_transport
from prism_wa.voice import audio

LANGUAGES = ("en-IN", "hi-IN", "gu-IN", "mr-IN", "bn-IN", "ta-IN", "te-IN", "kn-IN", "ml-IN", "pa-IN", "od-IN")
LANGUAGE_NAMES = {"en-IN": "English", "hi-IN": "Hindi", "gu-IN": "Gujarati", "mr-IN": "Marathi", "bn-IN": "Bengali", "ta-IN": "Tamil", "te-IN": "Telugu",
                  "kn-IN": "Kannada", "ml-IN": "Malayalam", "pa-IN": "Punjabi", "od-IN": "Odia"}
STT_URL = "https://api.sarvam.ai/speech-to-text"
TTS_URL = "https://api.sarvam.ai/text-to-speech"
STT_MODEL = "saaras:v4"
TTS_MODEL = "bulbul:v3"
TTS_RATE = 24000
MAX_TTS_CHARS = 2500
DEFAULT_VOICE = "priya"
VOICES = ("priya", "neha", "pooja", "ritu", "kavya", "simran", "shreya", "roopa", "shubh", "aditya", "rahul", "rohan", "amit", "dev", "ratan", "varun")


class SpeechError(Exception):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


def _multipart(fields: dict, file_field: str, file_name: str, file_bytes: bytes, content_type: str) -> tuple:
    boundary = uuid.uuid4().hex
    body = bytearray()
    for k, v in fields.items():
        body += ('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (boundary, k, v)).encode("utf-8")
    body += ('--%s\r\nContent-Disposition: form-data; name="%s"; filename="%s"\r\nContent-Type: %s\r\n\r\n' % (boundary, file_field, file_name, content_type)).encode()
    body += file_bytes + ("\r\n--%s--\r\n" % boundary).encode()
    return bytes(body), "multipart/form-data; boundary=%s" % boundary


def _json(status: int, raw: bytes, what: str) -> dict:
    try:
        data = json.loads(raw.decode("utf-8") or "{}")
    except ValueError:
        data = {}
    if status >= 400:
        detail = data.get("error") or data.get("message") or data.get("detail") or ""
        if isinstance(detail, dict):
            detail = detail.get("message") or json.dumps(detail)[:200]
        raise SpeechError("%s said %s%s" % (what, status, (": %s" % detail) if detail else ""), status)
    return data


class SarvamSTT:
    def __init__(self, api_key: str, *, http: Callable = urllib_transport, model: str = STT_MODEL):
        self.api_key, self.http, self.model = api_key, http, model

    def transcribe(self, pcm16k: bytes, language: str = "unknown") -> dict:
        if not pcm16k:
            return {"text": "", "language": language}
        fields = {"model": self.model, "mode": "transcribe", "language_code": language if language in LANGUAGES else "unknown", "input_audio_codec": "pcm_s16le"}
        body, ctype = _multipart(fields, "file", "speech.pcm", pcm16k, "application/octet-stream")
        status, raw = self.http("POST", STT_URL, body, {"api-subscription-key": self.api_key, "Content-Type": ctype})
        data = _json(status, raw, "the speech-to-text service")
        return {"text": str(data.get("transcript") or "").strip(), "language": data.get("language_code") or (language if language in LANGUAGES else "")}


class SarvamTTS:
    def __init__(self, api_key: str, *, http: Callable = urllib_transport, model: str = TTS_MODEL):
        self.api_key, self.http, self.model = api_key, http, model

    def synth(self, text: str, language: str = "en-IN", voice: str = DEFAULT_VOICE) -> bytes:
        text = (text or "").strip()[:MAX_TTS_CHARS]
        if not text:
            return b""
        body = json.dumps({"text": text, "language_code": language if language in LANGUAGES else "en-IN", "speaker": voice or DEFAULT_VOICE, "model": self.model,
                           "speech_sample_rate": TTS_RATE, "pace": 1.0}).encode()
        status, raw = self.http("POST", TTS_URL, body, {"api-subscription-key": self.api_key, "Content-Type": "application/json"})
        data = _json(status, raw, "the text-to-speech service")
        clips = data.get("audios") or []
        if not clips:
            raise SpeechError("the text-to-speech service sent no audio")
        try:
            pcm, rate = audio.wav_to_pcm(base64.b64decode(clips[0]))
        except (ValueError, TypeError) as exc:
            raise SpeechError("the text-to-speech service sent audio that could not be read: %s" % exc) from exc
        return audio.resample(pcm, rate, audio.RTC_RATE)


def from_env(env=None, *, http: Optional[Callable] = None) -> Optional[tuple]:
    """(stt, tts) from the environment, or None when no key is set."""
    env = env if env is not None else os.environ
    key = (env.get("WA_VOICE_SARVAM_KEY") or "").strip()
    if not key:
        return None
    kw = {"http": http} if http else {}
    return SarvamSTT(key, **kw), SarvamTTS(key, **kw)
