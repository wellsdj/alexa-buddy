"""Test mode: free voice only, until switched off or restarted; never saved."""
from buddy.tts import TTSRouter


def test_test_mode_uses_only_the_free_voice_and_is_never_saved(settings):
    router = TTSRouter(settings)
    assert router._engines()[0] is router.eleven
    settings.set_temporary("tts_engine", "piper")
    assert router._engines() == [router.piper]
    assert settings.is_temporary("tts_engine")
    settings.update({"volume": 5})  # saving other settings must not write the override
    assert '"piper"' not in (settings.data_dir / "settings.json").read_text()
    settings.set_temporary("tts_engine", on=False)
    assert router._engines()[0] is router.eleven and settings["tts_engine"] == "auto"
