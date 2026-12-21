"""Plan S, phase 2b: echo removal on the Mac.

The Mac knows exactly what it sent to the radio. The radio's sound comes back through the mic, so over music (or Buddy's
own voice) the words Wells says are mixed with a delayed, changed copy of something Buddy already has. Buddy now lines up
what it sent with what the mic heard (finding the delay itself) and subtracts it with an NLMS adaptive filter before the
speech-to-text step. Tested on made-up audio: the "music" is noise with a beat, the room is a delay and an echo tail, the
"voice" is a gappy burst of noise: nothing recorded in the house.
"""
import numpy as np
import pytest

from buddy import echo
from buddy.echo import EchoReference, clean, estimate_lag

SR = 16000
rng = np.random.default_rng(7)


def music(seconds):
    n = int(seconds * SR)
    t = np.arange(n) / SR
    base = rng.standard_normal(n)
    kernel = np.ones(6) / 6  # a bit of low-pass, like real music
    base = np.convolve(base, kernel, "same")
    beat = 0.6 + 0.4 * np.sin(2 * np.pi * 2.0 * t)
    tones = 0.5 * np.sin(2 * np.pi * 440 * t) + 0.3 * np.sin(2 * np.pi * 1320 * t)
    return ((base + tones) * beat * 0.08).astype(np.float32)


def voice(seconds, start, stop):
    n = int(seconds * SR)
    t = np.arange(n) / SR
    env = np.clip(np.sin(2 * np.pi * 3.5 * t), 0, 1) ** 0.5
    env[: int(start * SR)] = 0
    env[int(stop * SR):] = 0
    carrier = np.convolve(rng.standard_normal(n), np.ones(3) / 3, "same")
    return (carrier * env * 0.12).astype(np.float32)


def room(ref, delay_s=0.36, gain=0.5):
    """The radio's sound as the mic hears it: late, quieter, smeared."""
    h = np.zeros(300, np.float32)
    h[0] = 1.0
    h[40:300] = rng.standard_normal(260) * np.exp(-np.arange(260) / 70) * 0.25
    out = np.convolve(ref, h)[: len(ref)] * gain
    d = int(delay_s * SR)
    return np.concatenate([np.zeros(d, np.float32), out])[: len(ref)].astype(np.float32)


def to16(x):
    return np.clip(x * 32768, -32768, 32767).astype(np.int16)


def db(x):
    return 10 * np.log10(np.mean(np.square(x.astype(np.float64))) + 1e-12)


def scene(seconds=6.0, speech=(2.5, 4.5), delay_s=0.36):
    ref = music(seconds)
    echo_ = room(ref, delay_s)
    talk = voice(seconds, *speech)
    mic = echo_ + talk + (rng.standard_normal(len(ref)) * 0.002).astype(np.float32)
    return ref, echo_, talk, mic


def with_history(ref, lead_s=2.5):
    """The reference as the filter sees it: some history before the mic's utterance starts."""
    return np.concatenate([music(lead_s) * 0, ref])


# ---------- finding the delay ----------
@pytest.mark.parametrize("delay_s", [0.0, 0.12, 0.36, 0.9, 1.7])
def test_the_delay_is_found(delay_s):
    ref, echo_, talk, mic = scene(delay_s=delay_s)
    lag = estimate_lag(to16(mic), ref, max_lag_s=2.5)
    assert lag is not None and abs(lag - int(delay_s * SR)) <= 3


def test_no_delay_is_claimed_when_the_music_is_not_in_the_mic():
    ref = music(6)
    mic = voice(6, 1, 5) + (rng.standard_normal(6 * SR) * 0.002).astype(np.float32)
    assert estimate_lag(to16(mic), ref, max_lag_s=2.5) is None


# ---------- taking the echo out ----------
def test_the_echo_alone_is_taken_down_a_long_way():
    ref, echo_, talk, mic = scene(speech=(0, 0))
    out, info = clean(to16(mic), ref)
    assert info["lag"] is not None
    tail = slice(int(1.5 * SR), None)  # after the filter has settled
    drop = db(to16(mic)[tail] / 32768) - db(out[tail] / 32768)
    assert drop >= 18, drop  # measured on six different rooms: 21 to 23 dB
    assert info["erle_db"] >= 15


def test_a_voice_over_music_comes_out_cleaner_and_whole():
    ref, echo_, talk, mic = scene()
    out, info = clean(to16(mic), ref)
    m16 = to16(mic).astype(np.float32) / 32768
    o = out.astype(np.float32) / 32768
    seg = slice(int(2.5 * SR), int(4.5 * SR))
    # how much of what's left is not the voice: the music before, and after
    before = db(m16[seg] - talk[seg]) - db(talk[seg])
    after = db(o[seg] - talk[seg]) - db(talk[seg])
    assert after <= before - 10, (before, after)  # the voice stands at least 10 dB clearer (measured 14 to 19)
    gain = float(np.dot(o[seg], talk[seg]) / np.dot(talk[seg], talk[seg]))
    assert 0.8 <= gain <= 1.15, gain  # and wasn't made quieter or louder


def test_without_the_music_in_the_mic_nothing_is_changed():
    ref = music(6)
    mic = voice(6, 1, 5) + (rng.standard_normal(6 * SR) * 0.002).astype(np.float32)
    m16 = to16(mic)
    out, info = clean(m16, ref)
    assert info["lag"] is None and np.array_equal(out, m16)


