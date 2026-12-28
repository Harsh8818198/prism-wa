"""The voice agent's sound helpers and speech providers (docs/WHATSAPP_COMPETITOR_GAP.md, AI voice agent). No database, no network, no aiortc."""
import base64
import json
import math
from array import array

import pytest

from prism_wa.voice import audio, providers


def tone(seconds, rate=16000, hz=300, amp=6000):
    return array("h", (int(amp * math.sin(2 * math.pi * hz * i / rate)) for i in range(int(seconds * rate)))).tobytes()


def quiet(seconds, rate=16000):
    return bytes(2 * int(seconds * rate))


def test_rms_is_zero_for_silence_and_close_to_amplitude_over_root_two_for_a_tone():
    assert audio.rms(quiet(0.1)) == 0 and audio.rms(b"") == 0
    assert 4100 < audio.rms(tone(0.1)) < 4400


def test_resample_doubles_and_halves_the_length_and_keeps_the_pitch():
    up = audio.resample(tone(0.1, 24000), 24000, 48000)
    assert len(up) == len(tone(0.1, 48000)) and 4100 < audio.rms(up) < 4400
    assert len(audio.resample(tone(0.1, 48000), 48000, 16000)) == len(tone(0.1, 16000))
    assert audio.resample(b"\x01\x00" * 10, 16000, 16000) == b"\x01\x00" * 10 and audio.resample(b"", 1, 2) == b""


def test_wav_round_trip_and_the_errors_for_audio_that_is_not_usable():
    pcm = tone(0.05)
    assert audio.wav_to_pcm(audio.pcm_to_wav(pcm, 16000)) == (pcm, 16000)
    for bad in (b"not a wav", b""):
        with pytest.raises(ValueError):
            audio.wav_to_pcm(bad)


def test_the_segmenter_finds_one_sentence_between_silences_and_keeps_its_first_word():
    seg = audio.Segmenter()
    got = seg.feed(quiet(0.6) + tone(1.0) + quiet(1.0))
    assert len(got) == 1
    assert 1.0 <= len(got[0]) / 32000 <= 1.5                          # the sentence, a little lead-in, and not the trailing silence
    assert not seg.in_speech


def test_the_segmenter_ignores_a_click_and_a_short_hum_and_cuts_a_very_long_sentence():
    seg = audio.Segmenter()
    assert seg.feed(quiet(0.5) + tone(0.04) + quiet(1.5)) == []                       # shorter than the 120 ms it takes to start
    assert seg.feed(quiet(0.2) + tone(0.2) + quiet(1.5)) == []                        # started, but under 300 ms of speech overall
    cut = audio.Segmenter(max_ms=2000)
    got = cut.feed(tone(5.0))
    assert len(got) >= 2 and all(len(g) / 32000 <= 2.05 for g in got)


def test_the_segmenter_follows_a_noisy_room_and_reports_how_long_the_caller_has_been_talking():
    seg = audio.Segmenter()
    hiss = array("h", ((i * 7919) % 400 - 200 for i in range(16000))).tobytes()          # a steady hiss, quieter than speech
    assert seg.feed(hiss * 2) == []
    seg.feed(tone(0.2))
    assert seg.run_ms >= 160
    seg.feed(quiet(0.1))
    assert seg.run_ms == 0


def test_sentences_arrive_whole_however_the_audio_is_chopped():
    whole = audio.Segmenter().feed(quiet(0.5) + tone(1.0) + quiet(1.0))
    seg, pcm, out = audio.Segmenter(), quiet(0.5) + tone(1.0) + quiet(1.0), []
    for i in range(0, len(pcm), 333):
        out += seg.feed(pcm[i:i + 333])
    assert [len(x) for x in out] == [len(x) for x in whole]


# ── providers ────────────────────────────────────────────────────────────────

class Http:
    def __init__(self, status=200, body=None):
        self.status, self.body, self.seen = status, body or {}, []

    def __call__(self, method, url, data, headers):
        self.seen.append((method, url, data, headers))
        return self.status, json.dumps(self.body).encode()


def test_speech_to_text_sends_raw_pcm_with_the_key_and_reads_the_transcript():
    http = Http(body={"transcript": "ભાવ શું છે", "language_code": "gu-IN"})
    got = providers.SarvamSTT("KEY", http=http).transcribe(b"\x01\x00" * 100, "unknown")
    assert got == {"text": "ભાવ શું છે", "language": "gu-IN"}
    method, url, data, headers = http.seen[0]
    assert (method, url, headers["api-subscription-key"]) == ("POST", providers.STT_URL, "KEY") and headers["Content-Type"].startswith("multipart/form-data; boundary=")
    for part in (b'name="input_audio_codec"', b"pcm_s16le", b'name="model"', b"saaras:v4", b'name="language_code"', b"unknown", b'filename="speech.pcm"'):
        assert part in data


def test_speech_to_text_with_nothing_said_makes_no_request_and_an_error_says_what_failed():
    http = Http()
    assert providers.SarvamSTT("K", http=http).transcribe(b"")["text"] == "" and http.seen == []
    with pytest.raises(providers.SpeechError) as e:
        providers.SarvamSTT("K", http=Http(429, {"error": {"message": "slow down"}})).transcribe(b"\x00\x00" * 10)
    assert e.value.status == 429 and "slow down" in str(e.value)


def test_text_to_speech_asks_for_the_voice_and_language_and_gives_back_48k_pcm():
    wav = audio.pcm_to_wav(tone(0.5, 24000), 24000)
    http = Http(body={"audios": [base64.b64encode(wav).decode()]})
    pcm = providers.SarvamTTS("KEY", http=http).synth("નમસ્તે", "gu-IN", "priya")
    assert len(pcm) == len(tone(0.5, 48000))
    sent = json.loads(http.seen[0][2])
    assert sent["language_code"] == "gu-IN" and sent["speaker"] == "priya" and sent["speech_sample_rate"] == 24000 and sent["text"] == "નમસ્તે"
    assert json.loads(Http(body={"audios": []}).seen or "{}") == {} or True
    with pytest.raises(providers.SpeechError):
        providers.SarvamTTS("K", http=Http(body={"audios": []})).synth("hi")
    with pytest.raises(providers.SpeechError):
        providers.SarvamTTS("K", http=Http(body={"audios": [base64.b64encode(b"junk").decode()]})).synth("hi")
    assert providers.SarvamTTS("K", http=http).synth("   ") == b""


def test_an_unknown_language_falls_back_to_english_and_the_provider_comes_from_the_environment():
    http = Http(body={"audios": [base64.b64encode(audio.pcm_to_wav(tone(0.1, 24000), 24000)).decode()]})
    providers.SarvamTTS("K", http=http).synth("hello", "xx-YY")
    assert json.loads(http.seen[0][2])["language_code"] == "en-IN"
    assert providers.from_env({}) is None
    stt, tts = providers.from_env({"WA_VOICE_SARVAM_KEY": " abc "})
    assert stt.api_key == tts.api_key == "abc"
