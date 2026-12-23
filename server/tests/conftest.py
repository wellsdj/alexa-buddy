import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("BUDDY_NO_MDNS", "1")
for k in ("GROQ_API_KEY", "ELEVENLABS_API_KEY", "ANTHROPIC_API_KEY"):
    os.environ.pop(k, None)

from buddy.config import Settings  # noqa: E402
from tests.fakes import FakeAPIs, FakeClaude  # noqa: E402


@pytest.fixture
def settings(tmp_path):
    s = Settings(tmp_path)
    s.set_secret("ANTHROPIC_API_KEY", "sk-ant-test")
    s.set_secret("ELEVENLABS_API_KEY", "el_test")
    s.update({"room_listening_on": True, "reword_replies": False, "texting_on": True, "fact_check": False,  # exact replies in asserts
              "music_folder": str(tmp_path / "Buddy Music"), "checkup_file": str(tmp_path / "check-up.md")})  # never the real music folder
    # Sounds mustn't depend on what time the tests are run: the evening quiet hours are off unless a test sets them.
    s.update({"evening_quiet_from": 0, "evening_quiet_until": 0})
    return s


@pytest.fixture
def apis():
    return FakeAPIs()


@pytest.fixture
def claude():
    return FakeClaude()


@pytest.fixture(autouse=True)
def no_one_sec_from_a_slow_test_machine(monkeypatch):
    """Buddy says "one sec" when an answer takes over a second. A busy test run can be that slow by accident, so
    tests wait far longer unless they set it themselves."""
    from buddy import hub
    monkeypatch.setattr(hub, "STILL_WORKING_AFTER_S", 30.0)


@pytest.fixture(autouse=True)
def no_real_for_buddy_check(monkeypatch, request):
    """The "was that said to Buddy?" check asks Claude. Tests mustn't reach the internet, so it answers "can't tell"
    (the rules decide) unless a test is marked real_for_buddy_check and gives the judge a fake Claude."""
    if request.node.get_closest_marker("real_for_buddy_check"):
        return

    async def cant_tell(self, *a, **kw):
        return None
    from buddy import listening
    monkeypatch.setattr(listening.ContextJudge, "addressed", cant_tell)


def pytest_configure(config):
    config.addinivalue_line("markers", "real_for_buddy_check: use ContextJudge.addressed with a fake Claude")


@pytest.fixture(autouse=True)
def no_banter(monkeypatch):
    """Exact replies in asserts: no random cheek in front of them."""
    monkeypatch.setattr("buddy.banter.CHANCE", 0.0)


@pytest.fixture(autouse=True)
def no_live_voice(monkeypatch, request):
    """The live voice is a real connection to ElevenLabs: tests never make it (they use the pretend one)."""
    from buddy.speech import LiveVoice
    from buddy.tts import TTSUnavailable

    async def refuse(self):
        raise TTSUnavailable("no live voice in tests")
    if request.node.name != "test_live_voice_talks_to_elevenlabs_the_documented_way":  # fakes the socket itself
        monkeypatch.setattr(LiveVoice, "open", refuse)


@pytest.fixture(autouse=True)
def no_real_buddy_audio(monkeypatch, tmp_path_factory):
    """Tests never build or start the real Buddy Audio helper, never listen on its real port (the running Buddy has
    it), and never use the real Mac's name or Spotify app."""
    from buddy import spotify_speaker
    app = tmp_path_factory.getbasetemp() / "Spotify.app"  # not in the test's own folder: some tests list it
    app.mkdir(exist_ok=True)
    monkeypatch.setattr(spotify_speaker, "TAP_PORT", 0)
    monkeypatch.setattr(spotify_speaker, "SPOTIFY_APP", app)
    monkeypatch.setattr(spotify_speaker, "computer_name", lambda: "Kitchen Mac")
    monkeypatch.setattr(spotify_speaker, "build_helper", lambda app: None)
    monkeypatch.setattr(spotify_speaker, "launch_helper", lambda app: None)


@pytest.fixture(autouse=True)
def no_internet(monkeypatch):
    """Tests never go online (22 Dec 2026: two of them fetched the real weather and train times, and failed a release when
    those sites were slow). Anything not faked fails at once, as it would with the Wi-Fi off."""
    import importlib
    for name in ("httpx", "httpx2"):
        try:
            lib = importlib.import_module(name)
        except ImportError:
            continue
        for cls, method in ((lib.AsyncHTTPTransport, "handle_async_request"), (lib.HTTPTransport, "handle_request")):
            real = getattr(cls, method)

            def offline(self, request, _real=real, _lib=lib):
                if request.url.host in ("localhost", "127.0.0.1", "::1"):
                    return _real(self, request)
                raise _lib.ConnectError(f"tests don't go online: {request.url.host}", request=request)
            monkeypatch.setattr(cls, method, offline)


_status = {"code": None}


def pytest_sessionfinish(session, exitstatus):
    _status["code"] = int(exitstatus)


@pytest.hookimpl(trylast=True)
def pytest_unconfigure(config):
    """Every test is over and reported: leave at once. The voice library's own threads sometimes crash Python while it closes
    ("recursive_mutex lock failed"), which put a "Python quit unexpectedly" box on his Mac and failed a good run."""
    if _status["code"] is not None and "onnxruntime" in sys.modules:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(_status["code"])