def test_a_silent_reference_changes_nothing():
    mic = to16(voice(4, 0.5, 3.5))
    out, info = clean(mic, np.zeros(4 * SR, np.float32))
    assert info["lag"] is None and np.array_equal(out, mic)


def test_it_is_never_worse_than_the_mic_block_by_block():
    ref, echo_, talk, mic = scene()
    m16 = to16(mic)
    out, _ = clean(m16, ref)
    for i in range(0, len(m16) - 512, 512):
        assert np.mean(out[i:i + 512].astype(np.float64) ** 2) <= np.mean(m16[i:i + 512].astype(np.float64) ** 2) * 1.001 + 1


def test_it_is_quick_enough():
    import time
    ref, echo_, talk, mic = scene(8.0)
    t = time.perf_counter()
    clean(to16(mic), ref)
    assert time.perf_counter() - t < 1.5  # a long sentence is cleaned in about a second at most


# ---------- keeping what was sent ----------
def pcm_bytes(x):
    return to16(x).tobytes()


def test_the_reference_keeps_what_was_sent_in_play_order():
    r = EchoReference()
    a = music(1.0)
    r.add(pcm_bytes(a), SR, now=100.0)
    r.add(pcm_bytes(a), SR, now=100.0)  # sent in a burst (faster than it plays): queued behind the first
    w = r.window(t_end=102.0, seconds=2.0)
    assert len(w) == 2 * SR
    assert np.allclose(w[:SR], to16(a) / 32768, atol=1e-3) and np.allclose(w[SR:], to16(a) / 32768, atol=1e-3)


def test_a_32k_stream_is_brought_to_16k():
    r = EchoReference()
    t = np.arange(32000) / 32000
    r.add(pcm_bytes(np.sin(2 * np.pi * 440 * t).astype(np.float32) * 0.3), 32000, now=10.0)
    w = r.window(t_end=11.0, seconds=1.0)
    assert len(w) == SR and 0.15 < float(np.sqrt(np.mean(w ** 2))) < 0.25  # same loudness, half the samples


def test_old_sound_is_forgotten():
    r = EchoReference(keep_s=5.0)
    r.add(pcm_bytes(music(1.0)), SR, now=1.0)
    r.add(pcm_bytes(music(1.0)), SR, now=50.0)
    assert r.seconds_held() <= 6.0


def test_nothing_sent_recently_means_nothing_to_clean():
    r = EchoReference()
    assert not r.recent(now=10.0)
    r.add(pcm_bytes(music(1.0)), SR, now=10.0)
    assert r.recent(now=11.5) and not r.recent(now=40.0)


def test_cleaning_a_captured_sentence_uses_what_was_playing_while_it_was_said():
    r = EchoReference()
    ref, echo_, talk, mic = scene()
    r.add(pcm_bytes(ref), SR, now=50.0)  # the radio was sent the music from t=50 s
    out, info = r.clean(to16(mic), t_end=56.0)  # and the sentence ended at t=56 s
    assert abs(info["lag"] - int(0.36 * SR)) <= 3 and info["erle_db"] > 1.5


# ---------- in a real turn ----------
import asyncio
from types import SimpleNamespace

from tests.test_quiet_wake import setup


def play_to_the_radio(s, ref, now):
    async def go():
        await s.send_json({"type": "audio_start", "seq": 1, "rate": SR, "text": ""})
        raw = to16(ref).tobytes()
        for i in range(0, len(raw), 3200):
            await s.send_audio(1, raw[i:i + 3200])
    asyncio.run(go())
    # (the burst above was sent "now"; the filter lays it out in play order from there)


def heard_by_the_ears(settings, with_music=True, echo_on=True):
    hub, s, ws, spoken = setup(settings, "")
    settings.update({"echo_removal": echo_on})
    got = []

    async def transcribe(pcm, prompt="", speech_seconds=1.0):
        got.append(np.array(pcm))
        return "what time is it"
    hub.stt.transcribe = transcribe
    ref, echo_, talk, mic = scene()
    s.echo = EchoReference(clock=lambda: 56.0)
    if with_music:
        s.echo.add(pcm_bytes(ref), SR, now=50.0)

    async def go():
        await s.start_listening(earcon=False)
        s.capture = [to16(mic)]
        s.endpointer.speech_chunks = 100
        await s._finish_capture("end")
        await asyncio.sleep(0.3)
    asyncio.run(go())
    return got, to16(mic), hub


def test_the_ears_get_the_cleaned_sentence_when_music_was_playing(settings):
    got, mic16, hub = heard_by_the_ears(settings)
    assert got and db(got[-1][: 2 * SR] / 32768) < db(mic16[: 2 * SR] / 32768) - 10  # the echo-only start is far quieter
    assert any(e.get("echo_db") is not None for e in hub.log if e["event"] == "capture")


def test_with_the_setting_off_or_nothing_playing_the_ears_get_the_mic_as_it_was(settings):
    got, mic16, _ = heard_by_the_ears(settings, echo_on=False)
    assert np.array_equal(got[-1], mic16)
    got, mic16, _ = heard_by_the_ears(settings, with_music=False)
    assert np.array_equal(got[-1], mic16)


def test_everything_sent_to_the_radio_is_kept_for_the_filter(settings):
    hub, s, ws, spoken = setup(settings, "")
    play_to_the_radio(s, music(1.0), 0)
    assert s.echo.seconds_held() > 0.9
