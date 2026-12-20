"""Buddy knows which voice it's speaking in, and whether it's ElevenLabs or the free one (20 Dec 2026:
"make it know what Eleven Labs voice it's using and if I've run out for that day")."""
import asyncio
import time

from buddy import credits, selfknow, tts


def voices(settings, tmp_path, piper=True):
    settings.update({"elevenlabs_voice_id": "abc123", "voices": [{"name": "rupert", "id": "abc123"},
                                                                  {"name": "Bad man", "id": "zzz"}],
                     "daily_credit_budget": 1000, "credit_spread": False})
    if piper:
        (settings.data_dir / "voices").mkdir(exist_ok=True)
        (settings.data_dir / "voices" / "en_GB-alan-medium.onnx").write_bytes(b"x")
    credits._meters.clear()


def test_names_the_elevenlabs_voice_and_the_free_one(settings, tmp_path):
    voices(settings, tmp_path)
    assert tts.eleven_voice_name(settings) == "Rupert"
    assert tts.free_voice_name(settings) == "Alan"
    f = tts.voice_facts(settings)
    assert "Rupert" in f and "Alan" in f
    assert "really is free" in f and "no internet" in f  # the free voice is honestly described
    assert "speaking as Rupert on ElevenLabs" in f


def test_default_voice_is_george(settings):
    settings.update({"elevenlabs_voice_id": tts.DEFAULT_VOICE[0], "voices": []})
    assert tts.eleven_voice_name(settings) == "George"
    settings.update({"elevenlabs_voice_id": "unknown-id"})
    assert "added" in tts.eleven_voice_name(settings)


def test_says_when_todays_share_has_run_out(settings, tmp_path):
    voices(settings, tmp_path)
    credits.get(settings).add(3000)  # flash voice: half a credit a letter
    f = tts.voice_facts(settings)
    assert "used up" in f and "free voice (Alan)" in f and "until midnight" in f and "Rupert is back" in f
    assert "speaking as Rupert" not in f


def test_says_when_running_low(settings, tmp_path):
    voices(settings, tmp_path)
    credits.get(settings).add(1800)
    assert "nearly used" in tts.voice_facts(settings)


def test_says_when_elevenlabs_refused(settings, tmp_path):
    voices(settings, tmp_path)
    r = tts.TTSRouter(settings)
    r.eleven.blocked_until = time.time() + 600
    assert "turned the last request down" in tts.voice_facts(settings, r)


def test_no_key_or_set_to_free(settings, tmp_path):
    voices(settings, tmp_path)
    settings.update({"tts_engine": "piper"})
    assert "always use the free voice" in tts.voice_facts(settings)


def test_last_thing_said_names_the_voice(settings, tmp_path):
    voices(settings, tmp_path)
    r = tts.TTSRouter(settings)
    r.last_engine = "piper"
    assert "last thing you said was in Alan" in tts.voice_facts(settings, r)
    r.last_engine = "elevenlabs"
    assert "last thing you said was in Rupert" in tts.voice_facts(settings, r)


def test_fact_sheet_and_get_settings_carry_the_voice(settings, tmp_path):
    from buddy.brain import Brain  # noqa: F401 - the real fact sheet, as Claude gets it
    voices(settings, tmp_path)

    class B:  # just what the fact sheet reads
        pass
    b = B()
    b.settings, b.tts, b.groq, b.insight = settings, tts.TTSRouter(settings), None, None
    sheet = selfknow.fact_sheet(b, None)
    assert "YOUR VOICE:" in sheet and "Rupert" in sheet
    assert selfknow.fact_sheet(b, None, "voice").startswith("YOUR VOICE:")


def test_a_new_free_voice_doesnt_replay_the_old_ones_recordings(settings, tmp_path):
    """20 Dec 2026: the free voice went from Alan to Cori; short phrases kept in Alan's voice mustn't play."""
    voices(settings, tmp_path)
    r = tts.TTSRouter(settings)
    alan = r._cache_path("Hello", "piper")
    (settings.data_dir / "voices" / "en_GB-cori-high.onnx").write_bytes(b"x")
    settings.update({"piper_voice": str(settings.data_dir / "voices" / "en_GB-cori-high.onnx")})
    assert r._cache_path("Hello", "piper") != alan
    assert tts.free_voice_name(settings) == "Cori"
    eleven = r._cache_path("Hello", "elevenlabs")
    settings.update({"piper_voice": ""})
    assert r._cache_path("Hello", "elevenlabs") == eleven  # ElevenLabs recordings are kept
