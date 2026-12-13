"""A long answer mustn't be cut off: the live voice is read as fast as it arrives, however slowly it's played."""
import asyncio
import base64
import json

import pytest

from buddy.speech import LiveVoice, TTSUnavailable


class FakeSocket:
    def __init__(self, messages):
        self.messages, self.read = list(messages), 0

    async def __aiter__(self):
        for m in self.messages:
            self.read += 1
            yield json.dumps(m)


def sound(n):
    return {"audio": base64.b64encode(bytes([n]) * 4).decode()}


def test_everything_is_read_while_the_first_bit_is_still_playing(settings):
    live = LiveVoice(settings)
    live.ws = FakeSocket([sound(i) for i in range(200)] + [{"isFinal": True}])

    async def go():
        heard = []
        async for chunk in live.audio():
            if not heard:
                await asyncio.sleep(0.05)  # the speaker is busy with the first bit
                assert live.ws.read == 201
            heard.append(chunk)
        return heard
    assert len(asyncio.run(go())) == 200


def test_an_error_from_the_voice_still_comes_through(settings):
    live = LiveVoice(settings)
    live.ws = FakeSocket([sound(1), {"error": "quota"}])

    async def go():
        async for _ in live.audio():
            pass
    with pytest.raises(TTSUnavailable):
        asyncio.run(go())


def test_a_long_story_isnt_capped_short(settings, apis, claude):
    from buddy.brain import Conversation
    from tests.test_llm_brain import make_brain
    brain = make_brain(settings, apis, claude)
    asyncio.run(brain.handle("tell me a long story about a windmill", Conversation()))
    assert claude.requests[-1]["max_tokens"] >= 2000


def test_thanks_ends_it(settings, apis, claude):
    from buddy.brain import Conversation
    from tests.test_llm_brain import make_brain
    settings.update({"follow_up": "always"})
    brain = make_brain(settings, apis, claude)
    r = asyncio.run(brain.handle("thanks", Conversation(last_reply="Timer set.")))
    assert r.intent == "thanks" and not r.follow_up
    assert r.text in ("You're welcome.", "Any time.", "No problem.", "My pleasure.")  # it still says it back


def test_two_confirmations_read_as_one_sentence():
    from buddy.brain import _joined
    assert _joined(["Okay, I'll remind you to call Mum.", "Okay, I'll remind you to water the plants."]) == \
        "Okay, I'll remind you to call Mum. And I'll remind you to water the plants."


def test_a_live_voice_that_fails_at_the_very_end_doesnt_hang(settings, monkeypatch):
    """It had already taken the "that's all" marker, so the backup voice waited for it for ever (Buddy stuck)."""
    from buddy.speech import SpeechStream

    class Eleven:
        available = True

    class Tts:
        eleven, last_engine = Eleven(), "backup"

        async def stream(self, s):
            yield b"ok"

    class Hub:
        pass
    hub = Hub()
    hub.settings, hub.tts = settings, Tts()

    class Fails(LiveVoice):
        def fresh(self):
            return True

        async def send(self, text, flush=False):
            pass

        async def end(self):
            self.ended.set()

        async def audio(self):
            await self.ended.wait()
            raise TTSUnavailable("gone")
            yield b""

    async def go():
        live = Fails(settings)
        live.ended = asyncio.Event()
        speech = SpeechStream(hub, live=live)
        speech.add_text("Hello there.")
        speech.end()
        return [c async for c in speech._sound()]
    assert asyncio.run(asyncio.wait_for(go(), 5)) == [b"ok"]
